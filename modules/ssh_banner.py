#!/usr/bin/env python3
"""
Módulo SSH BANNER - Banner por usuario con la fecha de vencimiento

OpenSSH envía el banner después de recibir el nombre de usuario, así que con
bloques "Match User" cada usuario ve su propia fecha al conectar.
"""
import os
import re
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONFIG_DIR = Path.home() / '.moratech'
USERS_FILE = CONFIG_DIR / 'users.json'

SSHD_CONFIG = Path('/etc/ssh/sshd_config')
BANNERS_CONF = Path('/etc/ssh/moratech_banners.conf')
BANNERS_DIR = Path('/etc/moratech/banners')
INCLUDE_LINE = f'Include {BANNERS_CONF}'

CR_TZ = timezone(timedelta(hours=-6))

# Texto del banner. La app oculta lo que esté entre asteriscos.
BANNER_FORMAT = '*Fecha Vencimiento: {fecha}*'

# Solo nombres seguros para escribir en sshd_config
VALID_USERNAME = re.compile(r'^[A-Za-z0-9._-]+$')


def fecha_vencimiento(expires_iso):
    """Fecha de vencimiento en hora Costa Rica (DD/MM/AAAA), sin ajustes de +/-1 día"""
    dt = datetime.fromisoformat(expires_iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CR_TZ)
    else:
        dt = dt.astimezone(CR_TZ)
    return dt.strftime('%d/%m/%Y')


def _write_if_changed(path, content):
    """Escritura atómica; retorna True si el contenido cambió"""
    try:
        if path.exists() and path.read_text() == content:
            return False
    except Exception:
        pass
    tmp = path.with_suffix(path.suffix + '.tmp')
    with open(tmp, 'w') as f:
        f.write(content)
    os.replace(tmp, path)
    return True


def _ensure_include():
    """Agrega el Include al final de sshd_config si falta. Retorna True si lo agregó"""
    text = SSHD_CONFIG.read_text()
    if INCLUDE_LINE in text.splitlines():
        return False
    if not text.endswith('\n'):
        text += '\n'
    text += f'\n# MORATECH - banner por usuario\n{INCLUDE_LINE}\n'
    _write_if_changed(SSHD_CONFIG, text)
    return True


def _remove_include():
    text = SSHD_CONFIG.read_text()
    lines = [l for l in text.splitlines()
             if l.strip() not in (INCLUDE_LINE, '# MORATECH - banner por usuario')]
    _write_if_changed(SSHD_CONFIG, '\n'.join(lines) + '\n')


def _reload_sshd():
    for service in ('ssh', 'sshd'):
        result = subprocess.run(['systemctl', 'reload', service],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode == 0:
            return


def sync_banners():
    """
    Regenera los banners de todos los usuarios desde users.json.

    - Renovar solo reescribe el archivo del usuario (sshd lo lee en cada conexión).
    - Crear/borrar cambia los bloques Match y requiere reload de sshd.

    Returns:
        tuple: (success: bool, message: str)
    """
    try:
        if not SSHD_CONFIG.exists():
            return False, "No existe /etc/ssh/sshd_config"

        users = {}
        if USERS_FILE.exists():
            with open(USERS_FILE, 'r') as f:
                users = json.load(f)

        BANNERS_DIR.mkdir(parents=True, exist_ok=True)

        match_blocks = []
        activos = set()
        for username in sorted(users):
            expires = users[username].get('expires')
            if not expires or not VALID_USERNAME.match(username):
                continue
            try:
                fecha = fecha_vencimiento(expires)
            except Exception:
                continue

            banner_file = BANNERS_DIR / username
            _write_if_changed(banner_file, BANNER_FORMAT.format(fecha=fecha) + '\n')
            activos.add(username)
            match_blocks.append(f'Match User {username}\n    Banner {banner_file}\n')

        conf = '# Generado por MORATECH - no editar a mano\n' + ''.join(match_blocks)
        conf_changed = _write_if_changed(BANNERS_CONF, conf)
        include_added = _ensure_include()

        if conf_changed or include_added:
            test = subprocess.run(['sshd', '-t'], capture_output=True, text=True)
            if test.returncode != 0:
                # Config inválida (ej: OpenSSH sin soporte de Include): revertir
                _remove_include()
                return False, f"sshd -t falló, Include revertido: {test.stderr.strip()}"
            _reload_sshd()

        # Limpiar banners de usuarios que ya no existen
        for banner_file in BANNERS_DIR.iterdir():
            if banner_file.name not in activos:
                try:
                    banner_file.unlink()
                except Exception:
                    pass

        return True, f"Banners actualizados ({len(activos)} usuarios)"

    except Exception as e:
        return False, f"Error banners: {str(e)}"
