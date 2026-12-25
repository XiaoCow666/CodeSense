"""Exercise the production preset producer instead of assuming a pre-seeded demo."""
import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from models import AIChatTurn, Assignment, AssignmentThinkingPreset, ThinkingSession, User, db
from services.thinking_preset import apply_generated_preset, student_status
from services.llm_client import SharedLLMClient
from tests.demo_test_utils import create_test_app, destroy_test_app
from utils.thinking_ai import generate_preset

STEP = dict(step_id=1, type="fill_blank", question="循环的上界条件", correct_answer="i<=3")
LOGIN = {"username": "guided-student", "password": "test-password"}
REFERENCE = "int main() { int sum=0; for(int i=1; i<=3; ++i) sum+=i; return 0; }"


@pytest.fixture
def guided(monkeypatch):
    monkeypatch.setenv("STAGE3_AGENT_FRAMEWORK", "native")
    monkeypatch.setattr(SharedLLMClient, "is_available", lambda self: False)
    app = create_test_app()
    with app.app_context():
        student = User(student_id=LOGIN["username"], username=LOGIN["username"], usertype="学生")
        student.password = LOGIN["password"]
        assignment = Assignment(title="循环求和", description="计算 1 到 3 的和", creator_id=student.student_id)
        preset = AssignmentThinkingPreset(assignment=assignment)
        apply_generated_preset(preset, dict(reference_code=REFERENCE, key_steps=["循环边界"],
            difficulty_config={"guided_questions": ["循环什么时候停止？"]},
            quiz_steps=[dict(STEP, context_before="for(int i=1;", context_after=";++i) sum+=i;")]))
        db.session.add_all([student, assignment, preset])
        db.session.commit()
        aid = assignment.id
    try:
        yield app, aid
    finally:
        destroy_test_app(app)


def start_guided(client, aid):
    start = client.post("/thinking/api/start_session", json={"assignment_id": aid}).json
    assert client.post("/thinking/api/learning-path", json={
        "session_id": start["session_id"], "learning_path": "guided_123"
    }).status_code == 200
    return start


def through_review(app, aid):
    client = app.test_client()
    client.post("/login", data=LOGIN)
    sid = start_guided(client, aid)["session_id"]

    def post(path, **data):
        return client.post("/thinking/api/" + path, json={"session_id": sid, **data})

    assert post("stage1/submit", description="【回答】：循环边界为3，累加时需要包含最后一个数。").json["passed"]
    assert post("stage2/verify", quiz_answers={"1": "i<=3"}).json["passed"]
    post("stage3/forum/message", target_role="student_agent", message="请小明先问我。")
    result = post("stage3/forum/message", target_role="student_agent",
                  message="因为循环边界是3，所以i从1循环到3，包含最后一项才能得到正确的和。").json
    assert result["primary"]["buggy_code"] != REFERENCE
    return post, sid


def generated():
    replies = [REFERENCE, json.dumps({"key_steps": ["循环边界"], "guided_questions": ["循环何时结束？"]}),
               json.dumps([STEP])]
    with patch.object(SharedLLMClient, "is_available", return_value=True), patch.object(
        SharedLLMClient, "chat", side_effect=replies,
    ) as chat:
        result = generate_preset("求和", "从1到3")
        prompt = chat.call_args_list[-1].args[0][1]["content"]
        assert json.loads(prompt.split("期望输出：")[1].split("## 题目信息")[0])[0]["step_id"] == 1
        return result


@pytest.mark.parametrize("steps", [
    [], None, [STEP, STEP], [dict(STEP, type="unknown")], [dict(STEP, step_id="x")],
    [dict(STEP, correct_answer="")], [dict(STEP, type="choice", options=["a", "b"])],
])
def test_incomplete_sets_cannot_replace_valid_preset(steps):
    p = AssignmentThinkingPreset()
    result = generated()
    apply_generated_preset(p, result)
    with pytest.raises(ValueError):
        apply_generated_preset(p, dict(result, quiz_steps=steps, reference_code="changed"))
    assert p.reference_code == REFERENCE and student_status(p) == "ready"


def test_generated_preset_survives_invalid_refresh(guided):
    app, aid = guided
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        apply_generated_preset(preset, generated())
        with pytest.raises(ValueError):
            apply_generated_preset(preset, dict(generated(), key_steps=[]))
        assert preset.status == "ready" and preset.get_quiz_steps() == [STEP]


@pytest.mark.parametrize("quiz", ["[]", '[{"step": "循环边界"}]'])
def test_legacy_missing_targets_and_incomplete_quiz(guided, quiz):
    app, aid = guided
    client = app.test_client()
    client.post("/login", data=LOGIN)
    with app.app_context():
        p = AssignmentThinkingPreset.query.one()
        p.key_steps = "[]"
        assert p.key_steps == "[]" and student_status(p) == "ready"
        p.quiz_steps = quiz
        db.session.commit()
    assert client.get(f"/thinking/api/preset_status/{aid}").json["status"] == "failed"
    response = client.post("/thinking/api/start_session", json={"assignment_id": aid})
    assert response.status_code == 503
    assert "重新生成" in response.json["error"]
    with app.app_context():
        assert not ThinkingSession.query.count()
        assert AssignmentThinkingPreset.query.one().status == "ready"


def test_teacher_retries_invalid_preset_and_protects_valid_data(guided):
    app, aid = guided
    client = app.test_client()
    with app.app_context():
        User.query.filter_by(student_id=LOGIN["username"]).one().usertype = "教师"
        p = AssignmentThinkingPreset.query.one()
        p.quiz_steps = '[{"step": "循环边界"}]'
        db.session.commit()
    client.post("/login", data=LOGIN)
    endpoint = "/thinking/api/generate_preset"
    with patch("routes.thinking.generate_preset", return_value=generated()):
        assert client.post(endpoint, json={"assignment_id": aid}).json["success"]
    with patch("routes.thinking.generate_preset", return_value={}):
        response = client.post(endpoint, json={"assignment_id": aid})
        assert not response.json["success"] and response.json["status"] == "ready"
    with app.app_context():
        assert AssignmentThinkingPreset.query.one().reference_code == REFERENCE


def test_full_preset_queue_keeps_previous_questions(guided):
    app, aid = guided
    with app.app_context():
        User.query.one().usertype = "教师"
        db.session.commit()
    client = app.test_client()
    client.post("/login", data=LOGIN)
    with patch("utils.async_tasks.add_generate_preset_task", return_value=None):
        response = client.post(f"/thinking/api/retry_preset/{aid}")
    assert response.status_code == 503
    with app.app_context():
        assert student_status(AssignmentThinkingPreset.query.one()) == "ready"


def test_background_retry_validates_before_replacing_preset(guided):
    from utils.async_tasks import AsyncTaskManager

    app, aid = guided
    worker = AsyncTaskManager()
    worker.app = app
    task = {"type": "generate_thinking_preset", "data": {"assignment_id": aid}}
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        preset.status = "generating"
        db.session.commit()
    conflict = dict(generated(), quiz_steps=[dict(STEP, correct_answer="i<=4")])
    with patch("utils.thinking_ai.generate_preset", return_value=conflict):
        with pytest.raises(ValueError, match="参考代码"):
            worker._handle_generate_preset(task)
    worker._mark_task_failed(task)
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        assert student_status(preset) == "ready"
        assert preset.get_quiz_steps()[0]["correct_answer"] == "i<=3"
        preset.quiz_steps = '[{"step": "循环边界"}]'
        db.session.commit()
    with patch("utils.thinking_ai.generate_preset", return_value=generated()):
        worker._handle_generate_preset(task)
    client = app.test_client()
    client.post("/login", data=LOGIN)
    assert start_guided(client, aid)["preset"]["quiz_steps"][0]["question"] == STEP["question"]


def test_choice_and_fill_from_generated_preset_hide_solutions(guided):
    app, aid = guided
    result = generated()
    result["quiz_steps"] = [
        dict(STEP, correct_answer="for(int i=1;i<=3;++i)", code_line="for(int i=1;i<=3;++i)",
             context_before="for(int i=1;", context_after=";++i)"),
        dict(step_id=2, type="choice", question="如何累加？", options=["sum+=i;", "sum=i;"],
             correct_answer="sum+=i;"),
    ]
    with app.app_context():
        apply_generated_preset(AssignmentThinkingPreset.query.one(), result)
        db.session.commit()
    client = app.test_client()
    client.post("/login", data=LOGIN)
    start = start_guided(client, aid)
    preset = start["preset"]
    assert not {"blocks", "parts", "reference_code"} & preset.keys()
    assert "i<=3" not in json.dumps(preset)
    assert len(preset["quiz_steps"]) == 2
    def post(path, **data):
        return client.post("/thinking/api/" + path, json={"session_id": start["session_id"], **data}).json
    assert post("stage1/submit", description="【回答】：循环边界为3，累加时需要包含最后一个数。")["passed"]
    values = {"1": "i<=3", "2": "sum=i;"}
    assert post("stage2/verify", quiz_answers=values)["wrong_steps"] == ["2"]
    values["2"] = "sum+=i;"
    assert post("stage2/verify", quiz_answers=values, quiz_version=preset["quiz_version"])["passed"]


@pytest.mark.parametrize("change", [
    {"correct_answer": "i<=4"},
    {"correct_answer": "i<=4", "code_line": "for(int i=1;i<=4;++i) sum+=i;"},
    {"type": "choice", "options": ["i<=4", "i<=3"], "correct_answer": "i<=4",
     "code_line": "i<=3"},
    {"type": "choice", "options": ["i<=4", "i<=3"], "correct_answer": "i<=4",
     "code_line": ""},
    {"type": "choice", "options": ["i<=4", "i<=3"], "correct_answer": "i<=4",
     "code_line": "i<=3", "preview_as_note": True},
])
def test_conflict_cannot_replace_a_valid_preset_or_grade_legacy_data(guided, change):
    app, aid = guided
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        step = dict(preset.get_quiz_steps()[0], code_line="for(int i=1;i<=3;++i) sum+=i;")
        step.update(change)
        with pytest.raises(ValueError):
            apply_generated_preset(preset, dict(generated(), quiz_steps=[step]))
        assert student_status(preset) == "ready"
        assert preset.get_quiz_steps()[0]["correct_answer"] == "i<=3"
        preset.quiz_steps = json.dumps([step])
        db.session.commit()
        assert student_status(preset) == "failed"
    client = app.test_client()
    client.post("/login", data=LOGIN)
    assert client.post("/thinking/api/start_session", json={"assignment_id": aid}).status_code == 503


def test_restore_only_unchanged_answers_and_reject_stale_requests(guided):
    app, aid = guided
    client = app.test_client()
    client.post("/login", data=LOGIN)
    endpoint = "/thinking/api/start_session"
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        steps = preset.get_quiz_steps() + [dict(STEP, step_id=2)]
        preset.quiz_steps = json.dumps(steps)
        db.session.commit()
    start = start_guided(client, aid)
    data = {"session_id": start["session_id"], "quiz_version": start["preset"]["quiz_version"]}
    assert client.post("/thinking/api/stage1/submit", json={
        **data, "description": "【回答】：循环边界为3，累加时需要包含最后一个数。",
    }).json["passed"]
    data["quiz_answers"] = {"1": "i<3", "2": "i<4"}
    assert not client.post("/thinking/api/stage2/verify", json=data).json["success"]
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        steps[0].update(question="初值", context_before="int sum=", context_after=";", correct_answer="0")
        preset.quiz_steps = json.dumps(steps)
        db.session.commit()
    for action in ("verify", "hint"):
        assert client.post("/thinking/api/stage2/" + action, json=data).json["error_code"] == "QUIZ_CHANGED"
    restored = client.post(endpoint, json={"assignment_id": aid}).json
    assert restored["stage2_block_order"] == {"2": "i<4"}
    data.update(quiz_version=restored["preset"]["quiz_version"], quiz_answers={"1": "0", "2": "i<=3"})
    assert client.post("/thinking/api/stage2/verify", json=data).json["passed"]


def test_review_uses_original_preset_after_replacement(guided):
    app, aid = guided
    post, sid = through_review(app, aid)
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        revised = dict(generated(), reference_code="int main(){return 6;}", key_steps=["返回值"],
                       quiz_steps=[dict(STEP, question="返回值", correct_answer="6")])
        apply_generated_preset(preset, revised)
        db.session.commit()
    restored = post("start_session", assignment_id=aid).json
    assert restored["preset"]["key_steps"] == ["循环边界"]
    from routes.thinking import _stage3_engagement_task_context
    with app.app_context():
        assert _stage3_engagement_task_context(sid) == ["循环求和", "循环边界"]
    assert "reference_code" not in restored["preset"]
    assert not post("stage3/fix_code", fixed_code=revised["reference_code"], request_id="wrong").json.get("correct")
    assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="original").json["correct"]
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        passes = session.logs.filter_by(event_type="stage_pass").order_by("stage").all()
        assert passes[1].get_metadata()["quiz_version"] == passes[2].get_metadata()["quiz_version"]
        assert passes[1].get_metadata()["review_preset"]["reference_code"] == REFERENCE


def test_fix_replay_requires_same_request_and_code(guided):
    app, aid = guided
    post, sid = through_review(app, aid)
    args = dict(fixed_code=REFERENCE, request_id="fix", total_time_seconds=47)
    result = post("stage3/fix_code", **args).json
    assert result["correct"]
    assert post("stage3/fix_code", **args).json["correct"]
    assert post("stage3/fix_code", fixed_code="other", request_id="fix").status_code == 409
    assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="other").status_code == 409
    confirmed = post("complete_session", total_time_seconds=500).json["session_lifecycle"]
    assert confirmed["elapsed_seconds"] == 47
    assert confirmed["completed_at"] == result["session_lifecycle"]["completed_at"]
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.logs.filter_by(stage=3, event_type="stage_pass").count() == 1
        assert AIChatTurn.query.filter_by(channel="feynman_fix").count() == 1


def test_fix_rollback_preserves_pending_review(guided):
    app, aid = guided
    post, sid = through_review(app, aid)
    with patch("routes.thinking._record_demo_guided_submission", side_effect=RuntimeError("db failure")):
        assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="failed").status_code == 500
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.status == "in_progress" and not session.stage3_completed
        assert not session.logs.filter_by(stage=3, event_type="stage_pass").count()
        assert AIChatTurn.query.filter_by(request_id="failed").one().status == "failed"
    assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="retry").json["correct"]


def test_interrupted_repair_claim_expires_without_blocking_retry(guided):
    app, aid = guided
    post, sid = through_review(app, aid)
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        turn = AIChatTurn(
            student_id=session.student_id, attempt_id=session.attempt_id, channel="feynman_fix",
            conversation_id=f"{session.attempt_id}:feynman_fix", request_id="interrupted",
        )
        db.session.add(turn)
        db.session.commit()
    assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="duplicate").status_code == 409
    with app.app_context():
        AIChatTurn.query.filter_by(request_id="interrupted").one().asked_at = datetime.utcnow() - timedelta(minutes=11)
        db.session.commit()
    assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="retry").json["correct"]
    with app.app_context():
        assert AIChatTurn.query.filter_by(request_id="interrupted").one().status == "failed"
        assert AIChatTurn.query.filter_by(channel="feynman_fix", status="completed").count() == 1
