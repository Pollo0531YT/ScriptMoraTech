#!/usr/bin/env python3
"""
Hysteria AUTH service (MoraTech)
--------------------------------
Valida el `user:pass` que envía el servidor Hysteria contra los USUARIOS REALES
del sistema Linux (`/etc/shadow`), NO contra users.json.

Motivo: MoraTech y el sincronizador postgres crean usuarios de verdad con
`useradd` + `chpasswd` (ssh y token por igual). `/etc/shadow` es la fuente de
verdad y existe siempre; users.json es solo caché (checkuser/banner/menú) y puede
no estar en todas las VPS. Misma lógica que `moratech_sync.shadow_info()`.

- Hysteria v1 (auth.mode=external, config.http -> /auth/v1):
    recibe {"addr","payload"(base64),...} y responde {"ok","msg"}
- Hysteria v2 (auth.type=http, http.url -> /auth/v2):
    recibe {"addr","auth",...} y responde {"ok","id"}

Corre SOLO en 127.0.0.1 y como root (para poder leer /etc/shadow).
Uso: python3 hysteria_auth.py [puerto]   (default 8686)
"""
import base64
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path

from flask import Flask, request, jsonify

CONFIG_DIR = Path.home() / '.moratech'
LOG_FILE = CONFIG_DIR / 'hysteria_auth.log'

app = Flask(__name__)


def _log(msg):
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, 'a') as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


def _password_ok(password, pw_hash):
    """True/False si la clave coincide con el hash de /etc/shadow; None si no se pudo verificar."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            import crypt  # deprecado en 3.13, pero disponible en las VPS (igual que el sync)
        return crypt.crypt(password, pw_hash) == pw_hash
    except Exception:
        return None


def _validar(credential):
    """credential = 'user:pass'. Valida contra /etc/shadow. Devuelve (ok, user, motivo)."""
    if not credential or ':' not in credential:
        return False, '', 'formato'
    user, _, pwd = credential.partition(':')  # split en el PRIMER ':'
    user = user.strip()
    if not user:
        return False, '', 'sin_usuario'

    try:
        import spwd
        sp = spwd.getspnam(user)
    except KeyError:
        return False, user, 'no_existe'
    except PermissionError:
        return False, user, 'sin_permiso_shadow(¿corre como root?)'
    except Exception as e:
        return False, user, f'shadow:{e}'

    pw_hash = sp.sp_pwdp or ''
    # Bloqueado / sin clave utilizable
    if pw_hash.startswith('!') or pw_hash in ('', '*', '!', '!!'):
        return False, user, 'bloqueado'

    # Expiración en Linux (campo sp_expire = días desde epoch)
    today = int(time.time() // 86400)
    if sp.sp_expire not in (-1, None) and sp.sp_expire <= today:
        return False, user, 'expirado'

    # Contraseña
    match = _password_ok(pwd, pw_hash)
    if match is None:
        return False, user, 'no_verificable(crypt)'
    if not match:
        return False, user, 'password'

    return True, user, 'ok'


@app.route('/auth/v1', methods=['POST'])
def auth_v1():
    data = request.get_json(force=True, silent=True) or {}
    payload = data.get('payload') or data.get('Payload') or ''
    try:
        cred = base64.b64decode(payload).decode('utf-8', 'ignore')
    except Exception:
        cred = ''
    ok, user, motivo = _validar(cred)
    _log(f"v1 addr={data.get('addr') or data.get('Addr','?')} user={user} ok={ok} ({motivo})")
    return jsonify({"ok": bool(ok), "msg": "" if ok else motivo})


@app.route('/auth/v2', methods=['POST'])
def auth_v2():
    data = request.get_json(force=True, silent=True) or {}
    cred = data.get('auth') or data.get('Auth') or ''
    ok, user, motivo = _validar(cred)
    _log(f"v2 addr={data.get('addr') or data.get('Addr','?')} user={user} ok={ok} ({motivo})")
    # En v2, 'id' identifica al usuario para estadísticas de tráfico/límites.
    return jsonify({"ok": bool(ok), "id": user if ok else ""})


@app.route('/')
def home():
    return "Hysteria auth MoraTech OK", 200


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8686
    app.run(host='127.0.0.1', port=port, debug=False)
