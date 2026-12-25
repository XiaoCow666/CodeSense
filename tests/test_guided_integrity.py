"""Guided learning regressions for delayed writes, retries and versioned evidence."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

import routes.thinking as thinking
from models import (
    AIChatTurn, AssignmentThinkingPreset, LearningStageInterval, ThinkingSession, ThinkingStageLog, db,
)
from services.thinking_preset import apply_generated_preset
from utils.agents.memory import MemoryStore, SqlAlchemyEventStore
from tests.test_guided_presets import LOGIN, REFERENCE, guided, start_guided

DESCRIPTION = "【回答】：因为循环边界是3，所以从1到3求和要包含最后一项。"


def student(app):
    client = app.test_client()
    client.post("/login", data=LOGIN)
    return client


def send(client, sid, action, **fields):
    return client.post("/thinking/api/" + action, json={"session_id": sid, **fields})


def start_interval(client, aid, attempt, stage):
    result = client.post("/learning/intervals", json={
        "assignment_id": aid, "attempt_id": attempt, "stage": stage,
        "event": "start", "interval_key": "active-" + stage,
    })
    assert result.json["active"]


@pytest.mark.parametrize("stream", [False, True])
def test_slow_assessment_cannot_rewind_verified_quiz(guided, monkeypatch, stream):
    app, aid = guided
    first, second = student(app), student(app)
    start = start_guided(first, aid)
    sid = start["session_id"]
    attempt = start["attempt_id"]
    start_interval(first, aid, attempt, "solution_description")
    entered, resume = Event(), Event()
    evaluate = thinking.evaluate_description

    def delayed(answer, *args):
        value = evaluate(answer, *args)
        if answer.endswith("先提交"):
            entered.set()
            assert resume.wait(15)
        return value

    monkeypatch.setattr(thinking, "evaluate_description", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            first.post, "/thinking/api/stage1/submit",
            json={"session_id": sid, "description": DESCRIPTION + "先提交"},
            headers={"Accept": "text/event-stream"} if stream else {}, buffered=True,
        )
        try:
            assert entered.wait(10)
            assert send(second, sid, "stage1/submit", description=DESCRIPTION).json["passed"]
            start_interval(second, aid, attempt, "block_programming")
            assert send(second, sid, "stage2/verify", quiz_answers={"1": "i<=3"}).json["passed"]
        finally:
            resume.set()
        assert b"STAGE1_NOT_ACTIVE" in future.result(timeout=10).data
    restored = send(second, sid, "start_session", assignment_id=aid).json
    assert restored["current_stage"] == 3 and restored["stage1_description"] == DESCRIPTION
    start_interval(second, aid, attempt, "feynman")
    for message in ("请小明先问我。", DESCRIPTION.split("：")[1]):
        reply = send(second, sid, "stage3/forum/message", target_role="student_agent", message=message)
    assert reply.json["primary"]["buggy_code"]
    for _ in range(2):
        assert send(second, sid, "stage3/fix_code", fixed_code=REFERENCE, request_id="same-fix").json["correct"]
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.status == "completed" and session.completed_at
        passes = session.logs.filter_by(event_type="stage_pass").order_by(ThinkingStageLog.id).all()
        assert [p.stage for p in passes] == [1, 2, 3]
        assert session.logs.filter_by(event_type="description_submit").count() == 1
        assert AIChatTurn.query.filter_by(channel="feynman_fix", status="completed").count() == 1
        messages = session.logs.filter_by(event_type="agent_user_message").order_by(ThinkingStageLog.id).all()
        reasons = [m.get_metadata()["engagement_assessment"]["reason"] for m in messages]
        assert reasons == ["no_learning_signal", "meaningful"]
        assert len(MemoryStore(SqlAlchemyEventStore()).load(sid).state.learning_evidence) == 1
        turns = AIChatTurn.query.filter_by(channel="feynman_forum").all()
        assert len(turns) == 2 and all(t.status == "completed" and t.response for t in turns)
        intervals = LearningStageInterval.query.filter_by(attempt_id=attempt).all()
        assert len(intervals) == 3 and all(i.ended_at for i in intervals)


def test_restore_already_rewound_session(guided):
    app, aid = guided
    client = student(app)
    sid = start_guided(client, aid)["session_id"]
    assert send(client, sid, "stage1/submit", description=DESCRIPTION).json["passed"]
    assert send(client, sid, "stage2/verify", quiz_answers={"1": "i<=3"}).json["passed"]
    with app.app_context():
        db.session.get(ThinkingSession, sid).current_stage = 2  # persisted legacy race
        db.session.commit()
    restored = send(client, sid, "start_session", assignment_id=aid).json
    assert restored["current_stage"] == 3 and restored["session_id"] == sid


def test_retry_records_one_wrong_attempt_and_preserves_real_second_attempt(guided):
    app, aid = guided
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        apply_generated_preset(preset, dict(
            reference_code=REFERENCE, key_steps=["循环边界"],
            difficulty_config={"guided_questions": ["循环什么时候停止？"]},
            quiz_steps=[dict(step_id=1, type="choice", question="边界",
                             options=["i<3", "i<=3"], correct_answer="i<=3")],
        ))
        db.session.commit()
    client = student(app)
    sid = start_guided(client, aid)["session_id"]
    assert send(client, sid, "stage1/submit", description=DESCRIPTION).json["passed"]
    for rid in ["first", "first", "second"]:
        result = send(client, sid, "stage2/verify", request_id=rid, quiz_answers={"1": "i<3"}).json
        assert result["wrong_steps"] == ["1"]
    conflict = send(client, sid, "stage2/verify", request_id="second", quiz_answers={"1": "i<=3"})
    assert conflict.json["error_code"] == "REQUEST_CONFLICT"
    with app.app_context():
        logs = db.session.get(ThinkingSession, sid).logs
        assert logs.filter_by(event_type="verify_attempt").count() == 2
        assert logs.filter_by(event_type="verify_fail").count() == 2


def test_reference_discussion_and_quiz_share_snapshot_and_annotation(guided):
    app, aid = guided
    client = student(app)
    start = client.post("/thinking/api/start_session", json={"assignment_id": aid}).json
    sid = start["session_id"]
    version = start["preset"]["quiz_version"]
    selected = send(client, sid, "learning-path", learning_path="reference_32", quiz_version=version)
    assert selected.json["current_stage"] == 3
    assert selected.json["session_lifecycle"]["progress_percent"] == 0
    for question in [
        "输入 n 为零时循环边界应该怎么写？", "循环变量 i 为什么需要每轮递增一？",
        "如果求和的上限变成了六，循环条件应该如何修改？",
        "循环边界把小于等于改成小于之后，为什么最后一项会被漏掉？",
        "如何验证循环边界是否包含最后一个数字？",
    ]:
        send(client, sid, "stage3/forum/message", message=question, target_role="teacher_agent")
        with app.app_context():
            if db.session.get(ThinkingSession, sid).current_stage == 2:
                break
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.stage3_completed and not session.stage2_completed
        preset = AssignmentThinkingPreset.query.one()
        apply_generated_preset(preset, dict(
            reference_code="int main(){return 6;}", key_steps=["返回值"],
            quiz_steps=[dict(step_id=1, type="fill", question="返回值", correct_answer="6")],
        ))
        db.session.commit()
    restored = send(client, sid, "start_session", assignment_id=aid).json
    assert restored["session_lifecycle"]["progress_percent"] == 50
    assert [row["stage"] for row in restored["session_lifecycle"]["stages"]] == [3, 2]
    assert restored["preset"]["quiz_version"] == version
    assert "reference_code" not in restored["preset"]
    result = send(client, sid, "stage2/verify", quiz_version=version, quiz_answers={"1": "i<=3"})
    assert result.json["session_completed"]
    with app.app_context():
        logs = db.session.get(ThinkingSession, sid).logs
        selected = logs.filter_by(event_type="learning_path_selected").one().get_metadata()
        for event in ("stage_pass", "verify_attempt", "session_complete"):
            for row in logs.filter_by(event_type=event):
                assert row.get_metadata()["quiz_version"] == version
        attempt = logs.filter_by(event_type="verify_attempt").one()
        assert attempt.get_metadata()["annotation_revision_id"] == selected["annotation_revision_id"]


def test_unsupported_answer_and_provider_failure_do_not_advance(guided, monkeypatch):
    app, aid = guided
    client = student(app)
    sid = start_guided(client, aid)["session_id"]
    result = send(client, sid, "stage1/submit", description="【回答】：我完全不知道什么是循环边界，也不会做。")
    assert result.json["passed"] is False
    status = client.get(f"/thinking/api/session/{sid}/status").json["session"]
    assert status["progress_percent"] == 0 and status["stages"][0]["status"] == "current"

    def timeout(*_):
        raise TimeoutError

    monkeypatch.setattr(thinking, "evaluate_description", timeout)
    result = send(client, sid, "stage1/submit", description=DESCRIPTION)
    assert result.json["error_code"] == "EVALUATION_UNAVAILABLE"
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.current_stage == 1
        assert session.logs.filter_by(event_type="description_submit").count() == 1


def test_equivalent_integer_bound_only_with_other_code_unchanged(guided):
    from tests.test_guided_presets import through_review

    app, aid = guided
    post, sid = through_review(app, aid)
    alternative = REFERENCE.replace("i<=3", "i<4")
    wrong = alternative.replace("return 0", "return 99")
    assert post("stage3/fix_code", fixed_code=wrong, request_id="wrong").json["correct"] is False
    with app.app_context():
        assert db.session.get(ThinkingSession, sid).status == "in_progress"
    for _ in range(2):
        result = post("stage3/fix_code", fixed_code=alternative, request_id="retry").json
        assert result["correct"]
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.status == "completed"
        assert session.logs.filter_by(stage=3, event_type="stage_pass").count() == 1
        assert AIChatTurn.query.filter_by(request_id="retry", status="completed").count() == 1


def test_restart_during_fix_discards_old_result(guided, monkeypatch):
    from tests.test_guided_presets import through_review
    from utils.agents import tools

    app, aid = guided
    post, sid = through_review(app, aid)
    other = student(app)
    with app.app_context():
        attempt = db.session.get(ThinkingSession, sid).attempt_id
    entered, resume = Event(), Event()
    original = tools.check_submission_syntax

    def delay(*args):
        entered.set()
        assert resume.wait(15)
        return original(*args)

    monkeypatch.setattr(tools, "check_submission_syntax", delay)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(post, "stage3/fix_code", fixed_code=REFERENCE, request_id="inflight")
        try:
            assert entered.wait(10)
            result = other.post("/learning/attempts/restart", json={
                "assignment_id": aid, "attempt_id": attempt, "request_id": "new-attempt",
            })
            assert result.json["attempt_no"] == 2
            new = start_guided(other, aid)
            assert new["attempt_id"] == result.json["attempt_id"]
        finally:
            resume.set()
        assert pending.result(timeout=10).status_code == 409
    assert send(other, new["session_id"], "stage1/submit", description=DESCRIPTION).json["passed"]
    with app.app_context():
        old = db.session.get(ThinkingSession, sid)
        assert old.status == "abandoned" and not old.stage3_completed and not old.completed_at
        assert not old.logs.filter_by(stage=3, event_type="stage_pass").count()
        assert AIChatTurn.query.filter_by(request_id="inflight").one().status == "failed"


def test_stage1_retry_replays_only_the_original_response(guided, monkeypatch):
    app, aid = guided
    client = student(app)
    sid = start_guided(client, aid)["session_id"]
    calls = []

    def grade(*args):
        calls.append(args)
        return 30, "请解释边界"

    monkeypatch.setattr(thinking, "evaluate_description", grade)
    payload = dict(description="请再提示一下。", request_id="retry")
    first = send(client, sid, "stage1/submit", **payload)
    assert first.json["score"] == 30
    assert send(client, sid, "stage1/submit", **payload).json == first.json
    changed = send(client, sid, "stage1/submit", description=DESCRIPTION, request_id="retry")
    assert changed.json["error_code"] == "REQUEST_CONFLICT" and len(calls) == 1
    assert send(client, sid, "stage1/submit", description=payload["description"], request_id="new").json == first.json
    with app.app_context():
        assert len(calls) == 2
        assert db.session.get(ThinkingSession, sid).logs.filter_by(event_type="description_submit").count() == 2


def test_boundary_evidence_and_inconsistent_model_answer(guided, monkeypatch):
    from services.llm_client import SharedLLMClient

    app, aid = guided
    client = student(app)
    sid = start_guided(client, aid)["session_id"]

    def grade(text):
        return send(client, sid, "stage1/submit", description="【回答】：" + text).json

    assert grade("循环从1到4，边界是4，每一项都相加。")["passed"] is False
    monkeypatch.setattr(SharedLLMClient, "is_available", lambda self: True)

    def inconsistent(self, messages, **kwargs):
        assert "计算 1 到 3 的和" in messages[-1]["content"]
        return '{"score":90, "feedback":"边界不符", "boundary_correct":false}'

    monkeypatch.setattr(SharedLLMClient, "chat", inconsistent)
    assert grade("输入字符串并存入数组。")["error_code"] == "EVALUATION_UNAVAILABLE"
    with app.app_context():
        assert db.session.get(ThinkingSession, sid).logs.filter_by(event_type="description_submit").count() == 1
    monkeypatch.setattr(SharedLLMClient, "is_available", lambda self: False)
    assert grade("循环边界从一到三，包含三，每次加一并累加，我不知道还有没有别的办法。")["passed"]


@pytest.mark.parametrize("defaults", [True, False])
def test_all_visible_questions_required_before_assessment(guided, monkeypatch, defaults):
    app, aid = guided
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        preset.difficulty_config = '{}' if defaults else '{"guided_questions":["起点？","  ","怎样累加？","终点？"]}'
        db.session.commit()
    client = student(app)
    start = start_guided(client, aid)
    sid = start["session_id"]
    questions = start["preset"]["guided_questions"]
    assert len(questions) == 3
    calls = []

    def evaluate(description, *_):
        calls.append(description)
        return 50, "可以继续"

    monkeypatch.setattr(thinking, "evaluate_description", evaluate)
    blocks = [f"【问题 {i}】：{q}\n【回答】：{answer}" for i, (q, answer) in enumerate(
        zip(questions, ["1", "逐项加起来", "暂时不确定"]), 1)]
    for incomplete in (blocks[:2], blocks[1:], [blocks[0], blocks[0], blocks[2]],
                       [blocks[0], blocks[1].replace("逐项加起来", "  "), blocks[2]], [DESCRIPTION]):
        response = send(client, sid, "stage1/submit", description="\n\n".join(incomplete))
        assert response.status_code == 400 and response.json["error_code"] == "STAGE1_INCOMPLETE"
    assert not calls
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.current_stage == 1 and session.stage1_score is None
        assert not session.logs.filter_by(event_type="description_submit").count()
    complete = "\n\n".join(blocks)
    response = send(client, sid, "stage1/submit", description=complete)
    assert response.json["passed"] and calls == [complete]
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.current_stage == 2 and session.stage1_description == complete


def test_guided_stream_persists_all_stages_with_local_execution_disabled(guided, monkeypatch):
    app, aid = guided
    monkeypatch.setitem(app.config, 'LOCAL_CODE_EXECUTION_ENABLED', False)
    monkeypatch.setattr('utils.sandbox_runner._find_compiler', lambda: pytest.fail('compiler lookup'))
    client = student(app)
    sid = start_guided(client, aid)['session_id']

    def stream(action, request_id, **fields):
        response = client.post(
            '/thinking/api/' + action, headers={'Accept': 'text/event-stream'}, buffered=True,
            json={'session_id': sid, 'request_id': request_id, **fields},
        )
        events = [json.loads(line[6:]) for line in response.get_data(as_text=True).splitlines()
                  if line.startswith('data: ')]
        assert events and events[-1]['type'] == 'done', events
        return events[-1]['result']

    assert stream('stage1/submit', 'description', description=DESCRIPTION)['passed']
    monkeypatch.setattr(thinking, 'generate_stage2_hint_stream', lambda *_: iter(['hint']))
    hint = client.post('/thinking/api/stage2/hint', headers={'Accept': 'text/event-stream'}, buffered=True,
                       json={'session_id': sid, 'current_blocks': ['1']})
    assert b'"hint_count":1' in hint.data
    assert stream('stage2/verify', 'quiz', quiz_answers={'1': 'i<=3'})['passed']
    for index, message in enumerate(('请小明先问我。', DESCRIPTION.split('：')[1])):
        reply = stream('stage3/forum/message', f'forum-{index}', target_role='student_agent', message=message)
    assert reply['primary']['buggy_code']
    assert stream('stage3/fix_code', 'fix', fixed_code=REFERENCE)['correct']
    with app.app_context():
        session = db.session.get(ThinkingSession, sid)
        assert session.status == 'completed' and session.completed_at
        assert session.stage2_completed and session.stage3_completed
        assert session.stage2_hint_count == 1
        assert json.loads(session.stage2_block_order) == {'1': 'i<=3'}
        passes = session.logs.filter_by(event_type='stage_pass').order_by(ThinkingStageLog.id).all()
        assert [event.stage for event in passes] == [1, 2, 3]
