import datetime
from urllib.parse import urlsplit

import jwt
import pytest
import requests
from flask_jwt_extended import decode_token

from AFL.automation.APIServer.APIServer import APIServer
from AFL.automation.APIServer.Client import Client
from AFL.automation.APIServer.DummyDriver import DummyDriver


SIGNING_KEY = 'offline-test-only-signing-key-do-not-deploy'
USERNAME = 'offline-test-operator'
PASSWORD = 'offline-test-only-password'
SETTINGS = {
    'AFL_API_JWT_SECRET_KEY': SIGNING_KEY,
    'AFL_API_USERNAME': USERNAME,
    'AFL_API_PASSWORD': PASSWORD,
}
CREDENTIALS = {'username': USERNAME, 'password': PASSWORD}


@pytest.fixture(autouse=True)
def clear_auth_environment(monkeypatch):
    for name in (*SETTINGS, 'AFL_CLIENT_PASSWORD'):
        monkeypatch.delenv(name, raising=False)


def make_server(tmp_path):
    server = APIServer('offline-auth-test', afl_home=tmp_path)
    server.app.testing = True
    server.add_standard_routes()
    return server


@pytest.fixture
def configured_server(tmp_path, monkeypatch):
    for name, value in SETTINGS.items():
        monkeypatch.setenv(name, value)
    return make_server(tmp_path)


def test_unconfigured_server_keeps_public_liveness_but_disables_auth(tmp_path):
    http = make_server(tmp_path).app.test_client()
    assert http.get('/is_server_live').status_code == 200
    assert http.post('/login', json=CREDENTIALS).status_code == 503
    assert http.post('/enqueue', json={}, headers={'Authorization': 'Bearer placeholder'}).status_code == 503


@pytest.mark.parametrize('setting,value', [
    ('AFL_API_USERNAME', None),
    ('AFL_API_PASSWORD', ''),
    ('AFL_API_JWT_SECRET_KEY', 'short-test-key'),
])
def test_partial_or_invalid_configuration_fails_clearly(tmp_path, monkeypatch, setting, value):
    for name, configured_value in SETTINGS.items():
        monkeypatch.setenv(name, configured_value)
    if value is None:
        monkeypatch.delenv(setting)
    else:
        monkeypatch.setenv(setting, value)
    with pytest.raises(ValueError, match=setting):
        make_server(tmp_path)


def test_configured_login_mints_a_token_for_authorized_credentials(configured_server):
    http = configured_server.app.test_client()
    response = http.post('/login', json=CREDENTIALS)
    assert response.status_code == 200
    token = response.get_json()['token']
    assert http.get('/login_test', headers={'Authorization': f'Bearer {token}'}).status_code == 200
    assert jwt.decode(token, SIGNING_KEY, algorithms=['HS256'])['sub'] == USERNAME


@pytest.mark.parametrize('payload,status', [
    ([], 400),
    ({'username': USERNAME}, 400),
    ({'username': 7, 'password': PASSWORD}, 400),
    ({'username': USERNAME, 'password': ['invalid']}, 400),
    ({'username': 'not-the-configured-user', 'password': PASSWORD}, 401),
    ({'username': USERNAME, 'password': 'not-the-configured-password'}, 401),
])
def test_login_rejects_invalid_requests(configured_server, payload, status):
    assert configured_server.app.test_client().post('/login', json=payload).status_code == status


def test_issued_token_has_finite_expiry_and_is_rejected_at_deadline(configured_server, monkeypatch):
    http = configured_server.app.test_client()
    response = http.post('/login', json=CREDENTIALS)
    assert response.status_code == 200
    token = response.get_json()['token']
    with configured_server.app.app_context():
        claims = decode_token(token)
    assert claims['exp'] - claims['iat'] == 15 * 60
    deadline = datetime.datetime.fromtimestamp(claims['exp'], datetime.timezone.utc)

    class AtExpiry(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return deadline.astimezone(tz) if tz is not None else deadline.replace(tzinfo=None)

    monkeypatch.setattr(jwt.api_jwt, 'datetime', AtExpiry)
    assert http.get('/login_test', headers={'Authorization': f'Bearer {token}'}).status_code == 401


def test_client_requires_configured_password_before_sending(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('missing credentials must not cause an HTTP request')

    monkeypatch.setattr(requests.sessions.Session, 'request', unexpected)
    client = Client('offline.invalid')
    with pytest.raises(ValueError, match='AFL_CLIENT_PASSWORD'):
        client.login(USERNAME, False)


@pytest.fixture
def offline_transport(configured_server, monkeypatch, tmp_path):
    monkeypatch.setenv('AFL_HOME', str(tmp_path))
    configured_server.create_queue(DummyDriver(), add_unqueued=False)
    http = configured_server.app.test_client()

    def transfer(self, method, url, **kwargs):
        assert urlsplit(url).hostname == 'offline.invalid'
        response = http.open(urlsplit(url).path, method=method,
                             headers=kwargs.get('headers'), json=kwargs.get('json'))
        result = requests.Response()
        result.status_code = response.status_code
        result._content = response.get_data()
        return result

    monkeypatch.setattr(requests.sessions.Session, 'request', transfer)


@pytest.mark.parametrize('mode', ['explicit', 'environment', 'constructor'])
def test_client_logs_in_with_configured_password(offline_transport, monkeypatch, mode):
    if mode == 'constructor':
        client = Client('offline.invalid', username=USERNAME, password=PASSWORD)
    else:
        client = Client('offline.invalid')
        if mode == 'explicit':
            monkeypatch.setenv('AFL_CLIENT_PASSWORD', 'wrong-environment-password')
            client.login(USERNAME, False, password=PASSWORD)
        else:
            monkeypatch.setenv('AFL_CLIENT_PASSWORD', PASSWORD)
            client.login(USERNAME, False)
    assert client.logged_in()
