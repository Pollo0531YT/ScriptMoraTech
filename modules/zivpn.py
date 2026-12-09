#!/usr/bin/env python3
"""
Módulo ZIVPN (MoraTech) — UDP (base Hysteria v1)
================================================
Instala y gestiona el servidor **ZIVPN UDP** (zahidbd2/udp-zivpn, release 1.4.9)
como protocolo UDP con obfs + port-hopping. Es el mismo método que usa
GamerTech VPN (ZIVPN UDP, isZivpn=true, tunnelType=10): un core estilo Hysteria
v1 con autenticación por lista de passwords.

Diseño (estilo MoraTech, igual que hysteria.py):
  - Detecta estado con `systemctl is-active`.
  - Descarga el binario oficial, escribe /etc/zivpn/config.json, genera cert
    autofirmado, crea el servicio systemd (sobrevive reboot con `enable`), abre
    iptables/ufw + el rango de port-hopping, guarda en protocols.json.
  - Detiene: stop+disable del servicio, limpia iptables, actualiza protocols.json.

NOTA: el servidor ZIVPN solo necesita listen/cert/key/obfs/auth. El ancho de
banda (up/down) y la ventana de recepción son del CLIENTE (la app), no del
server; se muestran como sugerencia en el GEN para configurar la app.
"""
import json
import os
import subprocess
import time
from pathlib import Path

from modules.common import Color, PROTOCOLS_FILE, clear_screen, print_banner, print_line
import moratech

# ── Rutas / constantes ────────────────────────────────────────────────────────
ZIV_DIR = Path('/etc/zivpn')
CERT = ZIV_DIR / 'zivpn.crt'
KEY = ZIV_DIR / 'zivpn.key'
CONF = ZIV_DIR / 'config.json'
BIN = Path('/usr/local/bin/zivpn')

SVC = 'zivpn'
RELEASE = 'udp-zivpn_1.4.9'          # release fijado del repo zahidbd2/udp-zivpn

DEFAULT_PORT = '5667'                 # puerto UDP real de escucha
DEFAULT_OBFS = 'zivpn'               # obfs por defecto del core ZIVPN
DEFAULT_HOP = '6000:19999'           # rango de port-hopping (DNAT -> puerto real)
DEFAULT_PASS = 'zi'                  # password por defecto del instalador oficial

# Sugerencias para el CLIENTE (no van en el config del server)
CLIENT_UP = 45
CLIENT_DOWN = 100
CLIENT_RECV_WINDOW = 15              # MiB (la app lo expande a bytes)

MODULES_DIR = Path(__file__).resolve().parent


# ── Helpers ───────────────────────────────────────────────────────────────────
def _arch():
    m = subprocess.run(['uname', '-m'], capture_output=True, text=True).stdout.strip()
    if m in ('x86_64', 'amd64'):
        return 'amd64'
    if m in ('aarch64', 'arm64'):
        return 'arm64'
    if m in ('armv7l', 'armv7', 'armv6l'):
        return 'arm'
    return 'amd64'


def _run(cmd, **kw):
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)


def _has(cmd):
    return subprocess.run(['which', cmd], capture_output=True).returncode == 0


def _svc_active(name):
    r = subprocess.run(['systemctl', 'is-active', name], capture_output=True, text=True)
    return r.stdout.strip() == 'active'


def _public_ip():
    for url in ('https://api.ipify.org', 'https://ifconfig.me', 'https://icanhazip.com'):
        r = subprocess.run(['curl', '-fsSL', '--max-time', '5', url], capture_output=True, text=True)
        ip = r.stdout.strip()
        if ip and 6 < len(ip) < 40 and ' ' not in ip:
            return ip
    return 'TU_IP'


def _download(url, dest):
    dest = str(dest)
    r = _run(['wget', '-qO', dest, url])
    if r.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
        _run(['curl', '-fsSL', '-o', dest, url])
    ok = os.path.exists(dest) and os.path.getsize(dest) > 100000
    if ok:
        os.chmod(dest, 0o755)
    return ok


def _ensure_dir():
    ZIV_DIR.mkdir(parents=True, exist_ok=True)


def _gen_cert():
    """Cert autofirmado (el cliente ZIVPN usa insecure=true, así que vale cualquiera)."""
    if CERT.exists() and KEY.exists():
        return True
    print(f" {Color.YELLOW}Generando certificado autofirmado...{Color.END}")
    r = subprocess.run(
        ['openssl', 'req', '-new', '-newkey', 'rsa:4096', '-days', '3650', '-nodes', '-x509',
         '-subj', '/C=US/ST=California/L=Los Angeles/O=Example Corp/OU=IT Department/CN=zivpn',
         '-keyout', str(KEY), '-out', str(CERT)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0 and CERT.exists() and KEY.exists()


def _apply_sysctl():
    """Buffers UDP grandes (como el instalador oficial)."""
    _run(['sysctl', '-w', 'net.core.rmem_max=16777216'])
    _run(['sysctl', '-w', 'net.core.wmem_max=16777216'])


def _write_systemd():
    content = f"""[Unit]
Description=zivpn VPN Server (MoraTech)
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory={ZIV_DIR}
ExecStart={BIN} server -c {CONF}
Restart=always
RestartSec=3
Environment=ZIVPN_LOG_LEVEL=info
CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_BIND_SERVICE CAP_NET_RAW
AmbientCapabilities=CAP_NET_ADMIN CAP_NET_BIND_SERVICE CAP_NET_RAW
NoNewPrivileges=true
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
"""
    with open(f'/etc/systemd/system/{SVC}.service', 'w') as f:
        f.write(content)
    _run(['systemctl', 'daemon-reload'])


def _open_ports(listen_port, hop_range):
    """Abre el puerto real y redirige el rango de port-hopping hacia él (UDP)."""
    _run(['iptables', '-I', 'INPUT', '-p', 'udp', '--dport', str(listen_port), '-j', 'ACCEPT'])
    if _has('ufw'):
        _run(['ufw', 'allow', f'{listen_port}/udp'])
    if hop_range and ':' in hop_range:
        a, b = hop_range.split(':', 1)
        _run(['iptables', '-t', 'nat', '-A', 'PREROUTING', '-p', 'udp',
              '--dport', f'{a}:{b}', '-j', 'DNAT', '--to-destination', f':{listen_port}'])
        _run(['iptables', '-I', 'INPUT', '-p', 'udp', '--dport', f'{a}:{b}', '-j', 'ACCEPT'])
        if _has('ufw'):
            _run(['ufw', 'allow', f'{a}:{b}/udp'])
    if _has('netfilter-persistent'):
        _run(['netfilter-persistent', 'save'])


def _close_ports(listen_port, hop_range):
    _run(['iptables', '-D', 'INPUT', '-p', 'udp', '--dport', str(listen_port), '-j', 'ACCEPT'])
    if hop_range and ':' in hop_range:
        a, b = hop_range.split(':', 1)
        _run(['iptables', '-t', 'nat', '-D', 'PREROUTING', '-p', 'udp',
              '--dport', f'{a}:{b}', '-j', 'DNAT', '--to-destination', f':{listen_port}'])
        _run(['iptables', '-D', 'INPUT', '-p', 'udp', '--dport', f'{a}:{b}', '-j', 'ACCEPT'])
    if _has('netfilter-persistent'):
        _run(['netfilter-persistent', 'save'])


def _save_protocol(key, data):
    try:
        protocols = json.loads(PROTOCOLS_FILE.read_text()) if PROTOCOLS_FILE.exists() else {}
    except Exception:
        protocols = {}
    protocols[key] = data
    PROTOCOLS_FILE.write_text(json.dumps(protocols, indent=4))


def _del_protocol(key):
    try:
        protocols = json.loads(PROTOCOLS_FILE.read_text())
    except Exception:
        return
    if key in protocols:
        protocols[key]['enabled'] = False
        PROTOCOLS_FILE.write_text(json.dumps(protocols, indent=4))


def _load_saved():
    try:
        protocols = json.loads(PROTOCOLS_FILE.read_text()) if PROTOCOLS_FILE.exists() else {}
        return protocols.get('zivpn', {})
    except Exception:
        return {}


def _pause():
    input(f"\n {Color.CYAN}Presiona Enter...{Color.END}")


# ── Instalar / Reconfigurar ─────────────────────────────────────────────────────
def install():
    clear_screen(); print_banner(); print_line()
    print(f" {Color.CYAN}INSTALAR / RECONFIGURAR ZIVPN (UDP){Color.END}")
    print_line()

    prev = _load_saved()
    def_port = str(prev.get('port', DEFAULT_PORT))
    def_obfs = prev.get('obfs', DEFAULT_OBFS)
    def_hop = prev.get('hop', DEFAULT_HOP)
    def_pass = ','.join(prev.get('passwords', [DEFAULT_PASS]))

    port = input(f"\n {Color.GREEN}Puerto UDP de escucha (Enter = {def_port}): {Color.END}").strip() or def_port
    obfs = input(f" {Color.GREEN}OBFS (Enter = {def_obfs}): {Color.END}").strip() or def_obfs
    pass_in = input(f" {Color.GREEN}Passwords separados por coma (Enter = {def_pass}): {Color.END}").strip() or def_pass
    hop = input(f" {Color.GREEN}Rango port-hopping (Enter = {def_hop}, 'no' = sin hopping): {Color.END}").strip() or def_hop
    if hop.lower() in ('no', 'none', '-'):
        hop = ''

    passwords = [p.strip() for p in pass_in.split(',') if p.strip()] or [DEFAULT_PASS]

    try:
        # Si ya estaba corriendo, detener antes de reconfigurar (evita choque de puerto)
        _run(['systemctl', 'stop', SVC])

        _ensure_dir()
        if not _gen_cert():
            print(f" {Color.RED}✗ No se pudo generar el certificado (¿openssl instalado?){Color.END}")
            return _pause()

        if not BIN.exists():
            asset = {'amd64': 'udp-zivpn-linux-amd64',
                     'arm64': 'udp-zivpn-linux-arm64',
                     'arm': 'udp-zivpn-linux-arm'}[_arch()]
            url = f'https://github.com/zahidbd2/udp-zivpn/releases/download/{RELEASE}/{asset}'
            print(f" {Color.YELLOW}Descargando binario ZIVPN ({url})...{Color.END}")
            if not _download(url, BIN):
                print(f" {Color.RED}✗ No se pudo descargar el binario ZIVPN para {_arch()}.{Color.END}")
                if _arch() != 'amd64':
                    print(f" {Color.YELLOW}  (El release 1.4.9 trae amd64 seguro; para ARM revisa zi2.sh del repo.){Color.END}")
                return _pause()
            print(f" {Color.GREEN}✓ Binario ZIVPN instalado{Color.END}")

        _apply_sysctl()

        # Config del server (minimal, igual que el oficial)
        cfg = {
            "listen": f":{port}",
            "cert": str(CERT),
            "key": str(KEY),
            "obfs": obfs,
            "auth": {"mode": "passwords", "config": passwords},
        }
        CONF.write_text(json.dumps(cfg, indent=2))

        _write_systemd()
        _run(['systemctl', 'enable', SVC])
        _run(['systemctl', 'restart', SVC])
        time.sleep(2)

        _open_ports(port, hop)

        ip = _public_ip()
        if _svc_active(SVC):
            print(f"\n {Color.GREEN}✓ ZIVPN ACTIVO en :{port} (obfs {obfs}){Color.END}")
            if hop:
                print(f" {Color.CYAN}Port-hopping {hop} -> {port}{Color.END}")
            print_line()
            print(f" {Color.CYAN}>> DATOS PARA LA APP (ZIVPN / GamerTech) <<{Color.END}")
            print(f"   Servidor UDP : {Color.GREEN}{ip}:{port}{Color.END}" + (f"  (o rango {hop})" if hop else ""))
            print(f"   Password     : {Color.GREEN}{passwords[0]}{Color.END}" + (f"  (otros: {', '.join(passwords[1:])})" if len(passwords) > 1 else ""))
            print(f"   OBFS         : {Color.GREEN}{obfs}{Color.END}")
            print(f"   Up / Down    : {Color.GREEN}{CLIENT_UP} / {CLIENT_DOWN} mbps{Color.END}  (sugerido, lo pone el cliente)")
            print(f"   Recv window  : {Color.GREEN}{CLIENT_RECV_WINDOW}{Color.END}  (MiB, sugerido)")
            print_line()
            print(f" {Color.YELLOW}MagisVPN (futuro): isZivpn=true, tunnelType=10, zivpnPassword={passwords[0]}, zivpnObfs={obfs}{Color.END}")
        else:
            print(f"\n {Color.RED}✗ El servicio no arrancó. Revisa: journalctl -u {SVC} -n 30{Color.END}")

        _save_protocol('zivpn', {
            "enabled": True, "port": int(port), "obfs": obfs,
            "hop": hop, "passwords": passwords,
        })
        moratech.log_action("admin", f"ZIVPN instalado en :{port} (obfs {obfs})")
    except Exception as e:
        print(f"\n {Color.RED}✗ Error: {e}{Color.END}")
        import traceback; traceback.print_exc()
    _pause()


# ── Detener ─────────────────────────────────────────────────────────────────
def stop():
    info = _load_saved()
    port = info.get('port', DEFAULT_PORT)
    hop = info.get('hop', DEFAULT_HOP)
    _run(['systemctl', 'stop', SVC])
    _run(['systemctl', 'disable', SVC])
    _close_ports(port, hop)
    _del_protocol('zivpn')
    print(f"\n {Color.GREEN}✓ ZIVPN detenido{Color.END}")
    moratech.log_action("admin", "ZIVPN detenido")
    _pause()


# ── Menú ───────────────────────────────────────────────────────────────────
def _estado():
    return f"{Color.GREEN}ACTIVO{Color.END}" if _svc_active(SVC) else f"{Color.RED}inactivo{Color.END}"


def menu_zivpn():
    while True:
        clear_screen(); print_banner(); print_line()
        print(f" {Color.CYAN}ZIVPN (UDP · base Hysteria v1){Color.END}")
        print_line()
        print(f" Estado: {_estado()}")
        print_line()
        print(f" {Color.GREEN}[1]{Color.END} ➮ Instalar / Reconfigurar ZIVPN")
        print(f" {Color.GREEN}[2]{Color.END} ➮ Detener ZIVPN")
        print(f" {Color.GREEN}[3]{Color.END} ➮ Ver log (journalctl)")
        print_line()
        print(f" {Color.RED}[0]{Color.END} ⇦ {Color.YELLOW}Volver{Color.END}")
        print_line()

        choice = input(f" {Color.CYAN}►{Color.END} Opción: ").strip()
        if choice == '1':
            install()
        elif choice == '2':
            stop()
        elif choice == '3':
            subprocess.run(['journalctl', '-u', SVC, '-n', '40', '--no-pager'])
            _pause()
        elif choice == '0':
            break
