import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import create_app
from config import TestingConfig as _TestingConfig
from models import Assignment, AssignmentThinkingPreset, Submission, TestCase as DbTestCase, ThinkingSession, ThinkingStageLog, User, db
from routes import thinking as thinking_routes
from services.direct_code_path import complete_direct_code_session_for_submission
from services.stage3_engagement import ASSESSMENT_SOURCE, ASSESSMENT_VERSION
from utils.agents.contracts import AgentRole
from utils.agents.feynman import build_feynman_runtime


def test_adaptive_route_ui_connects_selection_validation_build_and_submission():
    template = Path('templates/thinking/arena.html').read_text(encoding='utf-8')
    script = Path('static/js/thinking.js').read_text(encoding='utf-8')
    stylesheet = Path('static/css/thinking.css').read_text(encoding='utf-8')

    assert 'id="adaptive-validation-card"' in template
    assert 'id="adaptive-stage2-card"' in template
    assert '进入代码编辑器并交卷' in template
    assert "progress.dataset.route = directCode ? '2' : validatesIdea ? '3-2' : '1-2-3'" in script
    assert "initStage(3);" in script
    assert "initStage(2);" in script
    assert '.progress-steps[data-route="3-2"]' in stylesheet
    assert '.progress-steps[data-route="2"]' in stylesheet
    assert '提交代码评分达到 60 分即可过关' in template


def test_stage2_and_stage3_inputs_are_keyboard_only():
    template = Path('templates/thinking/arena.html').read_text(encoding='utf-8')
    script = Path('static/js/thinking.js').read_text(encoding='utf-8')

    assert 'id="companion-chat-input"' in template
    assert 'data-hand-typed-stages="2"' in template
    assert template.count('data-hand-typed="true"') >= 2
    assert "startVoiceInput('forum-input-teacher'" not in template
    assert "startVoiceInput('forum-input-student'" not in template
    assert "'copy', 'cut', 'paste', 'drop', 'dragover', 'contextmenu'" in script
    assert "'insertFromPaste', 'insertFromPasteAsQuotation', 'insertFromDrop', 'insertFromYank'" in script
    assert "if (Number(state.currentStage) >= 2)" in script
    assert 'formData.append(\'session_id\', String(state.sessionId || \'\'));' in script
    assert 'session_id: state.sessionId' in script
    assert 'id="code-fix-input" maxlength="12000"' in script
    assert 'bindHandTypedInput(fixInput);' in script


@pytest.fixture
def adaptive_path_context(tmp_path, monkeypatch):
    database_path = tmp_path / "adaptive-learning-paths.db"
    monkeypatch.setattr(_TestingConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{database_path}")
    app = create_app("testing")
    with app.app_context():
        db.create_all()
        student = User(student_id="adaptive-student", username="adaptive-student", usertype="学生")
        student.password = "password"
        assignment = Assignment(
            title="循环求和",
            description="输入 n，计算 1 到 n 的和。",
            creator_id=student.student_id,
        )
        preset = AssignmentThinkingPreset(
            assignment=assignment,
            reference_code="int main() { int n; return 0; }",
            key_steps=json.dumps(["读取输入", "循环累加", "输出结果"], ensure_ascii=False),
            quiz_steps=json.dumps([{
                "step_id": 1,
                "type": "fill",
                "question": "填写循环初值",
                "correct_answer": "0",
            }], ensure_ascii=False),
            algorithm_summary="读取 n，用循环把 1 到 n 累加到 sum，最后输出 sum。",
            status="ready",
        )
        db.session.add_all([student, assignment, preset])
        db.session.commit()
        assignment_id = assignment.id

    client = app.test_client()
    response = client.post("/login", data={"username": "adaptive-student", "password": "password"})
    assert response.status_code in {302, 303}
    start = client.post("/thinking/api/start_session", json={"assignment_id": assignment_id})
    assert start.status_code == 200
    session_id = start.json["session_id"]
    yield app, client, session_id, assignment_id
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_new_session_exposes_three_path_choice_without_reference_code(adaptive_path_context):
    _, client, _, assignment_id = adaptive_path_context

    response = client.post("/thinking/api/start_session", json={"assignment_id": assignment_id})

    assert response.status_code == 200
    assert response.json["learning_path"] == "undecided"
    assert response.json["stage_order"] == [1, 2, 3]
    assert "循环把 1 到 n 累加" in response.json["reference_approach"]
    serialized = json.dumps(response.json, ensure_ascii=False)
    assert "int main()" not in serialized


def test_no_idea_keeps_the_original_123_route(adaptive_path_context):
    app, client, session_id, _ = adaptive_path_context

    response = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "guided_123",
    })

    assert response.status_code == 200
    assert response.json["current_stage"] == 1
    assert response.json["stage_order"] == [1, 2, 3]
    with app.app_context():
        session = db.session.get(ThinkingSession, session_id)
        assert session.learning_path == "guided_123"
        assert session.current_stage == 1
        assert session.stage1_description is None


def test_reference_idea_enters_stage3_before_stage2(adaptive_path_context):
    app, client, session_id, _ = adaptive_path_context
    response = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "reference_32",
    })

    assert response.status_code == 200
    assert response.json["current_stage"] == 3
    assert response.json["stage_order"] == [3, 2]
    assert response.json["forum_history"]
    with app.app_context():
        session = db.session.get(ThinkingSession, session_id)
        assert session.learning_path == "reference_32"
        assert session.current_stage == 3
        assert session.stage2_completed is False
        assert session.stage3_completed is False
        assert session.proposed_approach
        assert thinking_routes._stage3_session_is_active(session) is True


def test_custom_idea_goes_directly_to_code_submission(adaptive_path_context):
    app, client, session_id, assignment_id = adaptive_path_context
    response = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "custom_32",
        "proposed_approach": "使用递归计算并通过缓存避免重复计算。",
    })

    assert response.status_code == 200
    assert response.json["current_stage"] == 2
    assert response.json["stage_order"] == [2]
    assert response.json["redirect_url"].endswith(f"/submit/{assignment_id}")
    assert response.json["forum_history"] == []
    assert response.json["forum_state"] is None
    assert response.json["user_goal"] is None
    with app.app_context():
        session = db.session.get(ThinkingSession, session_id)
        assert session.learning_path == "custom_32"
        assert session.current_stage == 2
        assert session.stage2_completed is False
        assert session.stage3_completed is False
        assert thinking_routes._stage3_session_is_active(session) is False


def test_custom_path_rejects_an_empty_idea(adaptive_path_context):
    app, client, session_id, _ = adaptive_path_context

    response = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "custom_32",
        "proposed_approach": "不会",
    })

    assert response.status_code == 400
    with app.app_context():
        session = db.session.get(ThinkingSession, session_id)
        assert session.learning_path == "undecided"
        assert session.current_stage == 1


def test_adaptive_stage3_validation_returns_to_stage2_then_finishes(
    adaptive_path_context,
):
    app, client, session_id, _ = adaptive_path_context
    selected = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "reference_32",
    })
    assert selected.status_code == 200

    started = datetime(2026, 12, 4, 8, 0, 0)
    questions = [
        "为什么循环累加要从一开始？",
        "输入 n 为零时循环边界应该怎么写？",
        "怎样保证每一轮都会更新 sum？",
        "最后为什么输出 sum 就是正确结果？",
    ]
    with app.app_context():
        for index, question in enumerate(questions, start=1):
            db.session.add(ThinkingStageLog(
                session_id=session_id,
                stage=3,
                event_type="agent_user_message",
                role="student",
                content=question,
                metadata_json=json.dumps({
                    "request_id": f"adaptive-question-{index}",
                    "engagement_assessment": {
                        "source": ASSESSMENT_SOURCE,
                        "version": ASSESSMENT_VERSION,
                        "valid_message": True,
                        "valid_question": True,
                        "reason": "task_relevant_question",
                        "intent": "question",
                    },
                }, ensure_ascii=False),
                created_at=started + timedelta(minutes=index),
            ))
        db.session.commit()
        session = db.session.get(ThinkingSession, session_id)
        result = thinking_routes._maybe_complete_stage3_from_engagement(
            session,
            "adaptive-complete",
        )
        assert result["questions_complete"] is True
        db.session.refresh(session)
        assert session.stage3_completed is True
        assert session.stage2_completed is False
        assert session.current_stage == 2
        assert session.status == "in_progress"

    verified = client.post("/thinking/api/stage2/verify", json={
        "session_id": session_id,
        "quiz_answers": {"1": "0"},
    })

    assert verified.status_code == 200
    assert verified.json["passed"] is True
    assert verified.json["session_completed"] is True
    assert verified.json["current_stage"] == 2
    with app.app_context():
        session = db.session.get(ThinkingSession, session_id)
        assert session.stage2_completed is True
        assert session.stage3_completed is True
        assert session.status == "completed"
        assert session.completed_at is not None


def test_adaptive_stage3_does_not_expose_code_repair_actions(adaptive_path_context):
    app, client, session_id, _ = adaptive_path_context
    selected = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "reference_32",
    })
    assert selected.status_code == 200

    response = client.post("/thinking/api/stage3/write_code", json={
        "session_id": session_id,
        "request_id": "adaptive-write-code",
    })

    assert response.status_code == 409
    assert response.json["error_code"] == "IDEA_VALIDATION_ONLY"
    with app.app_context():
        session = db.session.get(ThinkingSession, session_id)
        preset = AssignmentThinkingPreset.query.filter_by(
            assignment_id=session.assignment_id,
        ).one()
        runtime = build_feynman_runtime(session, session.assignment, preset)
        tool_names = {
            item["name"] for item in runtime.tools.specs_for(AgentRole.STUDENT_AGENT)
        }
        assert "generate_buggy_attempt" not in tool_names
        assert "evaluate_fix" not in tool_names


def test_stage3_rejects_voice_optimization_and_audio_upload(adaptive_path_context):
    _, client, session_id, _ = adaptive_path_context
    selected = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "reference_32",
    })
    assert selected.status_code == 200
    assert selected.json["current_stage"] == 3

    optimized = client.post("/thinking/api/stt/optimize", json={
        "session_id": session_id,
        "text": "这段内容来自语音。",
    })
    uploaded = client.post(
        "/thinking/api/stt/transcribe",
        data={"session_id": str(session_id)},
    )

    assert optimized.status_code == 409
    assert optimized.json["error_code"] == "HAND_TYPED_INPUT_REQUIRED"
    assert uploaded.status_code == 409
    assert uploaded.json["error_code"] == "HAND_TYPED_INPUT_REQUIRED"


def test_stage2_rejects_voice_but_stage1_still_accepts_its_voice_route(
    adaptive_path_context,
):
    app, client, session_id, _ = adaptive_path_context

    stage1 = client.post(
        "/thinking/api/stt/transcribe",
        data={"session_id": str(session_id)},
    )
    assert stage1.status_code == 400
    assert stage1.json["error"] == "未包含音频文件"

    with app.app_context():
        session = db.session.get(ThinkingSession, session_id)
        session.learning_path = "custom_32"
        session.proposed_approach = "循环累加"
        session.current_stage = 2
        session.stage3_completed = True
        session.status = "in_progress"
        db.session.commit()

    stage2 = client.post("/thinking/api/stt/optimize", json={
        "session_id": session_id,
        "text": "这段内容来自语音。",
    })
    assert stage2.status_code == 409
    assert stage2.json["error_code"] == "HAND_TYPED_INPUT_REQUIRED"


def test_custom_route_completes_only_after_qualifying_code_score(adaptive_path_context):
    app, client, session_id, assignment_id = adaptive_path_context
    selected = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "custom_32",
        "proposed_approach": "使用递归加缓存计算结果，并显式处理边界。",
    })
    assert selected.status_code == 200

    with app.app_context():
        failed_submission = Submission(
            student_id="adaptive-student",
            assignment_id=assignment_id,
            code="int main(){return 0;}",
            language="cpp",
            status="evaluated",
            score=59,
        )
        db.session.add(failed_submission)
        db.session.flush()
        assert complete_direct_code_session_for_submission(failed_submission) is False
        session = db.session.get(ThinkingSession, session_id)
        assert session.status == "in_progress"

        passed_submission = Submission(
            student_id="adaptive-student",
            assignment_id=assignment_id,
            code="int main(){return 0;}",
            language="cpp",
            status="evaluated",
            score=60,
        )
        db.session.add(passed_submission)
        db.session.flush()
        assert complete_direct_code_session_for_submission(passed_submission) is True
        db.session.commit()

        db.session.refresh(session)
        assert session.status == "completed"
        assert session.current_stage == 2
        assert session.stage2_completed is True
        assert session.stage3_completed is False
        assert ThinkingStageLog.query.filter_by(
            session_id=session_id,
            event_type="session_complete",
        ).count() == 1


def test_custom_route_accepts_alternative_code_by_sandbox_results(adaptive_path_context):
    app, client, session_id, assignment_id = adaptive_path_context
    selected = client.post("/thinking/api/learning-path", json={
        "session_id": session_id,
        "learning_path": "custom_32",
        "proposed_approach": "不用循环，直接使用等差数列公式计算总和。",
    })
    assert selected.status_code == 200

    with app.app_context():
        db.session.add_all([
            DbTestCase(assignment_id=assignment_id, input_data="1\n", expected_output="1\n"),
            DbTestCase(assignment_id=assignment_id, input_data="2\n", expected_output="3\n"),
            DbTestCase(assignment_id=assignment_id, input_data="3\n", expected_output="6\n"),
            DbTestCase(assignment_id=assignment_id, input_data="4\n", expected_output="10\n"),
            DbTestCase(assignment_id=assignment_id, input_data="5\n", expected_output="15\n"),
        ])
        db.session.flush()

        poor_execution = Submission(
            student_id="adaptive-student",
            assignment_id=assignment_id,
            code="int main(){return 0;}",
            language="cpp",
            status="evaluated",
            score=99,
            sandbox_status="partial",
            sandbox_passed=2,
            sandbox_total=5,
        )
        db.session.add(poor_execution)
        db.session.flush()
        assert complete_direct_code_session_for_submission(poor_execution) is False
        assert poor_execution.score == 40

        formula_solution = Submission(
            student_id="adaptive-student",
            assignment_id=assignment_id,
            code=(
                "#include <iostream>\n"
                "int main(){long long n;std::cin>>n;std::cout<<n*(n+1)/2;}"
            ),
            language="cpp",
            status="evaluated",
            score=10,
            sandbox_status="passed",
            sandbox_passed=5,
            sandbox_total=5,
        )
        db.session.add(formula_solution)
        db.session.flush()
        assert complete_direct_code_session_for_submission(formula_solution) is True
        assert formula_solution.score == 100
        db.session.commit()

        session = db.session.get(ThinkingSession, session_id)
        assert session.status == "completed"
        assert session.stage2_completed is True
