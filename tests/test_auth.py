"""Login tests. Run with: venv/bin/python -m unittest discover -s tests -t ."""
import ipaddress
import os
import stat
import tempfile
import unittest
from unittest import mock

# Set before importing the app, so tests never touch the real .env, secrets, database or videos
_tmp = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(_tmp.cleanup)
os.environ.update({
    'PYTHON_DOTENV_DISABLED': '1',
    'VIDEO_DIR': os.path.join(_tmp.name, 'videos'),
    'SCRUB_DIR': os.path.join(_tmp.name, 'scrubs'),
    'DATA_DIR': os.path.join(_tmp.name, 'data'),
    'TRICKPLAY_SECRETS_FILE': os.path.join(_tmp.name, 'test-login.yaml'),
    'BEHIND_HTTPS_PROXY': 'false',
})

from flask import Flask  # noqa: E402

import auth  # noqa: E402
import config  # noqa: E402

USERNAME = 'tester'
PASSWORD = 'correct horse battery'
auth.create_secrets_file(config.SECRETS_FILE, USERNAME, PASSWORD)

import app as trickplay  # noqa: E402
import store  # noqa: E402

os.makedirs(config.VIDEO_DIR)
store.init()
CREDENTIALS = auth.load_secrets(config.SECRETS_FILE)


def new_app():
    """A small app with its own throttle"""
    app = Flask('trickplay_test', root_path=os.path.dirname(os.path.abspath(auth.__file__)))
    auth.init_app(app, CREDENTIALS)
    app.add_url_rule('/', 'index', lambda: 'library')
    app.add_url_rule('/swipe', 'swipe', lambda: 'swipe')
    app.add_url_rule('/api/thing', 'thing', lambda: {'ok': True}, methods=['GET', 'POST'])
    return app


def log_in(client, password=PASSWORD, username=USERNAME, next_path='/', **kwargs):
    return client.post('/login', data={'username': username, 'password': password, 'next': next_path}, **kwargs)


class RealAppTest(unittest.TestCase):
    def test_every_route_needs_login_unless_public(self):
        client = trickplay.app.test_client()
        checked = 0
        for rule in trickplay.app.url_map.iter_rules():
            if rule.endpoint in auth.PUBLIC_ENDPOINTS:
                continue
            for method in rule.methods - {'HEAD', 'OPTIONS'}:
                response = client.open(rule.rule, method=method)
                expected = 401 if rule.rule.startswith('/api/') else 302
                self.assertEqual(response.status_code, expected, f'{method} {rule.rule}')
                checked += 1
        self.assertGreater(checked, 10)

    def test_delete_without_login_never_reaches_the_worker(self):
        with mock.patch.object(trickplay.worker, 'delete_video') as delete_video:
            response = trickplay.app.test_client().post('/api/delete', json={'filepath': '/x.mp4'})
        self.assertEqual(response.status_code, 401)
        delete_video.assert_not_called()

    def test_pages_and_api_work_after_login(self):
        client = trickplay.app.test_client()
        self.assertEqual(log_in(client).status_code, 302)
        for path in ('/', '/swipe', '/api/files', '/api/status', '/api/tags', '/api/folders', '/api/random'):
            self.assertEqual(client.get(path).status_code, 200, path)
        self.assertIn(b'action="/logout"', client.get('/').data)

    def test_public_endpoints(self):
        client = trickplay.app.test_client()
        for path in ('/login', '/health', '/static/session.js'):
            with client.get(path) as response:
                self.assertEqual(response.status_code, 200, path)


class LoginTest(unittest.TestCase):
    def setUp(self):
        self.app = new_app()
        self.client = self.app.test_client()

    def test_wrong_credentials(self):
        self.assertEqual(log_in(self.client, password='wrong').status_code, 401)
        self.assertEqual(log_in(self.client, username='someone').status_code, 401)
        self.assertEqual(self.client.post('/login').status_code, 401)
        self.assertEqual(self.client.get('/api/thing').status_code, 401)

    def test_cookie_flags(self):
        cookie = log_in(self.client).headers['Set-Cookie']
        self.assertIn('trickplay_session=', cookie)
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        self.assertNotIn('Secure', cookie)

    def test_logout(self):
        log_in(self.client)
        self.assertEqual(self.client.get('/api/thing').status_code, 200)
        self.assertEqual(self.client.get('/logout').status_code, 405)
        self.client.post('/logout')
        self.assertEqual(self.client.get('/api/thing').status_code, 401)

    def test_forged_cookie_is_refused(self):
        self.client.set_cookie('trickplay_session', 'eyJ1c2VyIjoidGVzdGVyIn0.aaaaaa.bbbbbbbbbbbb')
        self.assertEqual(self.client.get('/api/thing').status_code, 401)

    def test_session_expires(self):
        log_in(self.client)
        with mock.patch.dict(self.app.config, PERMANENT_SESSION_LIFETIME=-1):
            self.assertEqual(self.client.get('/api/thing').status_code, 401)

    def test_changing_the_password_signs_out(self):
        cookie = log_in(self.client).headers['Set-Cookie'].split(';')[0].split('=', 1)[1]
        changed = Flask('changed')
        auth.init_app(changed, {**CREDENTIALS, 'password_hash': auth.generate_password_hash('another password')})
        changed.add_url_rule('/api/thing', 'thing', lambda: {'ok': True})
        client = changed.test_client()
        client.set_cookie('trickplay_session', cookie)
        self.assertEqual(client.get('/api/thing').status_code, 401)

    def test_next_only_returns_to_our_pages(self):
        self.assertEqual(log_in(self.client, next_path='/swipe').location, '/swipe')
        for target in ('https://evil.example', '//evil.example', '/\\evil.example', '/api/thing'):
            self.assertEqual(log_in(self.app.test_client(), next_path=target).location, '/', target)

    def test_cross_origin_writes_are_refused(self):
        log_in(self.client)
        for origin in ('http://other.stanley.arpa', 'http://localhost:9999', 'null'):
            response = self.client.post('/api/thing', headers={'Origin': origin})
            self.assertEqual(response.status_code, 403, origin)
        self.assertEqual(self.client.post('/api/thing', headers={'Origin': 'http://localhost'}).status_code, 200)

    def test_throttle(self):
        for _ in range(auth.MAX_FAILURES):
            self.assertEqual(log_in(self.client, password='wrong').status_code, 401)
        blocked = log_in(self.client)
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers['Retry-After']), 0)
        # Another address isn't affected
        self.assertEqual(log_in(self.client, environ_base={'REMOTE_ADDR': '10.0.0.9'}).status_code, 302)

    def test_throttle_expires(self):
        throttle = auth.LoginThrottle()
        with mock.patch.object(auth.time, 'monotonic', return_value=1000):
            for _ in range(auth.MAX_FAILURES):
                self.assertEqual(throttle.start_attempt('a'), 0)
            self.assertGreater(throttle.start_attempt('a'), 0)
        with mock.patch.object(auth.time, 'monotonic', return_value=1000 + auth.FAILURE_WINDOW_SECONDS):
            self.assertEqual(throttle.start_attempt('a'), 0)


class HttpsProxyTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.multiple(
            config, BEHIND_HTTPS_PROXY=True, TRUSTED_PROXIES=[ipaddress.ip_network('127.0.0.1')])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = new_app().test_client()

    def test_secure_cookie_through_the_proxy(self):
        response = log_in(self.client, headers={
            'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '10.0.0.5', 'Origin': 'https://localhost'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('Secure', response.headers['Set-Cookie'])

    def test_direct_connections_are_refused(self):
        direct = {'REMOTE_ADDR': '10.0.0.9'}
        # Pretending to be the proxy in headers doesn't help
        headers = {'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '127.0.0.1'}
        for path in ('/', '/login', '/api/thing', '/static/session.js', '/missing'):
            response = self.client.get(path, headers=headers, environ_base=direct)
            self.assertEqual(response.status_code, 403, path)
        self.assertEqual(log_in(self.client, headers=headers, environ_base=direct).status_code, 403)
        self.assertEqual(self.client.get('/health', environ_base=direct).status_code, 200)

    def test_a_stolen_cookie_is_refused_directly(self):
        headers = {'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '10.0.0.5'}
        log_in(self.client, headers=headers, base_url='https://localhost')
        ok = self.client.get('/api/thing', headers=headers, base_url='https://localhost')
        self.assertEqual(ok.status_code, 200)
        direct = self.client.get('/api/thing', headers=headers, base_url='https://localhost',
                                 environ_base={'REMOTE_ADDR': '10.0.0.9'})
        self.assertEqual(direct.status_code, 403)

    def test_proxy_address_is_required(self):
        with mock.patch.object(config, 'TRUSTED_PROXIES', []), self.assertRaises(auth.ProxyConfigError):
            new_app()

    def test_plain_http_login_is_refused(self):
        response = log_in(self.client)
        self.assertEqual(response.status_code, 400)
        self.assertIn(b'https://', response.data)

    def test_throttle_uses_the_address_nginx_added(self):
        for i in range(auth.MAX_FAILURES):
            # A client can send its own X-Forwarded-For; nginx appends the real address last
            log_in(self.client, password='wrong', headers={
                'X-Forwarded-Proto': 'https', 'X-Forwarded-For': f'1.2.3.{i}, 10.0.0.5'})
        response = log_in(self.client, headers={'X-Forwarded-Proto': 'https', 'X-Forwarded-For': '10.0.0.5'})
        self.assertEqual(response.status_code, 429)


class SecretsFileTest(unittest.TestCase):
    def load(self, text):
        path = os.path.join(_tmp.name, 'case.yaml')
        with open(path, 'w') as f:
            f.write(text)
        return auth.load_secrets(path)

    def test_created_file_is_private_and_not_overwritten(self):
        self.assertEqual(stat.S_IMODE(os.stat(config.SECRETS_FILE).st_mode), 0o600)
        with open(config.SECRETS_FILE) as f:
            self.assertNotIn(PASSWORD, f.read())
        with self.assertRaises(FileExistsError):
            auth.create_secrets_file(config.SECRETS_FILE, 'a', 'b')

    def test_missing_file(self):
        with self.assertRaisesRegex(auth.SecretsError, 'auth.py'):
            auth.load_secrets(os.path.join(_tmp.name, 'missing.yaml'))

    def test_the_example_is_refused(self):
        example = os.path.join(os.path.dirname(auth.__file__), 'secrets.example.yaml')
        with self.assertRaises(auth.SecretsError):
            auth.load_secrets(example)

    def test_invalid_files_are_refused_without_leaking_values(self):
        cases = {
            '': "'auth' section",
            'auth: {username: hunter2secret': 'not valid YAML',
            'other: {a: hunter2secret}': "unknown section 'other'",
            'auth: {passwrod: hunter2secret}': "unknown key 'auth.passwrod'",
            'auth: {username: me, password_hash: hunter2secret, session_key: x}': 'password_hash',
            'auth: {username: me, password_hash: "scrypt:1$a$b", session_key: hunter2secret}': 'session_key',
        }
        for text, expected in cases.items():
            with self.subTest(text), self.assertRaises(auth.SecretsError) as caught:
                self.load(text)
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn('hunter2secret', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
