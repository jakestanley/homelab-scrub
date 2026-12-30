"""Single-user login. Every route needs a login unless its endpoint is in PUBLIC_ENDPOINTS.

Run `python auth.py` to choose a username and password and create the secrets file.
"""
import getpass
import hashlib
import hmac
import ipaddress
import os
import secrets
import sys
import threading
import time
from datetime import timedelta
from urllib.parse import urlsplit

import yaml
from flask import jsonify, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import config

SECRET_KEYS = {'auth': ('username', 'password_hash', 'session_key')}
PUBLIC_ENDPOINTS = {'login', 'health', 'static'}
# Pages the login form may return to. A fixed list, so ?next= can't point at another site.
RETURN_PATHS = ('/', '/swipe')

SESSION_LIFETIME = timedelta(days=30)
MIN_PASSWORD_LENGTH = 12
MIN_SESSION_KEY_LENGTH = 32
MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 300


class SecretsError(Exception):
    """The secrets file is missing or invalid. Messages never include secret values."""


class ProxyConfigError(Exception):
    """Proxy mode is on, but the proxy's address isn't configured."""


def load_secrets(path):
    """Read and strictly validate the secrets file, returning its auth section."""
    try:
        with open(path) as f:
            data = yaml.safe_load(f)
    except FileNotFoundError:
        raise SecretsError(f"{path} not found. Create it with: venv/bin/python auth.py") from None
    except OSError as e:
        raise SecretsError(f"Can't read {path}: {e.strerror}") from None
    except yaml.YAMLError as e:
        # The parser's own message quotes the file, which would leak secrets
        mark = getattr(e, 'problem_mark', None)
        where = f" (line {mark.line + 1})" if mark else ''
        raise SecretsError(f"{path} is not valid YAML{where}") from None

    if not isinstance(data, dict):
        raise SecretsError(f"{path} must contain an 'auth' section")
    for section in data:
        if section not in SECRET_KEYS:
            raise SecretsError(f"{path}: unknown section '{section}'. Accepted: {', '.join(SECRET_KEYS)}")
    auth = data.get('auth')
    if not isinstance(auth, dict):
        raise SecretsError(f"{path} must contain an 'auth' section")

    accepted = SECRET_KEYS['auth']
    for key in auth:
        if key not in accepted:
            raise SecretsError(f"{path}: unknown key 'auth.{key}'. Accepted: {', '.join(accepted)}")
    for key in accepted:
        if not isinstance(auth.get(key), str) or not auth[key]:
            raise SecretsError(f"{path}: 'auth.{key}' must be a non-empty string")
    if not auth['password_hash'].startswith(('scrypt:', 'pbkdf2:')) or auth['password_hash'].count('$') != 2:
        raise SecretsError(f"{path}: 'auth.password_hash' is not a password hash. Create one with: venv/bin/python auth.py")
    if len(auth['session_key']) < MIN_SESSION_KEY_LENGTH:
        raise SecretsError(f"{path}: 'auth.session_key' must be at least {MIN_SESSION_KEY_LENGTH} characters")
    return auth


class LoginThrottle:
    """Limits login attempts per client address. In memory, so a restart clears it."""

    def __init__(self):
        self._lock = threading.Lock()
        self._attempts = {}

    def start_attempt(self, address):
        """Record an attempt. Returns 0 if it may go ahead, otherwise the seconds to wait."""
        now = time.monotonic()
        with self._lock:
            recent = {}
            for known, times in self._attempts.items():
                times = [t for t in times if now - t < FAILURE_WINDOW_SECONDS]
                if times:
                    recent[known] = times
            self._attempts = recent

            times = recent.setdefault(address, [])
            if len(times) >= MAX_FAILURES:
                return int(FAILURE_WINDOW_SECONDS - (now - times[0])) + 1
            # Counted before the password is checked, so parallel guesses can't slip through
            times.append(now)
            return 0

    def clear(self, address):
        with self._lock:
            self._attempts.pop(address, None)


def init_app(app, credentials):
    """Require a login on every route of app, and add /login, /logout and /health."""
    if config.BEHIND_HTTPS_PROXY and not config.TRUSTED_PROXIES:
        raise ProxyConfigError(
            "BEHIND_HTTPS_PROXY is on, so TRUSTED_PROXIES must be set to the address the proxy connects from. "
            "To open the app directly over http://, set BEHIND_HTTPS_PROXY=false."
        )
    throttle = LoginThrottle()

    # Derived from both values, so changing the password also signs out every session
    app.secret_key = hashlib.sha256(
        f"{credentials['session_key']}:{credentials['password_hash']}".encode()
    ).digest()
    app.config.update(
        # Cookies are shared between ports on a host, so the name must be unique to this app
        SESSION_COOKIE_NAME='trickplay_session',
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=config.BEHIND_HTTPS_PROXY,
        PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME,
        # Otherwise a status poll in flight during logout would restore the cookie
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    if config.BEHIND_HTTPS_PROXY:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    def logged_in():
        return session.get('user') == credentials['username']

    def login_page(error=None, status=200):
        next_path = request.values.get('next')
        if next_path not in RETURN_PATHS:
            next_path = '/'
        return render_template('login.html', error=error, next_path=next_path), status

    @app.before_request
    def reject_direct_connections():
        # Must run first: everything after this relies on the proxy's X-Forwarded-* headers.
        # /health stays open for container health checks.
        if not config.BEHIND_HTTPS_PROXY or request.endpoint == 'health':
            return None
        # ProxyFix replaces remote_addr with the forwarded address; this is the actual connection's
        peer = request.environ['werkzeug.proxy_fix.orig']['REMOTE_ADDR']
        if any(ipaddress.ip_address(peer) in network for network in config.TRUSTED_PROXIES):
            return None
        app.logger.warning('Refused a direct connection from %s', peer)
        return jsonify({'error': 'Direct access refused. Use the https:// address.'}), 403

    @app.before_request
    def reject_cross_origin_writes():
        # SameSite cookies don't cover this: other *.stanley.arpa services count as the same site
        origin = request.headers.get('Origin')
        if request.method not in ('GET', 'HEAD', 'OPTIONS') and origin is not None:
            if urlsplit(origin).netloc != request.host:
                return jsonify({'error': 'Cross-origin request refused'}), 403

    @app.before_request
    def require_login():
        if request.endpoint in PUBLIC_ENDPOINTS or logged_in():
            return None
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Login required'}), 401
        return redirect(url_for('login', next=request.path))

    @app.after_request
    def prevent_caching(response):
        # So the back button doesn't show the library after logging out
        if response.mimetype in ('text/html', 'application/json'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if request.method == 'GET':
            return redirect('/') if logged_in() else login_page()

        if config.BEHIND_HTTPS_PROXY and not request.is_secure:
            return login_page('Logging in only works over HTTPS. Use the https:// address.', 400)

        wait = throttle.start_attempt(request.remote_addr)
        if wait:
            body, status = login_page('Too many failed logins. Try again in a few minutes.', 429)
            return body, status, {'Retry-After': str(wait)}

        username_ok = hmac.compare_digest(
            request.form.get('username', '').encode(), credentials['username'].encode())
        # Always checked, so response time doesn't reveal whether the username was right
        password_ok = check_password_hash(credentials['password_hash'], request.form.get('password', ''))
        if not (username_ok and password_ok):
            app.logger.warning('Failed login from %s', request.remote_addr)
            return login_page('Wrong username or password.', 401)

        throttle.clear(request.remote_addr)
        session.clear()
        session.permanent = True
        session['user'] = credentials['username']
        next_path = request.form.get('next')
        return redirect(next_path if next_path in RETURN_PATHS else '/')

    @app.route('/logout', methods=['POST'])
    def logout():
        session.clear()
        return redirect(url_for('login'))

    @app.route('/health')
    def health():
        return jsonify({'status': 'ok'})


def create_secrets_file(path, username, password):
    """Write a new secrets file, readable only by its owner. Never overwrites one."""
    content = yaml.safe_dump({'auth': {
        'username': username,
        'password_hash': generate_password_hash(password),
        'session_key': secrets.token_hex(32),
    }}, sort_keys=False)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(content)


def main():
    path = config.SECRETS_FILE
    if os.path.exists(path):
        sys.exit(f"{path} already exists. To set a new login, delete it and run this again.")
    username = input('Username: ').strip()
    if not username:
        sys.exit('The username is empty.')
    password = getpass.getpass('Password: ')
    if len(password) < MIN_PASSWORD_LENGTH:
        sys.exit(f'The password must be at least {MIN_PASSWORD_LENGTH} characters.')
    if getpass.getpass('Password again: ') != password:
        sys.exit("The passwords don't match.")
    create_secrets_file(path, username, password)
    print(f'Created {path}. Restart the app to use it.')


if __name__ == '__main__':
    main()
