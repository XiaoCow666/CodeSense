from app import create_app
from config import TestingConfig as _TestingConfig


def _build_app(tmp_path, monkeypatch):
    database_path = tmp_path / 'security-headers.db'
    session_path = tmp_path / 'sessions'
    monkeypatch.setattr(
        _TestingConfig,
        'SQLALCHEMY_DATABASE_URI',
        f'sqlite:///{database_path}',
    )
    monkeypatch.setenv('SESSION_FILE_DIR', str(session_path))
    return create_app('testing')


def test_dynamic_responses_have_security_and_privacy_headers(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    response = app.test_client().get('/login')

    assert response.status_code == 200
    assert response.headers['X-Content-Type-Options'] == 'nosniff'
    assert response.headers['X-Frame-Options'] == 'SAMEORIGIN'
    assert response.headers['X-Permitted-Cross-Domain-Policies'] == 'none'
    assert "object-src 'none'" in response.headers['Content-Security-Policy']
    assert "frame-ancestors 'self'" in response.headers['Content-Security-Policy']
    assert 'microphone=(self)' in response.headers['Permissions-Policy']
    assert response.headers['Cache-Control'] == 'private, no-store, max-age=0'
    assert response.headers['Pragma'] == 'no-cache'
    assert response.headers['Expires'] == '0'
    assert 'Strict-Transport-Security' not in response.headers


def test_hsts_requires_both_production_config_and_https(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    app.config['CODESENSE_CONFIG_NAME'] = 'production'
    client = app.test_client()

    insecure = client.get('/login', base_url='http://127.0.0.1:5002')
    secure = client.get('/login', base_url='https://codesense.example')

    assert 'Strict-Transport-Security' not in insecure.headers
    assert secure.headers['Strict-Transport-Security'] == (
        'max-age=31536000; includeSubDomains'
    )


def test_static_assets_are_not_forced_to_no_store(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch)
    response = app.test_client().get('/static/css/style.css')

    assert response.status_code == 200
    assert 'no-store' not in response.headers.get('Cache-Control', '')
    assert "object-src 'none'" in response.headers['Content-Security-Policy']
