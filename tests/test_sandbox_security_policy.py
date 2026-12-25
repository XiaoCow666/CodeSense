import os
from unittest.mock import patch

import pytest
from flask import Flask

from utils import sandbox_runner
from utils.guided_cpp import check_fill_syntax, check_submission_syntax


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


def _assert_syntax_check_disabled():
    source = 'int main() { return 0; }'
    with patch.object(sandbox_runner, '_find_compiler', return_value='g++') as compiler, \
            patch.object(sandbox_runner.tempfile, 'TemporaryDirectory') as temporary, \
            patch.object(sandbox_runner, '_run_bounded_process', return_value={
                'reason': None, 'returncode': 0,
            }) as runner:
        assert check_fill_syntax(source, '0', '1') is None
        assert check_submission_syntax(source, source) is None
    compiler.assert_not_called()
    temporary.assert_not_called()
    runner.assert_not_called()


def test_guided_syntax_respects_disabled_app_policy():
    app = Flask(__name__)
    with app.app_context():
        _assert_syntax_check_disabled()
        app.config['LOCAL_CODE_EXECUTION_ENABLED'] = False
        _assert_syntax_check_disabled()


@pytest.mark.parametrize('config', [
    {'CODESENSE_CONFIG': 'production'},
    {'FLASK_CONFIG': 'development', 'LOCAL_CODE_EXECUTION_ENABLED': 'false'},
])
def test_guided_syntax_respects_policy_outside_app(config):
    with patch.dict(os.environ, config, clear=True):
        _assert_syntax_check_disabled()


def test_enabled_syntax_check_uses_bounded_sandbox():
    app = Flask(__name__)
    app.config['LOCAL_CODE_EXECUTION_ENABLED'] = True
    with app.app_context(), patch.dict(os.environ, {'SECRET_KEY': 'sentinel'}), \
            patch.object(sandbox_runner, '_find_compiler', return_value='g++'), \
            patch.object(sandbox_runner, '_run_bounded_process', return_value={
                'reason': None, 'returncode': 1, 'stderr': 'error: invalid expression',
            }) as runner:
        assert sandbox_runner.check_cpp_syntax('int main() { return +; }') is False
    args, kwargs = runner.call_args
    assert '-fsyntax-only' in args[0]
    assert kwargs['timeout'] == sandbox_runner.COMPILE_TIMEOUT
    assert 'SECRET_KEY' not in kwargs['env']
    assert kwargs['env']['HOME'] == kwargs['env']['TMP'] == kwargs['work_dir']
