import os
from unittest.mock import patch

from flask import Flask

from utils import sandbox_runner


def test_sandbox_environment_does_not_inherit_application_secrets(tmp_path):
    secret_names = (
        'DATABASE_URL',
        'SECRET_KEY',
        'OPENAI_API_KEY',
        'ZHIPU_API_KEY',
        'MAIL_PASSWORD',
        'REDIS_URL',
    )
    values = {name: f'sentinel-{name}' for name in secret_names}

    with patch.dict(os.environ, values, clear=False):
        environment = sandbox_runner._sandbox_environment(str(tmp_path), 'g++')

    assert not (set(environment) & set(secret_names))
    assert environment['HOME'] == str(tmp_path)
    assert environment['TMP'] == str(tmp_path)
    assert 'PATH' in environment


def test_disabled_local_execution_fails_closed_before_compiler_lookup():
    app = Flask(__name__)
    app.config['LOCAL_CODE_EXECUTION_ENABLED'] = False
    cases = [{'input_data': '1\n', 'expected_output': '1\n'}]

    with app.app_context(), patch.object(sandbox_runner, '_find_compiler') as compiler:
        result = sandbox_runner.run_test_cases('int main() {}', cases)

    assert result['status'] == 'unavailable'
    assert result['compiler_available'] is False
    assert result['total'] == 1
    compiler.assert_not_called()


def test_no_case_result_does_not_require_code_execution():
    app = Flask(__name__)
    app.config['LOCAL_CODE_EXECUTION_ENABLED'] = False

    with app.app_context():
        result = sandbox_runner.run_test_cases('int main() {}', [])

    assert result['status'] == 'no_cases'
