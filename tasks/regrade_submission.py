"""Run one failed, ungraded submission through the normal evaluation pipeline."""

import argparse
import os


def main():
    parser = argparse.ArgumentParser(description="重评指定的未出分失败提交")
    parser.add_argument("submission_id", type=int)
    args = parser.parse_args()
    os.environ["ASYNC_TASKS_ENABLED"] = "0"
    os.environ["PRESET_SCAN_ENABLED"] = "0"
    os.environ["FLASK_CONFIG"] = os.environ.get("CODESENSE_CONFIG", "production")

    from app import app
    from tasks.submission_tasks import evaluate_submission_async

    with app.app_context():
        result = evaluate_submission_async(
            app, args.submission_id, None, run_inline=True, retry_failed=True,
        )
        print(f"submission_id={args.submission_id} regrade={result}")
        return 0 if result == "evaluated" else 1


if __name__ == "__main__":
    raise SystemExit(main())
