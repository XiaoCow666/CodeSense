"""
沙箱代码执行引擎
在受限环境中编译并运行 C++ 代码，对比测试用例输出。
依赖：系统已安装 g++ (MinGW on Windows / g++ on Linux)
"""
import os
import json
import subprocess
import tempfile
import platform
import re
import signal
import threading
import time
from uuid import uuid4
from typing import Any, Dict, List, Tuple

# 超时时间（秒）
COMPILE_TIMEOUT = 15
RUN_TIMEOUT = 5

# stdout/stderr 运行期间的读取上限（字节）。
MAX_OUTPUT_LEN = 4096
_READ_CHUNK_SIZE = 4096
_MAX_ERROR_DETAIL_LEN = 500
_WINDOWS_CREATE_SUSPENDED = 0x00000004


def _sandbox_environment(work_dir: str, compiler: str = '') -> Dict[str, str]:
    """Build a minimal child environment without application credentials."""

    source = os.environ
    env: Dict[str, str] = {}
    for name in ('SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT'):
        value = source.get(name)
        if value:
            env[name] = value

    path_parts = []
    if compiler:
        compiler_dir = os.path.dirname(os.path.abspath(compiler))
        if compiler_dir:
            path_parts.append(compiler_dir)
    if source.get('PATH'):
        path_parts.append(source['PATH'])
    elif os.defpath:
        path_parts.append(os.defpath)
    env['PATH'] = os.pathsep.join(path_parts)

    # Keep all conventional home/temp lookups inside the disposable work dir.
    env['HOME'] = work_dir
    env['USERPROFILE'] = work_dir
    env['TMP'] = work_dir
    env['TEMP'] = work_dir
    env['TMPDIR'] = work_dir
    env['LANG'] = 'C.UTF-8'
    env['LC_ALL'] = 'C.UTF-8'
    return env


def _local_execution_enabled(explicit_value=None) -> bool:
    if explicit_value is not None:
        return bool(explicit_value)
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            return bool(current_app.config.get('LOCAL_CODE_EXECUTION_ENABLED', False))
    except (ImportError, RuntimeError):
        pass

    config_name = (
        os.environ.get('CODESENSE_CONFIG')
        or os.environ.get('FLASK_CONFIG')
        or 'development'
    ).strip().lower()
    flag = os.environ.get('LOCAL_CODE_EXECUTION_ENABLED')
    if flag is not None and flag.strip().lower() not in {'1', 'true', 'yes', 'y', 'on'}:
        return False
    return config_name not in {'production', 'prod'}


def _normalize_output(s: str) -> str:
    """标准化输出：统一换行符、去除行尾空白、去除末尾空行"""
    s = s.replace('\r\n', '\n').replace('\r', '\n')
    lines = [line.rstrip() for line in s.split('\n')]
    # 去除末尾空行
    while lines and lines[-1] == '':
        lines.pop()
    return '\n'.join(lines)


def _find_compiler() -> str:
    """查找系统中可用的 C++ 编译器"""
    candidates = ['g++', 'g++.exe', 'c++']
    # Windows 常见 MinGW 路径
    windows_paths = [
        r'C:\MinGW\bin\g++.exe',
        r'C:\mingw64\bin\g++.exe',
        r'C:\Program Files\mingw-w64\x86_64-8.1.0-posix-seh-rt_v6-rev0\mingw64\bin\g++.exe',
        r'C:\msys64\mingw64\bin\g++.exe',
        r'C:\msys64\ucrt64\bin\g++.exe',
        # Anaconda/Miniconda 路径
        os.path.join(os.environ.get('CONDA_PREFIX', ''), 'Library', 'mingw-w64', 'bin', 'g++.exe'),
        os.path.join(os.environ.get('CONDA_PREFIX', ''), 'Library', 'bin', 'g++.exe'),
        # 用户可能安装在 E 盘
        r'E:\anaconda\Library\mingw-w64\bin\g++.exe',
        r'E:\anaconda\envs\student-eval\Library\mingw-w64\bin\g++.exe',
    ]
    if platform.system() == 'Windows':
        for path in windows_paths:
            if os.path.isfile(path):
                return path
    for cmd in candidates:
        try:
            result = subprocess.run(
                [cmd, '--version'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if result.returncode == 0:
                return cmd
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return None


class _BoundedPipeReader(threading.Thread):
    """Read one subprocess pipe without allowing it to grow unboundedly."""

    def __init__(self, stream, limit: int, name: str):
        super().__init__(name=name, daemon=True)
        self.stream = stream
        self.limit = limit
        self.data = bytearray()
        self.exceeded = False
        self.error = None
        self.finished = threading.Event()

    def run(self):
        try:
            while True:
                remaining = self.limit - len(self.data)
                # Read one extra byte once the limit is reached so an exact
                # limit remains valid while the next byte is detected.
                read_size = max(1, min(_READ_CHUNK_SIZE, remaining + 1))
                read_method = getattr(self.stream, 'read1', self.stream.read)
                chunk = read_method(read_size)
                if not chunk:
                    break

                if isinstance(chunk, str):
                    chunk = chunk.encode('utf-8', errors='replace')

                if len(chunk) > remaining:
                    if remaining > 0:
                        self.data.extend(chunk[:remaining])
                    self.exceeded = True
                    break

                self.data.extend(chunk)
        except Exception as exc:
            self.error = exc
        finally:
            self.finished.set()


def _close_pipe(stream) -> None:
    if stream is None:
        return
    try:
        stream.close()
    except Exception:
        pass


def _process_creation_kwargs() -> Dict[str, Any]:
    """Create each sandbox command isolated and suspended until setup completes."""

    if os.name == 'nt':
        return {
            'creationflags': (
                getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
                | _WINDOWS_CREATE_SUSPENDED
            ),
        }
    return {'start_new_session': True}


def _create_process_job(process):
    """Attach a Windows child to a kill-on-close job when available."""

    if os.name != 'nt':
        return None

    try:
        import ctypes
        from ctypes import wintypes

        class _BasicLimitInformation(ctypes.Structure):
            _fields_ = [
                ('PerProcessUserTimeLimit', ctypes.c_longlong),
                ('PerJobUserTimeLimit', ctypes.c_longlong),
                ('LimitFlags', wintypes.DWORD),
                ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t),
                ('ActiveProcessLimit', wintypes.DWORD),
                ('Affinity', ctypes.c_size_t),
                ('PriorityClass', wintypes.DWORD),
                ('SchedulingClass', wintypes.DWORD),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [
                ('ReadOperationCount', ctypes.c_ulonglong),
                ('WriteOperationCount', ctypes.c_ulonglong),
                ('OtherOperationCount', ctypes.c_ulonglong),
                ('ReadTransferCount', ctypes.c_ulonglong),
                ('WriteTransferCount', ctypes.c_ulonglong),
                ('OtherTransferCount', ctypes.c_ulonglong),
            ]

        class _ExtendedLimitInformation(ctypes.Structure):
            _fields_ = [
                ('BasicLimitInformation', _BasicLimitInformation),
                ('IoInfo', _IoCounters),
                ('ProcessMemoryLimit', ctypes.c_size_t),
                ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryUsed', ctypes.c_size_t),
                ('PeakJobMemoryUsed', ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.INT,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job_handle = kernel32.CreateJobObjectW(None, None)
        if not job_handle:
            return None

        limits = _ExtendedLimitInformation()
        # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        limits.BasicLimitInformation.LimitFlags = 0x2000
        if not kernel32.SetInformationJobObject(
            job_handle,
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ) or not kernel32.AssignProcessToJobObject(
            job_handle, wintypes.HANDLE(int(process._handle))
        ):
            kernel32.CloseHandle(job_handle)
            return None

        return kernel32, job_handle
    except (AttributeError, OSError, TypeError, ValueError):
        return None


def _close_process_job(job) -> None:
    if not job:
        return
    kernel32, job_handle = job
    try:
        kernel32.CloseHandle(job_handle)
    except (OSError, TypeError, ValueError):
        pass


def _resume_process(process) -> Tuple[bool, str]:
    """Resume a Windows process after its kill-on-close job is attached."""

    if os.name != 'nt':
        return True, ''

    try:
        import ctypes
        from ctypes import wintypes

        ntdll = ctypes.WinDLL('ntdll', use_last_error=True)
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = wintypes.LONG
        status = ntdll.NtResumeProcess(wintypes.HANDLE(int(process._handle)))
        if status != 0:
            unsigned_status = ctypes.c_ulong(status).value
            return False, f'NtResumeProcess failed with NTSTATUS 0x{unsigned_status:08x}'
        return True, ''
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        return False, str(exc)


def _close_process_handle(process) -> None:
    """Close the Popen process handle after a failed isolated launch."""

    handle = getattr(process, '_handle', None)
    close = getattr(handle, 'Close', None)
    if close is None:
        return
    try:
        close()
    except (OSError, TypeError, ValueError):
        pass


def _terminate_process_group(process_group_id) -> None:
    if os.name != 'nt' and process_group_id is not None:
        try:
            os.killpg(process_group_id, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass


def _terminate_process(process) -> None:
    """Terminate a sandbox process and any descendants, then wait briefly."""

    try:
        if process.poll() is None:
            if os.name == 'nt':
                subprocess.run(
                    ['taskkill', '/PID', str(process.pid), '/T', '/F'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=2,
                )
            else:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    # Keep the previous direct-child fallback for launch/session edge cases.
    try:
        if process.poll() is None:
            process.kill()
    except (OSError, ProcessLookupError):
        pass

    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except (OSError, ProcessLookupError):
            pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass


def _decode_output(data: bytearray) -> str:
    return bytes(data).decode('utf-8', errors='replace')


def _run_bounded_process(
    command: List[str],
    input_data: str,
    work_dir: str,
    env: Dict[str, str],
    timeout: float,
) -> Dict[str, Any]:
    """Run a child process with bounded stdout/stderr readers.

    The returned ``reason`` is one of ``stdout_limit``, ``stderr_limit``,
    ``timeout``, ``launch_error``, ``read_error`` or ``None``. A limit breach
    is detected while the child is running and is never treated as a normal
    process completion.
    """

    started_at = time.monotonic()
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=work_dir,
            env=env,
            **_process_creation_kwargs(),
        )
    except Exception as exc:
        return {
            'returncode': None,
            'stdout': '',
            'stderr': '',
            'reason': 'launch_error',
            'error': str(exc),
            'time_ms': int((time.monotonic() - started_at) * 1000),
        }

    process_job = None
    if os.name == 'nt':
        process_job = _create_process_job(process)
        if process_job is None:
            _terminate_process(process)
            _close_pipe(process.stdin)
            _close_pipe(process.stdout)
            _close_pipe(process.stderr)
            _close_process_handle(process)
            return {
                'returncode': process.returncode,
                'stdout': '',
                'stderr': '',
                'reason': 'launch_error',
                'error': '无法建立 Windows 沙箱进程隔离（Job Object 创建或分配失败）',
                'time_ms': int((time.monotonic() - started_at) * 1000),
            }

        resumed, resume_error = _resume_process(process)
        if not resumed:
            _terminate_process(process)
            _close_process_job(process_job)
            _close_pipe(process.stdin)
            _close_pipe(process.stdout)
            _close_pipe(process.stderr)
            _close_process_handle(process)
            return {
                'returncode': process.returncode,
                'stdout': '',
                'stderr': '',
                'reason': 'launch_error',
                'error': f'无法恢复已隔离的 Windows 沙箱进程：{resume_error}',
                'time_ms': int((time.monotonic() - started_at) * 1000),
            }

    process_group_id = process.pid if os.name != 'nt' else None
    stdout_reader = _BoundedPipeReader(
        process.stdout, MAX_OUTPUT_LEN, 'sandbox-stdout-reader'
    )
    stderr_reader = _BoundedPipeReader(
        process.stderr, MAX_OUTPUT_LEN, 'sandbox-stderr-reader'
    )

    def write_input():
        try:
            if process.stdin is not None:
                encoded_input = (input_data or '').encode('utf-8')
                if encoded_input:
                    process.stdin.write(encoded_input)
                    process.stdin.flush()
        except (BrokenPipeError, OSError):
            # The child may exit before consuming all input. Its exit status
            # is handled by the main process path below.
            pass
        finally:
            _close_pipe(process.stdin)

    input_writer = threading.Thread(
        target=write_input,
        name='sandbox-stdin-writer',
        daemon=True,
    )
    stdout_reader.start()
    stderr_reader.start()
    input_writer.start()

    timed_out = False
    try:
        while process.poll() is None:
            if stdout_reader.exceeded or stderr_reader.exceeded:
                break
            if time.monotonic() - started_at >= timeout:
                timed_out = True
                break
            time.sleep(0.005)
    finally:
        if timed_out or stdout_reader.exceeded or stderr_reader.exceeded:
            _terminate_process(process)
        else:
            _terminate_process_group(process_group_id)
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process(process)

        # Closing a kill-on-close job also handles descendants after the
        # direct child has already exited normally.
        _close_process_job(process_job)
        _close_pipe(process.stdin)
        input_writer.join(timeout=1)

        for reader in (stdout_reader, stderr_reader):
            reader.join(timeout=1)
            if not reader.finished.is_set():
                _close_pipe(reader.stream)
                reader.join(timeout=0.2)

        _close_pipe(process.stdout)
        _close_pipe(process.stderr)

    reason = None
    if stdout_reader.exceeded:
        reason = 'stdout_limit'
    elif stderr_reader.exceeded:
        reason = 'stderr_limit'
    elif timed_out:
        reason = 'timeout'
    elif stdout_reader.error or stderr_reader.error:
        reason = 'read_error'

    return {
        'returncode': process.returncode,
        'stdout': _decode_output(stdout_reader.data),
        'stderr': _decode_output(stderr_reader.data),
        'reason': reason,
        'error': stdout_reader.error or stderr_reader.error,
        'time_ms': int((time.monotonic() - started_at) * 1000),
    }


def check_cpp_syntax(source_code: str) -> bool | None:
    """Use the bounded compiler runner without linking or running student code.

    Return None for unavailable infrastructure, False for C++ diagnostics.
    """
    if not _local_execution_enabled():
        return None
    compiler = _find_compiler()
    if not compiler:
        return None
    try:
        with tempfile.TemporaryDirectory() as work_dir:
            env = _sandbox_environment(work_dir, compiler)
            result = _run_bounded_process(
                [compiler, "-std=c++17", "-fsyntax-only", "-fmax-errors=1", "-x", "c++", "-"],
                input_data=source_code, work_dir=work_dir, env=env, timeout=COMPILE_TIMEOUT,
            )
    except OSError:
        return None
    if result["reason"] or result["returncode"] not in (0, 1):
        return None
    if result["returncode"] == 0:
        return True
    if "fatal error:" in result["stderr"] or "error:" not in result["stderr"]:
        return None
    return False


def compile_cpp(source_code: str, work_dir: str) -> Tuple[bool, str, str]:
    """
    编译 C++ 源码。
    返回 (success, exe_path, error_message)
    """
    compiler = _find_compiler()
    if not compiler:
        return False, '', '系统未安装 C++ 编译器（g++），无法运行测试用例。请联系管理员安装 MinGW/g++。'

    src_path = os.path.join(work_dir, 'solution.cpp')
    exe_path = os.path.join(work_dir, 'solution.exe' if platform.system() == 'Windows' else 'solution')

    with open(src_path, 'w', encoding='utf-8') as f:
        f.write(source_code)

    try:
        # Only PATH and OS bootstrap variables are inherited. Application
        # credentials (database, AI, SMTP, session secrets) never reach g++.
        env = _sandbox_environment(work_dir, compiler)

        completed = _run_bounded_process(
            [compiler, src_path, '-o', exe_path, '-std=c++17', '-O2', '-Wall'],
            input_data='',
            work_dir=work_dir,
            env=env,
            timeout=COMPILE_TIMEOUT,
        )

        if completed['reason'] == 'timeout':
            return False, '', f'编译超时（超过 {COMPILE_TIMEOUT} 秒）'
        if completed['reason'] in ('stdout_limit', 'stderr_limit'):
            stream_name = 'stdout' if completed['reason'] == 'stdout_limit' else 'stderr'
            return False, '', f'编译器 {stream_name} 输出超过限制（{MAX_OUTPUT_LEN} 字节），已终止编译进程'
        if completed['reason']:
            return False, '', f'编译过程出错：{completed["error"] or completed["reason"]}'
        if completed['returncode'] != 0:
            err = completed['stderr'][:2000] if completed['stderr'] else '编译失败（无错误信息）'
            return False, '', err
        return True, exe_path, ''
    except Exception as e:
        return False, '', f'编译过程出错：{str(e)}'


def _run_single_test_command(
    command: List[str],
    input_data: str,
    expected_output: str,
    work_dir: str,
) -> Dict:
    try:
        compiler = _find_compiler()
        completed = _run_bounded_process(
            command, input_data=input_data, work_dir=work_dir,
            env=_sandbox_environment(work_dir, compiler or ''), timeout=RUN_TIMEOUT,
        )
    except OSError:
        completed = dict(reason='launch_error', error='无法启动评测进程', stdout='', time_ms=0)
    return _case_result(completed, expected_output)


def _case_result(completed, expected_output):
    result = {
        'passed': False,
        'actual_output': completed['stdout'],
        'expected_output': expected_output,
        'error': None,
        'time_ms': completed['time_ms'],
        'termination_reason': None,
    }
    if completed['reason'] == 'stdout_limit':
        result['termination_reason'] = 'stdout_limit'
        result['error'] = f'标准输出超过限制（{MAX_OUTPUT_LEN} 字节），已终止运行进程'
        return result
    if completed['reason'] == 'stderr_limit':
        result['termination_reason'] = 'stderr_limit'
        result['error'] = f'标准错误输出超过限制（{MAX_OUTPUT_LEN} 字节），已终止运行进程'
        return result
    if completed['reason'] == 'timeout':
        result['termination_reason'] = 'timeout'
        result['error'] = f'运行超时（超过 {RUN_TIMEOUT} 秒）'
        return result
    if completed['reason']:
        result['termination_reason'] = completed['reason']
        result['error'] = f'运行出错：{completed["error"] or completed["reason"]}'
        return result

    if completed['returncode'] != 0:
        result['termination_reason'] = 'runtime_error'
        stderr = completed['stderr'][:_MAX_ERROR_DETAIL_LEN] if completed['stderr'] else ''
        result['error'] = f'程序运行时错误（退出码 {completed["returncode"]}）' + (f'：{stderr}' if stderr else '')
        return result

    # 比较输出（标准化后）
    if _normalize_output(completed['stdout']) == _normalize_output(expected_output):
        result['passed'] = True
    return result


def run_single_test(exe_path: str, input_data: str, expected_output: str, work_dir: str) -> Dict:
    """
    运行单个测试用例。
    返回结果字典：{passed, actual_output, expected_output, error, time_ms}
    """
    return _run_single_test_command(
        [exe_path],
        input_data=input_data,
        expected_output=expected_output,
        work_dir=work_dir,
    )


def _container_process(image, binary, input_data, *, compiling):
    """One rootless container per compilation or case. Only the executable crosses the boundary."""
    if platform.system() != 'Linux' or os.geteuid() == 0:
        raise OSError('Rootless Linux Podman required')
    if not re.fullmatch(r'(?:sha256:)?[0-9a-f]{64}', image):
        raise OSError('Expected a local judge image ID')
    timeout = COMPILE_TIMEOUT if compiling else RUN_TIMEOUT
    name = 'codesense-' + uuid4().hex
    mode = 'rw' if compiling else 'ro'
    command = [
        '/usr/bin/podman', 'run', '--rm', '--interactive', '--pull=never',
        '--name', name, '--network=none', '--http-proxy=false', '--cap-drop=all',
        '--security-opt=no-new-privileges', '--userns=keep-id', '--read-only',
        '--read-only-tmpfs=false', '--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777',
        '--pids-limit=64', '--memory=512m', '--cpus=1', '--ulimit=fsize=16777216:16777216',
        '--log-driver=none', '--stop-timeout=0', f'--timeout={timeout + 2}',
        '--volume', f'{binary}:/solution:{mode},Z',
        '--entrypoint', '/bin/sh', image.removeprefix('sha256:'),
    ]
    if compiling:
        # The compiler and Podman can both exit 1. Reserve 20 for a source
        # rejection so a pre-compiler infrastructure failure cannot earn a grade.
        command.extend(['-c', 'g++ -x c++ -std=c++17 -O2 -Wall -o /tmp/program - || '
                              '{ test "$?" -eq 1 && exit 20; exit 125; }; '
                              'cat /tmp/program > /solution || exit 125'])
    else:
        # Keep Podman startup errors distinct from a student's exit(125..127).
        command.extend(['-c', 'test -x /solution || exit 126; /solution; rc=$?; '
                              'case "$rc" in 125|126|127) exit 1;; *) exit "$rc";; esac'])
    env = {key: os.environ[key] for key in ('HOME', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS')
           if key in os.environ}
    env['PATH'] = '/usr/local/bin:/usr/bin:/bin'
    result = _run_bounded_process(
        command, input_data=input_data, work_dir=os.path.dirname(binary), env=env, timeout=timeout,
    )
    if result['reason']:
        # Terminating the CLI alone may leave its container running. Podman's
        # own timeout remains active even if the whole worker is interrupted.
        subprocess.run(
            ['/usr/bin/podman', 'rm', '--force', '--ignore', name], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True,
        )
    elif (compiling and result['returncode'] not in {0, 20}) or result['returncode'] in {125, 126, 127}:
        raise OSError('Isolated judge could not start')
    return result


def _isolated_tests(source, cases, image):
    with tempfile.TemporaryDirectory() as work_dir:
        binary = os.path.join(work_dir, 'solution')
        with open(binary, 'xb'):
            pass
        os.chmod(binary, 0o700)
        completed = _container_process(image, binary, source, compiling=True)
        if completed['reason'] in {'launch_error', 'read_error'}:
            raise OSError('Isolated compiler unavailable')
        if completed['reason'] or completed['returncode']:
            return {
                'compiler_available': True, 'compile_success': False, 'status': 'compile_error',
                'compile_error': completed['stderr'][:2000] or '编译超时或编译输出超限',
                'passed': 0, 'total': len(cases), 'details': [],
            }

        def run_case(case):
            result = _container_process(image, binary, case.get('input_data', ''), compiling=False)
            return _case_result(result, case.get('expected_output', ''))

        return _collect_cases(cases, run_case)


def _collect_cases(test_cases, run_case):
    details = []
    passed = 0
    for idx, tc in enumerate(test_cases):
        res = run_case(tc)
        res['case_id'] = tc.get('id', idx + 1)
        res['is_public'] = tc.get('is_public', False)
        res['order_index'] = idx + 1
        if res['passed']:
            passed += 1
        details.append(res)

    total = len(test_cases)
    if passed == total:
        status = 'passed'
    elif passed == 0:
        status = 'failed'
    else:
        status = 'partial'

    return {
        'compiler_available': True,
        'compile_success': True,
        'compile_error': '',
        'passed': passed,
        'total': total,
        'status': status,
        'details': details,
    }


def run_test_cases(
    source_code: str,
    test_cases: List[Dict],
    *,
    local_execution_enabled=None,
) -> Dict:
    """
    主入口：编译并对所有测试用例运行代码。

    参数：
        source_code: C++ 源代码字符串
        test_cases: list of {'input_data': str, 'expected_output': str, 'id': int, 'is_public': bool}

    返回：
        {
            'compiler_available': bool,
            'compile_success': bool,
            'compile_error': str,
            'passed': int,
            'total': int,
            'status': 'passed'|'partial'|'failed'|'compile_error'|'no_cases'|'unavailable',
            'details': [per-case result dicts],
        }
    """
    if not test_cases:
        return {
            'compiler_available': True,
            'compile_success': False,
            'compile_error': '',
            'passed': 0,
            'total': 0,
            'status': 'no_cases',
            'details': [],
        }

    from flask import current_app, has_app_context

    image = current_app.config.get('SUBMISSION_JUDGE_IMAGE') if has_app_context() else None
    if image:
        return _isolated_tests(source_code, test_cases, image)

    if not _local_execution_enabled(local_execution_enabled):
        return {
            'compiler_available': False,
            'compile_success': False,
            'compile_error': (
                '生产环境已禁止在应用主机直接运行学生代码。'
                '请由管理员接入独立容器或虚拟机评测服务。'
            ),
            'passed': 0,
            'total': len(test_cases),
            'status': 'unavailable',
            'details': [],
        }

    with tempfile.TemporaryDirectory() as work_dir:
        # 编译
        ok, exe_path, compile_err = compile_cpp(source_code, work_dir)

        if '系统未安装' in compile_err or not _find_compiler():
            return {
                'compiler_available': False,
                'compile_success': False,
                'compile_error': compile_err,
                'passed': 0,
                'total': len(test_cases),
                'status': 'unavailable',
                'details': [],
            }

        if not ok:
            return {
                'compiler_available': True,
                'compile_success': False,
                'compile_error': compile_err,
                'passed': 0,
                'total': len(test_cases),
                'status': 'compile_error',
                'details': [],
            }

        def run_case(case):
            return run_single_test(
                exe_path, case.get('input_data', ''), case.get('expected_output', ''), work_dir
            )

        return _collect_cases(test_cases, run_case)
