import os
import tempfile
from unittest.mock import patch

import pytest
from flask import Flask

from app import create_app
from config import ProductionConfig
from models import db
from utils.public_url import normalize_public_base_url


@pytest.fixture()
def auth_client():
    descriptor, database_path = tempfile.mkstemp()
    app = create_app('testing')
    app.config.update(
        SQLALCHEMY_DATABASE_URI=f'sqlite:///{database_path}',
        TESTING=True,
        WTF_CSRF_ENABLED=False,
        AUTH_LOGIN_FAILURE_LIMIT=2,
        AUTH_LOGIN_FAILURE_WINDOW_SECONDS=60,
    )
    with app.app_context():
        db.create_all()

    yield app.test_client()

    with app.app_context():
        db.session.remove()
        db.drop_all()
    os.close(descriptor)
    os.unlink(database_path)


def test_repeated_login_failures_are_rate_limited(auth_client):
    for _ in range(2):
        response = auth_client.post(
            '/login',
            data={'username': 'missing-user', 'password': 'wrong-password'},
        )
        assert response.status_code == 200

    blocked = auth_client.post(
        '/login',
        data={'username': 'missing-user', 'password': 'wrong-password'},
    )

    assert blocked.status_code == 429
    assert int(blocked.headers['Retry-After']) >= 1
    assert '请求过于频繁'.encode('utf-8') in blocked.data


@pytest.mark.parametrize(
    'value',
    [
        'https://user:password@example.test',
        'https://example.test/path',
        'https://example.test?next=evil',
        'javascript://example.test',
    ],
)
def test_public_base_url_rejects_unsafe_shapes(value):
    with pytest.raises(ValueError):
        normalize_public_base_url(value)


def test_production_requires_https_public_base_url():
    app = Flask(__name__)
    app.config.from_object(ProductionConfig)
    environment = {
        'DATABASE_URL': 'sqlite:///production-security-test.db',
        'SECRET_KEY': 'x' * 64,
        'APP_BASE_URL': 'http://codesense.example.test',
    }

    with patch.dict(os.environ, environment, clear=False):
        with pytest.raises(RuntimeError, match='APP_BASE_URL'):
            ProductionConfig.init_app(app)
