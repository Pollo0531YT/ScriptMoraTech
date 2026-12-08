#!/usr/bin/env python3
"""
Módulo HYSTERIA (MoraTech) — UDP sobre QUIC
===========================================
Instala y gestiona Hysteria v1 (Hysteria1) y v2 (Hysteria2) como protocolos UDP,
usando binarios oficiales de apernet/hysteria y validando usuarios/tokens contra
los usuarios REALES del sistema (`/etc/shadow`) vía el servicio `hysteria_auth`
(ver modules/hysteria_auth.py). No depende de users.json.

Diseño (estilo MoraTech):
  - Detecta estado con `systemctl is-active` + `ss`.
  - Instala binario según arquitectura, escribe config, cert autofirmado,
    servicio systemd (sobrevive reboot con `enable`), abre iptables/ufw y
    el rango de port-hopping, guarda en protocols.json.
  - Detiene: stop+disable del servicio, limpia iptables, actualiza protocols.json.

v1 y v2 COEXISTEN: binarios y servicios separados, pero comparten el servicio de
auth y el cert. Solo cuidar que no usen el mismo puerto de escucha.
"""
import json
import os
import subprocess
import time
from pathlib import Path

from modules.common import Color, PROTOCOLS_FILE, clear_screen, print_banner, print_line
import moratech

# ── Rutas / constantes ────────────────────────────────────────────────────────
HY_DIR = Path('/etc/hysteria')
CERT = HY_DIR / 'udp.crt'
KEY = HY_DIR / 'udp.key'
CONF_V1 = HY_DIR / 'config-v1.json'
CONF_V2 = HY_DIR / 'config-v2.yaml'
BIN_V1 = Path('/usr/local/bin/hysteria-v1')
BIN_V2 = Path('/usr/local/bin/hysteria-v2')

SVC_AUTH = 'hysteria-auth'
SVC_V1 = 'hysteria-v1'
SVC_V2 = 'hysteria-v2'

AUTH_PORT = 8686            # local, lo consume el propio Hysteria
V1_VERSION = 'v1.3.5'       # último release de Hysteria 1 (EOL pero estable)

DEFAULT_PORT_V1 = '36712'
DEFAULT_PORT_V2 = '36722'
DEFAULT_OBFS = 'ADMcghPLUS'
DEFAULT_HOP = '10000:65000'   # rango de port-hopping (iptables DNAT -> puerto real)

MODULES_DIR = Path(__file__).resolve().parent  # funciona en dev y tras install


# ── Helpers ─────────────────────────────────────────────────────────────────
def _arch():
    m = subprocess.run(['uname', '-m'], capture_output=True, text=True).stdout.strip()
    if m in ('x86_64', 'amd64'):
        return 'amd64'
    if m in ('aarch64', 'arm64'):
        return 'arm64'
    if m in ('armv7l', 'armv7'):
        return 'arm'
    return 'amd64'


def _run(cmd, **kw):
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)


def _svc_active(name):
    r = subprocess.run(['systemctl', 'is-active', name], capture_output=True, text=True)
    return r.stdout.strip() == 'active'


def _download(url, dest):
    dest = str(dest)
    r = _run(['wget', '-qO', dest, url])
    if r.returncode != 0 or not os.path.exists(dest) or os.path.getsize(dest) == 0:
        # fallback a curl
        _run(['curl', '-fsSL', '-o', dest, url])
    ok = os.path.exists(dest) and os.path.getsize(dest) > 100000
    if ok:
        os.chmod(dest, 0o755)
    return ok


def _ensure_dir():
    HY_DIR.mkdir(parents=True, exist_ok=True)


def _gen_cert():
    if CERT.exists() and KEY.exists():
        return True
    print(f" {Color.YELLOW}Generando certificado autofirmado...{Color.END}")
    r = subprocess.run(
        ['openssl', 'req', '-x509', '-nodes', '-newkey', 'ec',
         '-pkeyopt', 'ec_paramgen_curve:prime256v1',
         '-keyout', str(KEY), '-out', str(CERT),
         '-days', '3650', '-subj', '/CN=bing.com'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0 and CERT.exists() and KEY.exists()


def _write_systemd(name, description, execstart, after=''):
    after_line = f"After=network.target {after}".strip()
    wants = f"Wants={after}\n" if after else ""
    content = f"""[Unit]
Description={description}
{after_line}
{wants}
[Service]
ExecStart={execstart}
Restart=on-failure
RestartSec=3
User=root
LimitNOFILE=1048576

[Install]
WantedBy=multi-user.target
"""
    with open(f'/etc/systemd/system/{name}.service', 'w') as f:
        f.write(content)
    _run(['systemctl', 'daemon-reload'])


def _ensure_auth_service():
    """Crea/arranca el servicio de auth (compartido por v1 y v2)."""
    auth_py = MODULES_DIR / 'hysteria_auth.py'
    _write_systemd(
        SVC_AUTH,
        'Hysteria Auth (MoraTech)',
        f'/usr/bin/python3 {auth_py} {AUTH_PORT}',
    )
    _run(['systemctl', 'enable', SVC_AUTH])
    _run(['systemctl', 'restart', SVC_AUTH])
    time.sleep(1)
    if _svc_active(SVC_AUTH):
        print(f" {Color.GREEN}✓ Servicio de auth activo (127.0.0.1:{AUTH_PORT}){Color.END}")
    else:
        print(f" {Color.RED}⚠ El servicio de auth no arrancó — revisa Flask (pip3 install flask){Color.END}")


def _open_ports(listen_port, hop_range):
    """Abre el puerto real y redirige el rango de port-hopping hacia él (UDP)."""
    # Puerto real
    _run(['iptables', '-I', 'INPUT', '-p', 'udp', '--dport', str(listen_port), '-j', 'ACCEPT'])
    if _has('ufw'):
        _run(['ufw', 'allow', f'{listen_port}/udp'])
    # Rango de hopping -> DNAT al puerto real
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


def _has(cmd):
    return subprocess.run(['which', cmd], capture_output=True).returncode == 0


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


# ── Instalar v1 ───────────────────────────────────────────────────────────────
def install_v1():
    clear_screen(); print_banner(); print_line()
    print(f" {Color.CYAN}INSTALAR HYSTERIA v1 (Hysteria1){Color.END}")
    print_line()

    port = input(f"\n {Color.GREEN}Puerto de escucha (default {DEFAULT_PORT_V1}): {Color.END}").strip() or DEFAULT_PORT_V1
    obfs = input(f" {Color.GREEN}OBFS (default {DEFAULT_OBFS}): {Color.END}").strip() or DEFAULT_OBFS
    hop = input(f" {Color.GREEN}Rango port-hopping (default {DEFAULT_HOP}, vacío=sin hopping): {Color.END}").strip()
    if hop == '':
        hop = DEFAULT_HOP

    try:
        _ensure_dir()
        if not _gen_cert():
            print(f" {Color.RED}✗ No se pudo generar el certificado (¿openssl instalado?){Color.END}")
            return _pause()

        if not BIN_V1.exists():
            url = f'https://github.com/apernet/hysteria/releases/download/{V1_VERSION}/hysteria-linux-{_arch()}'
            print(f" {Color.YELLOW}Descargando binario v1 ({url})...{Color.END}")
            if not _download(url, BIN_V1):
                print(f" {Color.RED}✗ No se pudo descargar el binario v1{Color.END}")
                return _pause()
            print(f" {Color.GREEN}✓ Binario v1 instalado{Color.END}")

        # Config v1 (JSON)
        cfg = {
            "listen": f":{port}",
            "protocol": "udp",
            "cert": str(CERT),
            "key": str(KEY),
            "up": "100 Mbps", "up_mbps": 100,
            "down": "100 Mbps", "down_mbps": 100,
            "disable_udp": False,
            "obfs": obfs,
            "auth": {"mode": "external", "config": {"http": f"http://127.0.0.1:{AUTH_PORT}/auth/v1"}},
        }
        CONF_V1.write_text(json.dumps(cfg, indent=4))

        _ensure_auth_service()

        _write_systemd(SVC_V1, 'Hysteria v1 Server (MoraTech)',
                       f'{BIN_V1} -c {CONF_V1} server',
                       after=f'{SVC_AUTH}.service')
        _run(['systemctl', 'enable', SVC_V1])
        _run(['systemctl', 'restart', SVC_V1])
        time.sleep(2)

        _open_ports(port, hop)

        if _svc_active(SVC_V1):
            print(f"\n {Color.GREEN}✓ Hysteria v1 ACTIVO en :{port} (obfs {obfs}){Color.END}")
            if hop:
                print(f" {Color.CYAN}Port-hopping {hop} -> {port}{Color.END}")
            print(f" {Color.CYAN}Auth: tokens y usuarios SSH validados contra /etc/shadow{Color.END}")
        else:
            print(f"\n {Color.RED}✗ El servicio no arrancó. Revisa: journalctl -u {SVC_V1} -n 30{Color.END}")

        _save_protocol('hysteria_v1', {"enabled": True, "port": int(port), "obfs": obfs, "hop": hop})
        moratech.log_action("admin", f"Hysteria v1 instalado en :{port}")
    except Exception as e:
        print(f"\n {Color.RED}✗ Error: {e}{Color.END}")
        import traceback; traceback.print_exc()
    _pause()


# ── Instalar v2 ───────────────────────────────────────────────────────────────
def install_v2():
    clear_screen(); print_banner(); print_line()
    print(f" {Color.CYAN}INSTALAR HYSTERIA v2 (Hysteria2){Color.END}")
    print_line()

    port = input(f"\n {Color.GREEN}Puerto de escucha (default {DEFAULT_PORT_V2}): {Color.END}").strip() or DEFAULT_PORT_V2
    obfs = input(f" {Color.GREEN}OBFS salamander (default {DEFAULT_OBFS}): {Color.END}").strip() or DEFAULT_OBFS
    hop = input(f" {Color.GREEN}Rango port-hopping (default {DEFAULT_HOP}, vacío=sin hopping): {Color.END}").strip()
    if hop == '':
        hop = DEFAULT_HOP

    try:
        _ensure_dir()
        if not _gen_cert():
            print(f" {Color.RED}✗ No se pudo generar el certificado{Color.END}")
            return _pause()

        if not BIN_V2.exists():
            url = f'https://github.com/apernet/hysteria/releases/latest/download/hysteria-linux-{_arch()}'
            print(f" {Color.YELLOW}Descargando binario v2 ({url})...{Color.END}")
            if not _download(url, BIN_V2):
                print(f" {Color.RED}✗ No se pudo descargar el binario v2{Color.END}")
                return _pause()
            print(f" {Color.GREEN}✓ Binario v2 instalado{Color.END}")

        # Config v2 (YAML)
        cfg = f"""listen: :{port}
tls:
  cert: {CERT}
  key: {KEY}
obfs:
  type: salamander
  salamander:
    password: {obfs}
auth:
  type: http
  http:
    url: http://127.0.0.1:{AUTH_PORT}/auth/v2
bandwidth:
  up: 100 mbps
  down: 100 mbps
masquerade:
  type: proxy
  proxy:
    url: https://news.ycombinator.com/
    rewriteHost: true
"""
        CONF_V2.write_text(cfg)

        _ensure_auth_service()

        _write_systemd(SVC_V2, 'Hysteria v2 Server (MoraTech)',
                       f'{BIN_V2} server -c {CONF_V2}',
                       after=f'{SVC_AUTH}.service')
        _run(['systemctl', 'enable', SVC_V2])
        _run(['systemctl', 'restart', SVC_V2])
        time.sleep(2)

        _open_ports(port, hop)

        if _svc_active(SVC_V2):
            print(f"\n {Color.GREEN}✓ Hysteria v2 ACTIVO en :{port} (obfs salamander {obfs}){Color.END}")
            if hop:
                print(f" {Color.CYAN}Port-hopping {hop} -> {port}{Color.END}")
            print(f" {Color.CYAN}Auth: tokens y usuarios SSH validados contra /etc/shadow{Color.END}")
        else:
            print(f"\n {Color.RED}✗ El servicio no arrancó. Revisa: journalctl -u {SVC_V2} -n 30{Color.END}")

        _save_protocol('hysteria_v2', {"enabled": True, "port": int(port), "obfs": obfs, "hop": hop})
        moratech.log_action("admin", f"Hysteria v2 instalado en :{port}")
    except Exception as e:
        print(f"\n {Color.RED}✗ Error: {e}{Color.END}")
        import traceback; traceback.print_exc()
    _pause()


# ── Detener ─────────────────────────────────────────────────────────────────
def _stop(version):
    svc = SVC_V1 if version == '1' else SVC_V2
    key = 'hysteria_v1' if version == '1' else 'hysteria_v2'
    try:
        protocols = json.loads(PROTOCOLS_FILE.read_text()) if PROTOCOLS_FILE.exists() else {}
        info = protocols.get(key, {})
        port = info.get('port', DEFAULT_PORT_V1 if version == '1' else DEFAULT_PORT_V2)
        hop = info.get('hop', DEFAULT_HOP)
    except Exception:
        port, hop = (DEFAULT_PORT_V1 if version == '1' else DEFAULT_PORT_V2), DEFAULT_HOP

    _run(['systemctl', 'stop', svc])
    _run(['systemctl', 'disable', svc])
    _close_ports(port, hop)
    _del_protocol(key)

    # Si no queda ningún Hysteria activo, apagar también el auth
    if not _svc_active(SVC_V1) and not _svc_active(SVC_V2):
        _run(['systemctl', 'stop', SVC_AUTH])
        _run(['systemctl', 'disable', SVC_AUTH])

    print(f"\n {Color.GREEN}✓ Hysteria v{version} detenido{Color.END}")
    moratech.log_action("admin", f"Hysteria v{version} detenido")
    _pause()


# ── Menú ───────────────────────────────────────────────────────────────────
def _pause():
    input(f"\n {Color.CYAN}Presiona Enter...{Color.END}")


def _estado(svc):
    return f"{Color.GREEN}ACTIVO{Color.END}" if _svc_active(svc) else f"{Color.RED}inactivo{Color.END}"


def menu_hysteria():
    while True:
        clear_screen(); print_banner(); print_line()
        print(f" {Color.CYAN}HYSTERIA (UDP / QUIC){Color.END}")
        print_line()
        print(f" Hysteria v1: {_estado(SVC_V1)}    Hysteria v2: {_estado(SVC_V2)}    Auth: {_estado(SVC_AUTH)}")
        print_line()
        print(f" {Color.GREEN}[1]{Color.END} ➮ Instalar/Reconfigurar Hysteria v1")
        print(f" {Color.GREEN}[2]{Color.END} ➮ Instalar/Reconfigurar Hysteria v2")
        print(f" {Color.GREEN}[3]{Color.END} ➮ Detener Hysteria v1")
        print(f" {Color.GREEN}[4]{Color.END} ➮ Detener Hysteria v2")
        print_line()
        print(f" {Color.RED}[0]{Color.END} ⇦ {Color.YELLOW}Volver{Color.END}")
        print_line()

        choice = input(f" {Color.CYAN}►{Color.END} Opción: ").strip()
        if choice == '1':
            install_v1()
        elif choice == '2':
            install_v2()
        elif choice == '3':
            _stop('1')
        elif choice == '4':
            _stop('2')
        elif choice == '0':
            break
