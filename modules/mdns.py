#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Instalador/gestor MasterDNS (SlowDNS mejorado) para MoraTech.
- Descarga el binario server (release oficial, estático) + server_config.toml base.
- Escribe encrypt_key.txt con una CLAVE FIJA compartida (misma filosofía que slowdns:
  una sola clave baked-in para que la app la hardcodee). DATA_ENCRYPTION_METHOD=1 (XOR).
- Crea systemd unit (bindea UDP :53 directo; NO usa iptables, así que al detener
  no deja leftovers que rompan nada).
- Reusa la delegación DNS (A + NS) que ya tienes para SlowDNS.

OJO: MasterDNS y SlowDNS NO pueden correr a la vez en el MISMO :53 de la MISMA VPS.
Detén SlowDNS (su stop ya limpia sus iptables) antes de levantar MasterDNS aquí.
"""
import os
import sys
import subprocess
import shutil
import json
import time
from pathlib import Path

from modules.common import Color, print_line, print_banner, clear_screen

MDNS_DIR = "/etc/masterdns"
SERVER_BIN = f"{MDNS_DIR}/mdns-server"
CONFIG_FILE = f"{MDNS_DIR}/server_config.toml"
KEY_FILE = f"{MDNS_DIR}/encrypt_key.txt"
INFO_FILE = f"{MDNS_DIR}/mora_conf.json"
UNIT_PATH = "/etc/systemd/system/mdns-server.service"

# Clave FIJA compartida (misma que slowdns: primeros 32 hex de MASTER_PRIV).
# La app/GEN debe usar EXACTAMENTE esta como ENCRYPTION_KEY (mdnsKey).
MASTER_KEY = "b17a4ce4c0e8cc54e33ee70b5e5a11c1"
ENC_METHOD = "1"  # 0=None,1=XOR,2=ChaCha20,3=AES128,4=AES192,5=AES256

# Release oficial (binario estático, portable)
SERVER_URL = "https://github.com/masterking32/MasterDnsVPN/releases/latest/download/MasterDnsVPN_Server_Linux_AMD64.zip"


def run(cmd, capture=False, check=False):
    if capture:
        return subprocess.run(cmd, capture_output=True, text=True, check=check)
    return subprocess.run(cmd, check=check)


def ensure_root():
    if os.geteuid() != 0:
        print("Ejecuta este script con sudo/root.")
        sys.exit(1)


def ensure_dirs():
    os.makedirs(MDNS_DIR, exist_ok=True)
    os.chmod(MDNS_DIR, 0o700)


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
    """IP pública/primaria de salida (para bindear MasterDNS SOLO ahí y no chocar
    con el stub de systemd-resolved en 127.0.0.53)."""
    try:
        r = run(["bash", "-c", "ip -4 route get 1.1.1.1 2>/dev/null | grep -oP 'src \\K\\S+' | head -1"], capture=True)
        ip = (getattr(r, "stdout", "") or "").strip()
        if ip:
            return ip
    except Exception:
        pass
    try:
        r = run(["bash", "-c", "hostname -I 2>/dev/null | awk '{print $1}'"], capture=True)
        ip = (getattr(r, "stdout", "") or "").strip()
        if ip:
            return ip
    except Exception:
        pass
    return ""


def _port53_owner():
    """Devuelve el proceso que escucha UDP :53 público (0.0.0.0/::), o '' si libre.
    Ignora el stub de systemd-resolved en 127.0.0.53 (loopback, no estorba)."""
    r = run(["bash", "-c", "ss -lunp 2>/dev/null | grep ':53 ' || true"], capture=True)
    out = getattr(r, "stdout", "") or ""
    for line in out.splitlines():
        if "127.0.0.53" in line:
            continue  # stub loopback, no ocupa 0.0.0.0:53
        if ":53 " in line:
            return line.strip()
    return ""


def liberar_puerto53():
    """Si systemd-resolved ocupa el :53 público, desactiva su DNSStubListener."""
    owner = _port53_owner()
    if not owner:
        return True
    print(f"  {Color.YELLOW}:53 ocupado por:{Color.END} {owner}")
    if "systemd-resolve" in owner:
        print(f"  {Color.YELLOW}Desactivando DNSStubListener de systemd-resolved...{Color.END}")
        try:
            conf = "/etc/systemd/resolved.conf"
            txt = ""
            if os.path.exists(conf):
                with open(conf) as f:
                    txt = f.read()
            if "DNSStubListener=no" not in txt:
                with open(conf, "a") as f:
                    f.write("\n[Resolve]\nDNSStubListener=no\n")
            run(["systemctl", "restart", "systemd-resolved"], capture=True)
            time.sleep(1)
        except Exception as e:
            print(f"  {Color.RED}No se pudo ajustar systemd-resolved: {e}{Color.END}")
            return False
    owner2 = _port53_owner()
    if owner2:
        print(f"  {Color.RED}:53 sigue ocupado por: {owner2}. Libéralo manualmente.{Color.END}")
        return False
    return True


def download_and_extract():
    tmpzip = f"{MDNS_DIR}/srv.zip"
    tmpdir = f"{MDNS_DIR}/_dl"
    if os.path.exists(tmpdir):
        shutil.rmtree(tmpdir, ignore_errors=True)
    os.makedirs(tmpdir, exist_ok=True)
    # descargar
    if shutil.which("curl"):
        r = run(["curl", "-fsSL", "-o", tmpzip, SERVER_URL], capture=True)
    else:
        r = run(["wget", "-q", "-O", tmpzip, SERVER_URL], capture=True)
    if getattr(r, "returncode", 1) != 0 or not os.path.exists(tmpzip) or os.path.getsize(tmpzip) == 0:
        return False
    # extraer
    run(["unzip", "-oq", tmpzip, "-d", tmpdir], capture=True)
    # localizar binario (ejecutable con 'Server' en el nombre) y el toml base
    binfound = None
    tomlfound = None
    for name in os.listdir(tmpdir):
        full = os.path.join(tmpdir, name)
        if not os.path.isfile(full):
            continue
        if name.endswith(".toml"):
            tomlfound = full
        elif "Server" in name or "MasterDns" in name:
            binfound = full
    if not binfound:
        return False
    shutil.move(binfound, SERVER_BIN)
    os.chmod(SERVER_BIN, 0o755)
    if tomlfound and not os.path.exists(CONFIG_FILE):
        shutil.move(tomlfound, CONFIG_FILE)
    # limpieza
    shutil.rmtree(tmpdir, ignore_errors=True)
    if os.path.exists(tmpzip):
        os.unlink(tmpzip)
    return True


# Topes que el server permite al cliente -> los dejamos al MÁXIMO para que el
# server nunca sea el cuello de botella (el cliente pide dentro de estos topes).
SERVER_MAX_TUNING = {
    "MAX_ALLOWED_CLIENT_ARQ_WINDOW_SIZE": "8000",
    "MAX_ALLOWED_CLIENT_DOWNLOAD_MTU": "4096",
    "MAX_ALLOWED_CLIENT_UPLOAD_MTU": "150",
    "MAX_ALLOWED_CLIENT_PACKET_DUPLICATION_COUNT": "5",
    "MAX_ALLOWED_CLIENT_SETUP_PACKET_DUPLICATION_COUNT": "6",
    "MAX_ALLOWED_CLIENT_PACKETS_PER_BATCH": "20",
    "MAX_ALLOWED_CLIENT_RX_TX_WORKERS": "255",
    "MAX_PACKETS_PER_BATCH": "20",
}


def tune_server_config_max():
    """Reescribe (o agrega) en server_config.toml los topes al máximo permitido.
    Idempotente: reemplaza la línea si existe, la agrega si falta. No toca el
    resto del config (dominio/encriptación van por flags del systemd)."""
    import re
    if not os.path.exists(CONFIG_FILE):
        return False
    with open(CONFIG_FILE) as f:
        lines = f.readlines()
    seen = set()
    out = []
    for ln in lines:
        m = re.match(r'\s*([A-Z0-9_]+)\s*=', ln)
        if m and m.group(1) in SERVER_MAX_TUNING:
            key = m.group(1)
            out.append(f"{key} = {SERVER_MAX_TUNING[key]}\n")
            seen.add(key)
        else:
            out.append(ln)
    missing = [k for k in SERVER_MAX_TUNING if k not in seen]
    if missing:
        out.append("\n# Tuning MoraTech: topes al máximo\n")
        for k in missing:
            out.append(f"{k} = {SERVER_MAX_TUNING[k]}\n")
    with open(CONFIG_FILE, "w") as f:
        f.writelines(out)
    return True


def write_key(key):
    with open(KEY_FILE, "w") as f:
        f.write(key.strip())  # sin salto de línea (formato del binario)
    os.chmod(KEY_FILE, 0o600)


def save_info(domain, method, key, udp_host, port=53):
    with open(INFO_FILE, "w") as f:
        json.dump({"domain": domain, "method": method, "key": key,
                   "udp_host": udp_host, "port": port}, f, indent=2)
    os.chmod(INFO_FILE, 0o600)


def _port_owner(port):
    """Proceso que escucha UDP :<port> público (0.0.0.0/::), o '' si libre.
    Ignora el stub 127.0.0.53 (solo relevante para el 53)."""
    r = run(["bash", "-c", f"ss -lunp 2>/dev/null | grep ':{port} ' || true"], capture=True)
    out = getattr(r, "stdout", "") or ""
    for line in out.splitlines():
        if "127.0.0.53" in line:
            continue
        if f":{port} " in line:
            return line.strip()
    return ""


def create_systemd_unit(domain, method, udp_host, port=53):
    # Bindea SOLO la IP pública si se detectó (evita chocar con 127.0.0.53 del stub
    # de systemd-resolved). Sin IP detectada -> bind 0.0.0.0 (requeriría liberar stub).
    host_flag = f" -udp-host {udp_host}" if udp_host else ""
    execstart = (f"{SERVER_BIN} -config {CONFIG_FILE} -domain {domain} "
                 f"-encryption-key-file {KEY_FILE} -data-encryption-method {method}"
                 f"{host_flag} -udp-port {port} -protocol-type SOCKS5")
    unit = f"""[Unit]
Description=MasterDNS Server By MoraTech
After=network.target

[Service]
Type=simple
User=root
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
ExecStart={execstart}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
"""
    with open(UNIT_PATH, "w") as f:
        f.write(unit)
    os.chmod(UNIT_PATH, 0o644)
    run(["systemctl", "daemon-reload"])


def enable_and_start():
    run(["systemctl", "enable", "--now", "mdns-server"], capture=True)
    time.sleep(1)
    s = run(["systemctl", "is-active", "mdns-server"], capture=True)
    return getattr(s, "stdout", "").strip() == "active"


def load_saved_info():
    """Datos de la instalación previa (dominio/puerto/etc.) o {}."""
    if os.path.exists(INFO_FILE):
        try:
            with open(INFO_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def stop_existing_server():
    """Detiene el mdns-server actual (si corre) para liberar su puerto al
    reinstalar. No desinstala; luego install lo vuelve a activar."""
    run(["systemctl", "stop", "mdns-server"], capture=True)
    run(["pkill", "-f", "mdns-server"], capture=True)
    time.sleep(0.6)


# -----------------------------
# INSTALL
# -----------------------------
def install_flow():
    ensure_root()
    ensure_dirs()
    clear_screen()
    print(f"{Color.CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━{Color.END}")
    print(f"{Color.CYAN} INSTALANDO MASTERDNS (MoraTech){Color.END}")
    print(f"{Color.CYAN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━{Color.END}\n")
    print(f" {Color.YELLOW}Nota:{Color.END} usa el MISMO dominio delegado (A+NS) que SlowDNS.")
    print(f" {Color.YELLOW}En puerto 5353 convive con SlowDNS; en 53 no.{Color.END}\n")

    # Datos de una instalación previa (para ofrecerlos como default = Enter reusa).
    prev = load_saved_info()
    dom_def = prev.get("domain")
    try:
        port_def = int(prev.get("port", 53))
    except Exception:
        port_def = 53

    # Si ya está instalado, detener el server actual para poder REINSTALAR
    # (si no, su propio socket ocuparía el puerto y la verificación fallaría).
    if os.path.exists(UNIT_PATH) or prev:
        print(f" {Color.YELLOW}Instalación previa detectada -> deteniéndola para reinstalar...{Color.END}")
        stop_existing_server()
        print(f"  {Color.GREEN}✓ Server anterior detenido (se reactiva al terminar){Color.END}\n")

    dom_hint = f" [{dom_def}]" if dom_def else " (ej: v.tudominio.com)"
    domain = input(f" {Color.GREEN}Dominio del túnel (= DOMAIN){dom_hint}: {Color.END}").strip()
    if not domain:
        domain = dom_def or ""
    if not domain:
        print(f"\n {Color.RED}✗ Dominio vacío. Abortando.{Color.END}")
        input("\n Presiona Enter...")
        return

    # Puerto UDP del túnel. 53 = modo normal (gratis en operadora, choca con SlowDNS).
    # Otro puerto (ej. 5353) = convive con SlowDNS en la MISMA VPS para PROBAR por
    # modo directo (resolver = IP:PUERTO). En el GEN pones mdnsResolvers = IP:PUERTO.
    port_raw = input(f" {Color.GREEN}Puerto UDP del túnel [{port_def}] (5353 para convivir con SlowDNS): {Color.END}").strip()
    if not port_raw:
        port = port_def
    elif port_raw.isdigit() and 1 <= int(port_raw) <= 65535:
        port = int(port_raw)
    else:
        print(f"\n {Color.RED}✗ Puerto inválido. Abortando.{Color.END}")
        input("\n Presiona Enter...")
        return
    if port != 53:
        print(f"\n {Color.YELLOW}Puerto {port}: NO se toca el :53 ni systemd-resolved.{Color.END}")
        print(f" {Color.YELLOW}Convive con SlowDNS. Úsalo en modo DIRECTO (mdnsResolvers = IP:{port}).{Color.END}")

    print(f"\n {Color.YELLOW}1) Dependencias...{Color.END}")
    need = [p for p in ("curl", "wget", "unzip") if not shutil.which(p)]
    if not need:
        print(f"  {Color.GREEN}✓ Ya presentes (curl/wget/unzip){Color.END}")
    elif apt_install(need):
        print(f"  {Color.GREEN}✓ Instaladas{Color.END}")
    else:
        # apt puede estar bloqueado por otro proceso; si lo esencial ya está, seguimos.
        still = [p for p in need if not shutil.which(p)]
        if not still:
            print(f"  {Color.GREEN}✓ Presentes (apt ocupado, pero no hacían falta){Color.END}")
        else:
            print(f"  {Color.RED}✗ Faltan: {', '.join(still)} (apt ocupado/bloqueado). Instálalas y reintenta.{Color.END}")
            input("\n Presiona Enter...")
            return

    print(f"\n {Color.YELLOW}2) Verificando puerto {port}...{Color.END}")
    udp_host = detect_public_ip()
    if udp_host:
        print(f"  {Color.GREEN}✓ Bindeará solo la IP pública {udp_host} (no toca el stub 127.0.0.53){Color.END}")
    else:
        print(f"  {Color.YELLOW}No se detectó IP pública; se usará 0.0.0.0 (puede requerir liberar el stub).{Color.END}")
    if port == 53:
        if not liberar_puerto53():
            input("\n Presiona Enter...")
            return
    else:
        # Puerto alto: no se toca el 53. Solo avisar si ya está ocupado.
        owner = _port_owner(port)
        if owner:
            print(f"  {Color.RED}✗ :{port} ya está ocupado por: {owner}{Color.END}")
            print(f"  {Color.YELLOW}Elige otro puerto libre y reintenta.{Color.END}")
            input("\n Presiona Enter...")
            return
    print(f"  {Color.GREEN}✓ :{port} disponible{Color.END}")

    print(f"\n {Color.YELLOW}3) Descargando server MasterDNS...{Color.END}")
    if not download_and_extract():
        print(f"  {Color.RED}✗ Falló la descarga del server. Abortando.{Color.END}")
        input("\n Presiona Enter...")
        return
    print(f"  {Color.GREEN}✓ Binario y config listos{Color.END}")

    # Dejar los topes del server al MÁXIMO (el cliente pide dentro de estos).
    if tune_server_config_max():
        print(f"  {Color.GREEN}✓ Topes del server al máximo (ARQ 8000, DL 4096, UP 150, batch 20){Color.END}")

    print(f"\n {Color.YELLOW}4) Escribiendo clave fija compartida...{Color.END}")
    write_key(MASTER_KEY)
    save_info(domain, ENC_METHOD, MASTER_KEY, udp_host, port)
    print(f"  {Color.GREEN}✓ Key escrita{Color.END}")

    print(f"\n {Color.YELLOW}5) Creando servicio systemd...{Color.END}")
    try:
        create_systemd_unit(domain, ENC_METHOD, udp_host, port)
        print(f"  {Color.GREEN}✓ Unit creada{Color.END}")
    except Exception as e:
        print(f"  {Color.RED}✗ Error creando unit: {e}{Color.END}")
        input("\n Presiona Enter...")
        return

    print(f"\n {Color.YELLOW}6) Activando servicio...{Color.END}")
    if enable_and_start():
        print(f"  {Color.GREEN}✓ MasterDNS activo{Color.END}")
    else:
        print(f"  {Color.RED}✗ El servicio NO arrancó. Revisa: journalctl -u mdns-server -n 100 --no-pager{Color.END}")

    print_line()
    print(f" {Color.CYAN}DATOS PARA EL GENERADOR (GEN):{Color.END}")
    print(f"   {Color.CYAN}ServerIP flag:{Color.END} {Color.GREEN}mdns{Color.END}")
    print(f"   {Color.CYAN}mdnsDomains :{Color.END} {Color.GREEN}{domain}{Color.END}")
    print(f"   {Color.CYAN}mdnsKey     :{Color.END} {Color.GREEN}{MASTER_KEY}{Color.END}")
    print(f"   {Color.CYAN}mdnsEncMethod:{Color.END} {Color.GREEN}{ENC_METHOD}{Color.END} (XOR)")
    if port == 53:
        print(f"   {Color.CYAN}mdnsResolvers:{Color.END} {Color.GREEN}(vacío = pool por defecto; o el DNS del operador){Color.END}")
    else:
        ip_txt = udp_host if udp_host else "IP_DE_LA_VPS"
        print(f"   {Color.CYAN}mdnsResolvers:{Color.END} {Color.GREEN}{ip_txt}:{port}{Color.END}  {Color.YELLOW}(DIRECTO obligatorio en puerto {port}){Color.END}")
        print(f"   {Color.YELLOW}Nota: en puerto {port} NO hay modo recursivo (los resolvers públicos solo usan :53).{Color.END}")
    print_line()
    input("\n Presiona Enter...")


# -----------------------------
# STOP / UNINSTALL
# -----------------------------
def stop_flow():
    ensure_root()
    run(["systemctl", "stop", "mdns-server"], capture=True)
    run(["systemctl", "disable", "mdns-server"], capture=True)
    run(["pkill", "-f", "mdns-server"], capture=True)
    # MasterDNS no añade iptables (bindea :53 directo) -> no hay reglas que limpiar.
    print(f"\n {Color.GREEN}✓ MasterDNS detenido. (No deja iptables; :53 queda libre.){Color.END}")


def uninstall_flow():
    ensure_root()
    run(["systemctl", "stop", "mdns-server"], capture=True)
    run(["systemctl", "disable", "mdns-server"], capture=True)
    run(["pkill", "-f", "mdns-server"], capture=True)
    removed = []
    for p in [SERVER_BIN, CONFIG_FILE, KEY_FILE, INFO_FILE, UNIT_PATH]:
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
    print(f"\n {Color.GREEN}Desinstalación completada.{Color.END}")


# -----------------------------
# MENU
# -----------------------------
def menu_mdns():
    while True:
        try:
            clear_screen()
            print(f"{Color.CYAN}+------------------ MASTERDNS (MoraTech) ------------------+{Color.END}")
            try:
                s = run(["systemctl", "is-active", "mdns-server"], capture=True)
                active = getattr(s, "stdout", "").strip() == "active"
            except Exception:
                active = False
            status_txt = f"{Color.GREEN}ACTIVO{Color.END}" if active else f"{Color.RED}INACTIVO{Color.END}"
            print(f" {Color.YELLOW}Estado:{Color.END} {status_txt}")
            print_line()
            print(f" {Color.GREEN}1.{Color.END} Instalar / Iniciar")
            print(f" {Color.GREEN}2.{Color.END} Detener")
            print(f" {Color.GREEN}3.{Color.END} Info (datos para el GEN)")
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
                info = {"domain": "No configurado", "method": ENC_METHOD, "key": MASTER_KEY}
                if os.path.exists(INFO_FILE):
                    try:
                        with open(INFO_FILE) as f:
                            info = json.load(f)
                    except Exception:
                        pass
                _port = info.get("port", 53)
                _host = info.get("udp_host") or "IP_DE_LA_VPS"
                print_line()
                print(f" {Color.CYAN}ServerIP flag :{Color.END} {Color.GREEN}mdns{Color.END}")
                print(f" {Color.CYAN}mdnsDomains  :{Color.END} {Color.GREEN}{info.get('domain')}{Color.END}")
                print(f" {Color.CYAN}mdnsKey      :{Color.END} {Color.YELLOW}{info.get('key')}{Color.END}")
                print(f" {Color.CYAN}mdnsEncMethod:{Color.END} {Color.GREEN}{info.get('method')}{Color.END}")
                print(f" {Color.CYAN}Puerto UDP   :{Color.END} {Color.GREEN}{_port}{Color.END}")
                if _port != 53:
                    print(f" {Color.CYAN}mdnsResolvers:{Color.END} {Color.GREEN}{_host}:{_port}{Color.END} {Color.YELLOW}(DIRECTO){Color.END}")
                input(f"\n{Color.CYAN}Presiona Enter para volver...{Color.END}")
            elif choice == "4":
                if os.path.exists(UNIT_PATH):
                    print(f"\n {Color.YELLOW}journalctl -u mdns-server (nuevas, Ctrl+C para salir){Color.END}\n")
                    try:
                        run(["bash", "-c", "journalctl -u mdns-server -n 0 --no-pager -f --since \"now\""])
                    except KeyboardInterrupt:
                        pass
                else:
                    print(f"\n {Color.RED}No hay servicio instalado.{Color.END}")
                    input(f"\n{Color.CYAN}Presiona Enter...{Color.END}")
            elif choice == "5":
                confirm = input(f"{Color.YELLOW}¿Eliminar todo (binario, key, unit)? (s/N): {Color.END}").strip().lower()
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
