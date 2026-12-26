"""Completion rules for the learner-proposed direct-code route."""

from datetime import datetime
import json

from models import TestCase, ThinkingSession, ThinkingStageLog, db


DIRECT_CODE_LEARNING_PATH = "custom_32"
DIRECT_CODE_PASS_SCORE = 60.0


def complete_direct_code_session_for_submission(submission) -> bool:
    """Complete the latest direct-code session after a qualifying submission.

    The caller owns the surrounding transaction.  A score below the platform's
    passing threshold leaves the learning session active so the student can
    revise and submit again.
    """

    if submission is None or getattr(submission, "status", None) != "evaluated":
        return False
    sessions = ThinkingSession.query.filter_by(
        student_id=submission.student_id,
        assignment_id=submission.assignment_id,
        learning_path=DIRECT_CODE_LEARNING_PATH,
        status="in_progress",
    )
    if submission.attempt_id is not None:
        sessions = sessions.filter_by(attempt_id=submission.attempt_id)
    elif submission.submitted_at:
        sessions = sessions.filter(ThinkingSession.started_at <= submission.submitted_at)
    learning_session = sessions.order_by(
        ThinkingSession.started_at.desc(), ThinkingSession.id.desc()
    ).with_for_update().first()
    if learning_session is None:
        return False

    test_case_count = TestCase.query.filter_by(
        assignment_id=submission.assignment_id,
    ).count()
    if test_case_count > 0:
        try:
            sandbox_total = max(0, int(getattr(submission, "sandbox_total", 0) or 0))
            sandbox_passed = max(0, int(getattr(submission, "sandbox_passed", 0) or 0))
        except (TypeError, ValueError, OverflowError):
            return False
        # A configured executable test suite is authoritative for this route.
        # Missing/unavailable sandbox evidence must never fall back to an AI
        # style score, and any implementation is accepted when its outputs pass.
        if sandbox_total <= 0 or sandbox_total != test_case_count:
            return False
        sandbox_passed = min(sandbox_passed, sandbox_total)
        score = sandbox_passed / sandbox_total * 100
        if str(getattr(submission, "sandbox_status", "") or "") in {
            "compile_error",
            "error",
            "unavailable",
        }:
            score = min(score, 20.0)
        submission.score = round(score)
    else:
        try:
            score = float(getattr(submission, "score", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            return False
    if score < DIRECT_CODE_PASS_SCORE:
        return False

    completed_at = datetime.utcnow()
    learning_session.current_stage = 2
    learning_session.stage2_completed = True
    learning_session.status = "completed"
    learning_session.completed_at = learning_session.completed_at or completed_at
    if learning_session.started_at:
        elapsed = max(0, int((completed_at - learning_session.started_at).total_seconds()))
        learning_session.total_time_seconds = max(
            int(learning_session.total_time_seconds or 0),
            elapsed,
        )

    common_metadata = {
        "learning_path": DIRECT_CODE_LEARNING_PATH,
        "submission_id": submission.id,
        "score": score,
        "pass_score": DIRECT_CODE_PASS_SCORE,
    }
    db.session.add(ThinkingStageLog(
        session_id=learning_session.id,
        stage=2,
        event_type="stage_pass",
        role="system",
        content="代码提交评分合格",
        metadata_json=json.dumps(common_metadata, ensure_ascii=False),
    ))
    db.session.add(ThinkingStageLog(
        session_id=learning_session.id,
        stage=2,
        event_type="session_complete",
        role="system",
        content="自定义思路路线已通过代码提交完成",
        metadata_json=json.dumps(common_metadata, ensure_ascii=False),
    ))
    return True
