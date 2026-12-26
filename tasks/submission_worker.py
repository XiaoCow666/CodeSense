"""Standalone RQ worker for formal-account submission evaluations."""

from __future__ import annotations

import argparse
import os

from tasks.submission_queue import get_submission_queue


def build_worker(app):
    from rq import Worker
    from rq.serializers import JSONSerializer

    queue = get_submission_queue(app)
    return Worker(
        [queue],
        connection=queue.connection,
        serializer=JSONSerializer,
        log_job_description=False,
    )


def check_judge(app) -> bool:
    """Compile and run a fixed program using the formal submission judge."""
    from utils.sandbox_runner import run_test_cases

    if not app.config.get("SUBMISSION_JUDGE_IMAGE"):
        app.logger.error("Submission judge smoke failed: SUBMISSION_JUDGE_IMAGE is missing")
        return False

    with app.app_context():
        try:
            result = run_test_cases(
                '#include <iostream>\nint main() { int n; if (!(std::cin >> n)) return 1; '
                'std::cout << n + 1 << "\\n"; }',
                [{"input_data": "41\n", "expected_output": "42\n"}],
            )
        except (OSError, TimeoutError) as error:
            app.logger.error("Submission judge smoke failed: %s", type(error).__name__)
            return False

    if result["status"] != "passed" or result["passed"] != 1:
        app.logger.error("Submission judge smoke failed: %s", result["status"])
        return False
    app.logger.info("Submission judge smoke passed: C++17 compiled and ran one test case")
    return True


def main(*, check_only: bool = False) -> int:
    # This process owns only the durable submission worker.  Do not also start
    # the legacy in-process task threads or preset scanner while building app.
    config_name = os.environ.get("CODESENSE_CONFIG", "production")
    os.environ["FLASK_CONFIG"] = config_name
    os.environ["ASYNC_TASKS_ENABLED"] = "0"
    os.environ["PRESET_SCAN_ENABLED"] = "0"
    os.environ["ACCESS_LOG_ENABLED"] = "0"

    # app.py owns a module-level app instance; reuse it so DB/session setup is
    # not duplicated in the worker process.
    from app import app

    if check_only:
        return 0 if check_judge(app) else 1

    if app.config.get("SUBMISSION_EVALUATION_QUEUE_BACKEND") != "rq":
        app.logger.error(
            "submission worker requires SUBMISSION_EVALUATION_QUEUE_BACKEND=rq"
        )
        return 2

    worker = build_worker(app)
    if config_name == "production":
        check_judge(app)
    with app.app_context():
        worker.work(with_scheduler=False)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-judge", action="store_true", help="run the judge smoke test and exit")
    raise SystemExit(main(check_only=parser.parse_args().check_judge))
