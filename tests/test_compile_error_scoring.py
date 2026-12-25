"""编译失败评分回归测试。

验证 submission_tasks.py 中 compile_error 状态的百分制分数限制逻辑：
- 编译错误时最终分数不超过 20
- 正常通过/部分通过时分数不受此限制
"""

import sys
import os
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app import create_app
from config import TestingConfig
from models import Assignment, Submission, SubmissionEvent, TestCase, User, db
import tasks.submission_tasks as worker_tasks


@pytest.fixture
def app_with_submission(tmp_path, monkeypatch):
    """创建带测试用例和提交记录的测试应用。"""
    database_path = tmp_path / "compile_error_scoring.db"
    monkeypatch.setattr(
        TestingConfig,
        "SQLALCHEMY_DATABASE_URI",
        f"sqlite:///{database_path}",
    )
    monkeypatch.setattr(TestingConfig, "ASYNC_TASKS_ENABLED", False)
    monkeypatch.setattr(TestingConfig, "PRESET_SCAN_ENABLED", False)

    app = create_app("testing")
    app.config["SUBMISSION_EVALUATION_QUEUE_BACKEND"] = "thread"

    with app.app_context():
        db.create_all()
        student = User(
            student_id="test-student",
            username="test-student",
            usertype="学生",
        )
        student.password = "password"
        assignment = Assignment(
            title="compile error test",
            description="test compile error scoring",
            creator_id="test-student",
        )
        db.session.add_all([student, assignment])
        db.session.flush()

        # 创建两个测试用例
        tc1 = TestCase(
            assignment_id=assignment.id,
            input_data="1",
            expected_output="1",
            order_index=0,
        )
        tc2 = TestCase(
            assignment_id=assignment.id,
            input_data="2",
            expected_output="2",
            order_index=1,
        )
        db.session.add_all([tc1, tc2])

        submission = Submission(
            student_id="test-student",
            assignment=assignment,
            code="int main() { return 0; }",
            status="pending",
        )
        db.session.add(submission)
        db.session.commit()
        submission_id = submission.id
        assignment_title = assignment.title

    yield app, submission_id, assignment_title

    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_compile_error_caps_score_at_1(app_with_submission):
    """编译错误时，即使沙箱计算分数大于 1，最终分数也不超过 1。"""
    app, submission_id, assignment_title = app_with_submission

    # AI 评估返回 80 分，沙箱分数使用百分制。
    with patch.object(
        worker_tasks,
        "evaluate_cpp_code",
        return_value=(80, "AI feedback"),
    ), patch.object(
        worker_tasks,
        "run_test_cases",
        return_value={
            "status": "compile_error",
            "passed": 1,  # 模拟异常情况：编译错误但有通过用例
            "total": 2,   # sandbox_score = 1/2*100 = 50
            "details": [],
        },
    ):
        with app.app_context():
            worker_tasks.run_submission_evaluation(
                app, submission_id, assignment_title
            )
            updated = db.session.get(Submission, submission_id)
            assert updated.status == "evaluated"
            assert updated.sandbox_status == "compile_error"
            # compile_error 时 final_score = min(50, 20) = 20
            assert updated.score == 20


def test_normal_passing_score_not_capped(app_with_submission):
    """正常通过时，分数不受 compile_error 限制影响。"""
    app, submission_id, assignment_title = app_with_submission

    with patch.object(
        worker_tasks,
        "evaluate_cpp_code",
        return_value=(80, "AI feedback"),
    ), patch.object(
        worker_tasks,
        "run_test_cases",
        return_value={
            "status": "passed",
            "passed": 2,
            "total": 2,  # sandbox_score = 2/2*100 = 100
            "details": [],
        },
    ):
        with app.app_context():
            worker_tasks.run_submission_evaluation(
                app, submission_id, assignment_title
            )
            updated = db.session.get(Submission, submission_id)
            assert updated.status == "evaluated"
            assert updated.sandbox_status == "passed"
            # 正常通过时 final_score = 100，不受限
            assert updated.score == 100


def test_partial_passing_score_not_capped(app_with_submission):
    """部分通过时，分数不受 compile_error 限制影响。"""
    app, submission_id, assignment_title = app_with_submission

    with patch.object(
        worker_tasks,
        "evaluate_cpp_code",
        return_value=(80, "AI feedback"),
    ), patch.object(
        worker_tasks,
        "run_test_cases",
        return_value={
            "status": "partial",
            "passed": 2,
            "total": 3,  # sandbox_score = 2/3*100 ≈ 66.667，归一化后为 67
            "details": [],
        },
    ):
        with app.app_context():
            worker_tasks.run_submission_evaluation(
                app, submission_id, assignment_title
            )
            updated = db.session.get(Submission, submission_id)
            assert updated.status == "evaluated"
            assert updated.sandbox_status == "partial"
            # 部分通过时 final_score ≈ 66.667，归一化后为 67，不受限制
            assert updated.score == 67
            assert updated.score > 1


def test_compile_error_with_zero_passed_scores_zero(app_with_submission):
    """真实编译失败场景（passed=0）：最终分数应为 0，上限不会被误改为固定 1。"""
    app, submission_id, assignment_title = app_with_submission

    with patch.object(
        worker_tasks,
        "evaluate_cpp_code",
        return_value=(80, "AI feedback"),
    ), patch.object(
        worker_tasks,
        "run_test_cases",
        return_value={
            "status": "compile_error",
            "passed": 0,  # 真实编译失败：没有通过的用例
            "total": 2,   # sandbox_score = 0/2*100 = 0
            "details": [],
        },
    ):
        with app.app_context():
            worker_tasks.run_submission_evaluation(
                app, submission_id, assignment_title
            )
            updated = db.session.get(Submission, submission_id)
            assert updated.status == "evaluated"
            assert updated.sandbox_status == "compile_error"
            # compile_error 且 passed=0 时 final_score = min(0, 20) = 0
            # 验证上限是 min() 而非固定赋值 1
            assert updated.score == 0
            assert updated.score <= 1


def test_ai_outage_and_session_failure_cannot_revoke_grade(app_with_submission, monkeypatch):
    app, sid, _ = app_with_submission
    monkeypatch.setattr("tasks.ability_analysis.trigger_analysis_if_needed", lambda *a, **kw: True)
    sandbox = {"status": "partial", "passed": 1, "total": 2, "details": []}
    seen = []

    def unavailable(code, **kwargs):
        # The grade must already be visible outside the worker transaction.
        with app.app_context():
            seen.append(db.session.get(Submission, sid).score)
        raise RuntimeError("offline")

    with app.app_context(), patch.object(worker_tasks, "run_test_cases", return_value=sandbox), \
            patch.object(worker_tasks, "evaluate_cpp_code", unavailable), \
            patch.object(worker_tasks, "complete_direct_code_session_for_submission", side_effect=RuntimeError):
        assert worker_tasks.run_formal_submission_evaluation(sid) == "evaluated"
        row = db.session.get(Submission, sid)
        assert seen == [50]
        assert (row.status, row.score, row.sandbox_passed) == ("evaluated", 50, 1)
        assert row.assignment.count == row.user.submit_count == 1
        events = SubmissionEvent.query.filter_by(submission_id=sid, status="failed").all()
        assert {e.error_code for e in events} == {"learning_update_failed", "ai_evaluation_failed"}


@pytest.mark.parametrize("reason", ["unavailable", "launch_error", "read_error"])
def test_platform_outage_retries_and_regrades_same_record_once(app_with_submission, monkeypatch, reason):
    app, sid, title = app_with_submission
    monkeypatch.setattr("tasks.ability_analysis.trigger_analysis_if_needed", lambda *a, **kw: True)
    outage = {
        "status": "unavailable" if reason == "unavailable" else "failed",
        "passed": 0, "total": 2, "details": [{"termination_reason": reason}],
    }
    passed = {"status": "passed", "passed": 2, "total": 2, "details": []}
    with app.app_context(), patch.object(worker_tasks, "run_test_cases", side_effect=[outage, outage, passed]) as run, \
            patch.object(worker_tasks, "evaluate_cpp_code", return_value=(90, "feedback")):
        original = db.session.get(Submission, sid)
        submitted_at = original.submitted_at
        with pytest.raises(RuntimeError, match="submission evaluation failed"):
            worker_tasks.run_formal_submission_evaluation(sid)
        assert (original.status, original.score, original.sandbox_status) == ("failed", None, "unavailable")
        assert original.assignment.count == 0
        assert original.ai_feedback == "feedback"
        for expected in ("evaluated", "skipped"):
            assert worker_tasks.evaluate_submission_async(
                app, sid, title, run_inline=True, retry_failed=True,
            ) == expected
        assert run.call_count == 3
        assert Submission.query.one().submitted_at == submitted_at
        assert (original.score, original.sandbox_status) == (100, "passed")
        assert original.assignment.count == original.user.submit_count == 1
        assert SubmissionEvent.query.filter_by(submission_id=sid, event_type="evaluation_finished").count() == 2


def test_inline_uses_test_results_on_ai_failure(app_with_submission, monkeypatch):
    app, _, _ = app_with_submission
    client = app.test_client()
    client.post("/login", data={"username": "test-student", "password": "password"})
    monkeypatch.setattr("tasks.ability_analysis.trigger_analysis_if_needed", lambda *a, **kw: True)
    with app.app_context():
        aid = Assignment.query.one().id
    sandbox = {"status": "failed", "passed": 0, "total": 2, "details": [{"termination_reason": "timeout"}]}
    with patch.object(worker_tasks, "run_test_cases", return_value=sandbox), \
            patch("routes.api.evaluate_cpp_code", side_effect=RuntimeError("outage")):
        response = client.post("/api/submit", json={"assignment_id": aid, "code": "int main(){return 0;}"})
    assert response.status_code == 200
    data = response.json["data"]
    assert data["score"] == 0 and data["status"] == "evaluated"
    page = client.get(f"/view_submission/{data['submission_id']}").get_data(as_text=True)
    assert "测试成绩已保存" in page
    assert "尚未被评分" not in page


def test_compile_diagnostic_is_visible_and_escaped(app_with_submission, monkeypatch):
    app, sid, _ = app_with_submission
    monkeypatch.setattr("tasks.ability_analysis.trigger_analysis_if_needed", lambda *a, **kw: True)
    sandbox = {"status": "compile_error", "passed": 0, "total": 2, "details": [],
               "compile_error": "missing token <script>unsafe</script>"}
    with app.app_context(), patch.object(worker_tasks, "run_test_cases", return_value=sandbox), \
            patch.object(worker_tasks, "evaluate_cpp_code", side_effect=RuntimeError):
        assert worker_tasks.run_formal_submission_evaluation(sid) == "evaluated"
    client = app.test_client()
    client.post("/login", data={"username": "test-student", "password": "password"})
    page = client.get(f"/view_submission/{sid}").get_data(as_text=True)
    assert "missing token &lt;script&gt;" in page
    assert "<script>unsafe" not in page
