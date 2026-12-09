#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Instalador/gestor FastDNS (relay DNS + Hysteria2) para MoraTech.
================================================================
FastDNS NO es un túnel DNS con motor propio (como MasterDNS/SlowDNS). Es un
RELAY DNS "tonto" que envuelve UDP crudo en consultas DNS (DNSKEY + EDNS0_LOCAL)
y lo reenvía a un transporte real que hace toda la velocidad/fiabilidad. Aquí el
transporte es **Hysteria2** (QUIC) — que ya instalas con el módulo `hysteria`.

Flujo:
    cel (relay-client + libhy2) --DNS(:53)--> fastdns-server --UDP--> Hysteria2 (127.0.0.1) --> internet

Ventajas de este diseño:
  - El :53 es gratis en la operadora (como SlowDNS/MasterDNS) y Hysteria2 (QUIC)
    tolera muy bien pérdida/latencia del canal DNS.
  - Hysteria2 hace de proxy de salida => NO hace falta NAT/tun en el servidor.
  - El relay bindea SOLO la IP pública (como MasterDNS) => NO toca el stub
    127.0.0.53 de systemd-resolved => NO rompe el DNS de contenedores Docker.

OJO (importante):
  - En el :53 público solo puede vivir UN túnel DNS a la vez. Si hay MasterDNS o
    SlowDNS en :53, este instalador lo detecta, AVISA y (con tu confirmación) lo
    detiene antes de montar FastDNS.
  - Requiere Hysteria v2 ya instalado y activo (módulo 5 del panel). Si no está,
    este módulo te lo dice.
  - MTU: QUIC manda paquetes ~1200 B; envueltos en DNS (base64 en bajada) pueden
    acercarse al límite UDP. Si en pruebas la bajada falla por fragmentación, el
    plan B es cambiar el upstream a OpenVPN (tun-mtu 1300/mssfix 1000). Ver
    MEGA_PLAN_FASTDNS.md. El relay (fastdns-server) es transport-agnóstico, así
    que cambiar de HY2 a OpenVPN es solo cambiar el -upstream.
"""
import os
import sys
import json
import time
import shutil
import subprocess
from pathlib import Path

from modules.common import Color, print_line, print_banner, clear_screen

FDNS_DIR = "/etc/fastdns"
SERVER_BIN = "/usr/local/bin/fastdns-server"
INFO_FILE = f"{FDNS_DIR}/fastdns_conf.json"
UNIT_PATH = "/etc/systemd/system/fastdns.service"

# Binario server (repo de JotchuaST; relay Go con miekg/dns). Mismo que probamos.
BIN_URL_BASE = "https://raw.githubusercontent.com/JotchuaST/FastDNS-HexCustom/main"

# Puerto local por defecto del upstream Hysteria2 (se lee de protocols.json si existe)
DEFAULT_HY2_PORT = 36722
# Dominio base del qname del relay (en modo directo a IP da igual; etiqueta compartida)
DEFAULT_DOMAIN = "t.fastdns"


def run(cmd, capture=False, check=False):
    if capture:
        return subprocess.run(cmd, capture_output=True, text=True, check=check)
    return subprocess.run(cmd, check=check)


def ensure_root():
    if os.geteuid() != 0:
        print("Ejecuta este script con sudo/root.")
        sys.exit(1)


def ensure_dirs():
    os.makedirs(FDNS_DIR, exist_ok=True)
    os.chmod(FDNS_DIR, 0o700)


def _arch():
    m = subprocess.run(["uname", "-m"], capture_output=True, text=True).stdout.strip()
    if m in ("x86_64", "amd64"):
        return "amd64"
    if m in ("aarch64", "arm64"):
        return "arm64"
    return "amd64"


def apt_install(pkgs):
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    try:
        subprocess.run(["apt-get", "update", "-y"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, env=env)
        subprocess.run(["apt-get", "install", "-y"] + pkgs, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, env=env)
        return True
    except subprocess.CalledProcessError:
        return False


def detect_public_ip():
    """IP pública/primaria de salida. Bindear SOLO ahí evita chocar con el stub
    127.0.0.53 de systemd-resolved (y por tanto no rompe el DNS de Docker)."""
    for bash_cmd in (
        "ip -4 route get 1.1.1.1 2>/dev/null | grep -oP 'src \\K\\S+' | head -1",
        "hostname -I 2>/dev/null | awk '{print $1}'",
    ):
        try:
            r = run(["bash", "-c", bash_cmd], capture=True)
            ip = (getattr(r, "stdout", "") or "").strip()
            if ip:
                return ip
        except Exception:
            pass
    return ""


def _public_port53_owner():
    """Proceso que escucha UDP :53 PÚBLICO (0.0.0.0/::), o '' si libre.
    Ignora el stub 127.0.0.53 (loopback, no estorba al relay en IP pública)."""
    r = run(["bash", "-c", "ss -lunp 2>/dev/null | grep ':53 ' || true"], capture=True)
    for line in (getattr(r, "stdout", "") or "").splitlines():
        if "127.0.0.53" in line:
            continue
        if ":53 " in line:
            return line.strip()
    return ""


def _svc_active(name):
    r = run(["systemctl", "is-active", name], capture=True)
    return (getattr(r, "stdout", "") or "").strip() == "active"


def _hy2_port():
    """Lee el puerto de Hysteria v2 de protocols.json, o el default."""
    pf = Path.home() / ".moratech" / "protocols.json"
    try:
        data = json.loads(pf.read_text())
        p = data.get("hysteria_v2", {}).get("port")
        if p:
            return int(p)
    except Exception:
        pass
    return DEFAULT_HY2_PORT


def detect_dns_conflicts():
    """Devuelve lista de túneles DNS que ocupan el :53 público y habría que cerrar."""
    conflicts = []
    # MasterDNS
    if _svc_active("mdns-server"):
        conflicts.append(("MasterDNS", "mdns-server"))
    # SlowDNS (servicio típico; además escucha interno en :5300)
    for svc in ("slowdns", "slowdns-server", "sldns"):
        if _svc_active(svc):
            conflicts.append(("SlowDNS", svc))
            break
    return conflicts


def download_server_bin():
    url = f"{BIN_URL_BASE}/fastdns-server-linux-{_arch()}"
    tmp = f"{FDNS_DIR}/_srv.dl"
    if shutil.which("curl"):
        r = run(["curl", "-fsSL", "-o", tmp, url], capture=True)
    else:
        r = run(["wget", "-qO", tmp, url], capture=True)
    if getattr(r, "returncode", 1) != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 100000:
        if os.path.exists(tmp):
            os.unlink(tmp)
        return False
    # validar que sea ELF
    try:
        with open(tmp, "rb") as f:
            magic = f.read(4)
        if magic != b"\x7fELF":
            os.unlink(tmp)
            return False
    except Exception:
        return False
    shutil.move(tmp, SERVER_BIN)
    os.chmod(SERVER_BIN, 0o755)
    return True


def save_info(domain, listen_ip, hy2_port):
    with open(INFO_FILE, "w") as f:
        json.dump({"domain": domain, "listen_ip": listen_ip, "port": 53,
                   "hy2_port": hy2_port, "upstream": f"127.0.0.1:{hy2_port}"}, f, indent=2)
    os.chmod(INFO_FILE, 0o600)


def load_saved_info():
    if os.path.exists(INFO_FILE):
        try:
            with open(INFO_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def create_systemd_unit(listen_ip, hy2_port):
    # Bindea SOLO la IP pública (no [::]:53) para dejar 127.0.0.53 al stub de
    # systemd-resolved => no rompe el DNS de contenedores Docker (lección vallefit).
    listen = f"{listen_ip}:53" if listen_ip else ":53"
    execstart = f"{SERVER_BIN} -listen {listen} -upstream 127.0.0.1:{hy2_port} -idle 2m -queue 2048"
    unit = f"""[Unit]
Description=FastDNS relay (MoraTech) -> Hysteria2
After=network-online.target hysteria-v2.service
Wants=network-online.target

[Service]
Type=simple
User=root
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ExecStart={execstart}
Restart=on-failure
RestartSec=3
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
"""
    with open(UNIT_PATH, "w") as f:
        f.write(unit)
    os.chmod(UNIT_PATH, 0o644)
    run(["systemctl", "daemon-reload"])


def enable_and_start():
    run(["systemctl", "enable", "--now", "fastdns"], capture=True)
    time.sleep(1)
    return _svc_active("fastdns")


def stop_existing():
    run(["systemctl", "stop", "fastdns"], capture=True)
    run(["pkill", "-f", "fastdns-server"], capture=True)
    time.sleep(0.6)


# -----------------------------
# INSTALL
# -----------------------------
def install_flow():
    ensure_root()
    ensure_dirs()
    clear_screen()
    print(f"{Color.CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━{Color.END}")
    print(f"{Color.CYAN} INSTALANDO FASTDNS (relay DNS + Hysteria2){Color.END}")
    print(f"{Color.CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━{Color.END}\n")

    # 1) Hysteria v2 debe estar activo (es el transporte/upstream).
    hy2_port = _hy2_port()
    if not _svc_active("hysteria-v2"):
        print(f" {Color.RED}✗ Hysteria v2 NO está activo.{Color.END}")
        print(f" {Color.YELLOW}FastDNS usa Hysteria2 como transporte. Instálalo primero:{Color.END}")
        print(f" {Color.YELLOW}  Panel -> Instalador de protocolos -> 5) HYSTERIA -> Instalar v2{Color.END}")
        input("\n Presiona Enter...")
        return
    print(f" {Color.GREEN}✓ Hysteria v2 activo (upstream 127.0.0.1:{hy2_port}){Color.END}\n")

    # 2) Detectar conflictos en el :53 público (MasterDNS/SlowDNS) y AVISAR.
    conflicts = detect_dns_conflicts()
    owner = _public_port53_owner()
    if conflicts or owner:
        print(f" {Color.RED}⚠ ATENCIÓN: hay otro túnel DNS usando el :53 público.{Color.END}")
        for nombre, svc in conflicts:
            print(f"   - {Color.YELLOW}{nombre}{Color.END} (servicio {svc})")
        if owner and not conflicts:
            print(f"   - {Color.YELLOW}Proceso en :53:{Color.END} {owner}")
        print(f"\n {Color.RED}FastDNS va a CERRAR esos túneles para tomar el :53.{Color.END}")
        print(f" {Color.YELLOW}(En el :53 público solo puede vivir un túnel DNS a la vez.){Color.END}")
        conf = input(f"\n {Color.YELLOW}¿Cerrarlos y continuar? (s/N): {Color.END}").strip().lower()
        if conf != "s":
            print(f"\n {Color.YELLOW}Cancelado. No se tocó nada.{Color.END}")
            input("\n Presiona Enter...")
            return
        # Cerrar MasterDNS / SlowDNS (sus stop limpian sus propias iptables).
        for nombre, svc in conflicts:
            print(f"  {Color.YELLOW}Deteniendo {nombre}...{Color.END}")
            run(["systemctl", "stop", svc], capture=True)
            run(["systemctl", "disable", svc], capture=True)
        if any(n == "SlowDNS" for n, _ in conflicts):
            # SlowDNS suele dejar un REDIRECT :53->:5300; limpiarlo por si quedó.
            run(["bash", "-c", "iptables -t nat -D PREROUTING -p udp --dport 53 -j REDIRECT --to-ports 5300 2>/dev/null || true"], capture=True)
        run(["pkill", "-f", "mdns-server"], capture=True)
        run(["pkill", "-f", "sldns\\|slowdns"], capture=True)
        time.sleep(1)
        owner2 = _public_port53_owner()
        if owner2:
            print(f"\n {Color.RED}✗ El :53 público sigue ocupado: {owner2}{Color.END}")
            print(f" {Color.YELLOW}Libéralo manualmente y reintenta.{Color.END}")
            input("\n Presiona Enter...")
            return
        print(f"  {Color.GREEN}✓ :53 público liberado{Color.END}")

    # 3) Dependencias
    need = [p for p in ("curl", "wget") if not shutil.which(p)]
    if need:
        apt_install(need)

    # 4) IP pública para bind (stub-safe)
    listen_ip = detect_public_ip()
    if listen_ip:
        print(f"\n {Color.GREEN}✓ Relay bindeará solo la IP pública {listen_ip} (no toca el stub 127.0.0.53){Color.END}")
    else:
        print(f"\n {Color.YELLOW}⚠ No se detectó IP pública; se usará :53 (todas las interfaces).{Color.END}")
        print(f" {Color.YELLOW}  En una VPS con Docker/systemd-resolved esto puede romper el DNS de los contenedores.{Color.END}")

    # 5) Descargar binario del relay
    if os.path.exists(UNIT_PATH):
        print(f"\n {Color.YELLOW}Instalación previa detectada -> deteniéndola para reinstalar...{Color.END}")
        stop_existing()
    print(f"\n {Color.YELLOW}Descargando binario del relay FastDNS...{Color.END}")
    if not download_server_bin():
        print(f" {Color.RED}✗ Falló la descarga del binario. Abortando.{Color.END}")
        input("\n Presiona Enter...")
        return
    print(f" {Color.GREEN}✓ Binario listo ({SERVER_BIN}){Color.END}")

    # 6) systemd unit + arranque
    domain = DEFAULT_DOMAIN
    save_info(domain, listen_ip, hy2_port)
    create_systemd_unit(listen_ip, hy2_port)
    print(f"\n {Color.YELLOW}Activando servicio...{Color.END}")
    if enable_and_start():
        print(f" {Color.GREEN}✓ FastDNS relay ACTIVO en {listen_ip or '0.0.0.0'}:53 -> Hysteria2 127.0.0.1:{hy2_port}{Color.END}")
    else:
        print(f" {Color.RED}✗ El servicio NO arrancó. Revisa: journalctl -u fastdns -n 80 --no-pager{Color.END}")
        input("\n Presiona Enter...")
        return

    # 7) Datos para la app / GEN
    ip_txt = listen_ip or "IP_DE_LA_VPS"
    print_line()
    print(f" {Color.CYAN}DATOS PARA LA APP / GENERADOR (modo FastDNS):{Color.END}")
    print(f"   {Color.CYAN}ServerIP flag :{Color.END} {Color.GREEN}fastdns{Color.END}")
    print(f"   {Color.CYAN}Servidor DNS  :{Color.END} {Color.GREEN}{ip_txt}:53{Color.END}  {Color.YELLOW}(directo; gratis en operadora){Color.END}")
    print(f"   {Color.CYAN}qname domain  :{Color.END} {Color.GREEN}{domain}{Color.END}  (etiqueta; en directo da igual)")
    print(f"   {Color.CYAN}optcode EDNS0 :{Color.END} {Color.GREEN}65001{Color.END}")
    print(f"   {Color.CYAN}Transporte    :{Color.END} {Color.GREEN}Hysteria2{Color.END} (usa tu usuario/token SSH como auth)")
    print(f"   {Color.CYAN}HY2 (interno) :{Color.END} {Color.GREEN}127.0.0.1:{hy2_port}{Color.END} (cert autofirmado, insecure=true)")
    print(f" {Color.YELLOW}En la app: relay-client -> {ip_txt}:53 ; libhy2 -> 127.0.0.1:8080 (insecure).{Color.END}")
    print_line()
    input("\n Presiona Enter...")


# -----------------------------
# STOP / UNINSTALL
# -----------------------------
def stop_flow():
    ensure_root()
    run(["systemctl", "stop", "fastdns"], capture=True)
    run(["systemctl", "disable", "fastdns"], capture=True)
    run(["pkill", "-f", "fastdns-server"], capture=True)
    # El relay bindea IP pública directa; NO añade iptables -> no hay leftovers.
    print(f"\n {Color.GREEN}✓ FastDNS detenido. (No deja iptables; el :53 queda libre.){Color.END}")
    print(f" {Color.YELLOW}Nota: Hysteria2 sigue activo (es un protocolo aparte).{Color.END}")


def uninstall_flow():
    ensure_root()
    run(["systemctl", "stop", "fastdns"], capture=True)
    run(["systemctl", "disable", "fastdns"], capture=True)
    run(["pkill", "-f", "fastdns-server"], capture=True)
    removed = []
    for p in [SERVER_BIN, INFO_FILE, UNIT_PATH]:
        try:
            if p and os.path.exists(p):
                os.unlink(p)
                removed.append(p)
        except Exception:
            pass
    run(["systemctl", "daemon-reload"], capture=True)
    if removed:
        print(f"\n {Color.GREEN}✓ Eliminados:{Color.END}")
        for r in removed:
            print(f"   - {r}")
    print(f"\n {Color.GREEN}Desinstalación completada. (Hysteria2 no se tocó.){Color.END}")


# -----------------------------
# MENU
# -----------------------------
def menu_fastdns():
    while True:
        try:
            clear_screen()
            print(f"{Color.CYAN}+------------------ FASTDNS (relay + Hysteria2) ------------------+{Color.END}")
            active = _svc_active("fastdns")
            hy2 = _svc_active("hysteria-v2")
            status_txt = f"{Color.GREEN}ACTIVO{Color.END}" if active else f"{Color.RED}INACTIVO{Color.END}"
            hy2_txt = f"{Color.GREEN}ACTIVO{Color.END}" if hy2 else f"{Color.RED}INACTIVO (requerido){Color.END}"
            print(f" {Color.YELLOW}FastDNS:{Color.END} {status_txt}    {Color.YELLOW}Hysteria2 (upstream):{Color.END} {hy2_txt}")
            print_line()
            print(f" {Color.GREEN}1.{Color.END} Instalar / Iniciar")
            print(f" {Color.GREEN}2.{Color.END} Detener")
            print(f" {Color.GREEN}3.{Color.END} Info (datos para la app)")
            print(f" {Color.GREEN}4.{Color.END} Ver logs")
            print(f" {Color.GREEN}5.{Color.END} Desinstalar")
            print(f" {Color.GREEN}0.{Color.END} Volver")
            print_line()
            choice = input(f"\n{Color.CYAN}► Selecciona: {Color.END}").strip()

            if choice == "1":
                install_flow()
            elif choice == "2":
                stop_flow()
                input(f"\n{Color.CYAN}Presiona Enter...{Color.END}")
            elif choice == "3":
                info = load_saved_info()
                ip_txt = info.get("listen_ip") or "IP_DE_LA_VPS"
                print_line()
                print(f" {Color.CYAN}ServerIP flag :{Color.END} {Color.GREEN}fastdns{Color.END}")
                print(f" {Color.CYAN}Servidor DNS  :{Color.END} {Color.GREEN}{ip_txt}:53{Color.END}")
                print(f" {Color.CYAN}qname domain  :{Color.END} {Color.GREEN}{info.get('domain', DEFAULT_DOMAIN)}{Color.END}")
                print(f" {Color.CYAN}optcode EDNS0 :{Color.END} {Color.GREEN}65001{Color.END}")
                print(f" {Color.CYAN}Upstream HY2  :{Color.END} {Color.GREEN}{info.get('upstream', '127.0.0.1:'+str(DEFAULT_HY2_PORT))}{Color.END}")
                input(f"\n{Color.CYAN}Presiona Enter para volver...{Color.END}")
            elif choice == "4":
                if os.path.exists(UNIT_PATH):
                    print(f"\n {Color.YELLOW}journalctl -u fastdns (Ctrl+C para salir){Color.END}\n")
                    try:
                        run(["bash", "-c", "journalctl -u fastdns -n 0 --no-pager -f --since \"now\""])
                    except KeyboardInterrupt:
                        pass
                else:
                    print(f"\n {Color.RED}No hay servicio instalado.{Color.END}")
                    input(f"\n{Color.CYAN}Presiona Enter...{Color.END}")
            elif choice == "5":
                confirm = input(f"{Color.YELLOW}¿Eliminar todo (binario, unit)? (s/N): {Color.END}").strip().lower()
                if confirm == "s":
                    uninstall_flow()
                    input(f"\n{Color.CYAN}Hecho. Presiona Enter...{Color.END}")
                else:
                    print(f"{Color.YELLOW}Cancelado.{Color.END}")
                    time.sleep(0.6)
            elif choice == "0":
                break
            else:
                print(f"\n{Color.RED}Opción inválida{Color.END}")
                time.sleep(0.5)
        except KeyboardInterrupt:
            break
