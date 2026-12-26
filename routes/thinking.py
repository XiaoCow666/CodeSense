"""
三阶段引导式学习系统 — 路由模块
Blueprint: thinking, URL前缀: /thinking
"""
import json
import ipaddress
import hashlib
import os
import traceback
import uuid
import re
from datetime import datetime as dt
import math

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import current_user
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import (db, AIChatTurn, Assignment, AssignmentThinkingPreset,
                    LearningAttempt, ThinkingSession, ThinkingStageLog, Submission, User)
from utils.auth import login_required, student_required, teacher_required
from utils.access import (
    can_access_assignment,
    can_access_thinking_session,
    can_manage_assignment,
)
from utils.guided_cpp import broken_decimal, changed_literal_spacing, check_fill_syntax, same_code
from utils.thinking_ai import (
    generate_preset, evaluate_description, generate_stage1_hint,
    generate_stage1_hint_stream, generate_stage2_hint, generate_stage2_hint_stream,
    companion_agent_chat, companion_agent_chat_stream, sanitize_response
)
from utils.sse import sse_event, sse_response, sse_blocking_events, wants_sse
from utils.upload_safety import UploadValidationError, validate_upload
from utils.agents.contracts import AgentRole, Stage3MessageKind, Stage3Target
from utils.agents.coverage import load_coverage_config
from utils.agents.feynman import build_feynman_runtime
from utils.agents.dialogue_style import (
    build_student_initial_question,
    build_teacher_welcome,
)
from utils.agents.goal import build_stage3_user_goal
from utils.agents.memory import MemoryStore, SqlAlchemyEventStore
from utils.agents.orchestrator import Stage3Orchestrator
from services.demo_experience import (
    DEMO_STUDENT_ID,
    is_demo_guided_assignment,
    ensure_demo_guided_preset,
)
from services.demo_database import current_demo_run_id, is_active_demo_run
from services.llm_client import chat_time_budget
from services.thinking_preset import (
    apply_generated_preset as _apply_generated_preset, generation_failed, student_status, available_quiz,
    content_version, preset_snapshot,
)
from services.learning_capture import (
    LearningCaptureConflict, captured_ai_sse_response, finish_ai_turn, get_annotation_revision,
    get_attempt, legacy_in_progress_session, start_ai_turn, lock_guided_session, close_guided_intervals,
)
from services.session_lifecycle import (
    LIFECYCLE_STATUSES,
    can_view_session,
    can_view_assignment,
    latest_session_activity,
    session_lifecycle_payload,
)
from services.stage3_engagement import (
    ASSESSMENT_SOURCE,
    ASSESSMENT_VERSION,
    EngagementAssessment,
    assess_stage3_message,
    summarize_stage3_engagement,
)

thinking = Blueprint('thinking', __name__, url_prefix='/thinking')

LEARNING_PATH_UNDECIDED = 'undecided'
LEARNING_PATH_GUIDED = 'guided_123'
LEARNING_PATH_REFERENCE = 'reference_32'
LEARNING_PATH_CUSTOM = 'custom_32'
ADAPTIVE_LEARNING_PATHS = frozenset({LEARNING_PATH_REFERENCE})
DIRECT_CODE_LEARNING_PATHS = frozenset({LEARNING_PATH_CUSTOM})
VALID_LEARNING_PATHS = frozenset({
    LEARNING_PATH_UNDECIDED,
    LEARNING_PATH_GUIDED,
    *ADAPTIVE_LEARNING_PATHS,
    *DIRECT_CODE_LEARNING_PATHS,
})


def _learning_path(thinking_session) -> str:
    value = str(getattr(thinking_session, 'learning_path', '') or '').strip()
    return value if value in VALID_LEARNING_PATHS else LEARNING_PATH_UNDECIDED


def _uses_adaptive_32_path(thinking_session) -> bool:
    return _learning_path(thinking_session) in ADAPTIVE_LEARNING_PATHS


def _uses_direct_code_path(thinking_session) -> bool:
    return _learning_path(thinking_session) in DIRECT_CODE_LEARNING_PATHS


def _reference_approach(preset) -> str:
    summary = str(getattr(preset, 'algorithm_summary', '') or '').strip()
    if summary:
        return summary[:10000]
    getter = getattr(preset, 'get_key_steps', None)
    key_steps = getter() if callable(getter) else []
    steps = [str(item).strip() for item in (key_steps or []) if str(item).strip()]
    if steps:
        return ('建议按以下关键步骤推进：' + ' → '.join(steps))[:10000]
    return '先明确输入和输出，再拆分核心处理步骤，最后检查边界情况和结果输出。'


def _learning_path_payload(thinking_session, preset=None) -> dict:
    if _uses_adaptive_32_path(thinking_session):
        stage_order = [3, 2]
    elif _uses_direct_code_path(thinking_session):
        stage_order = [2]
    else:
        stage_order = [1, 2, 3]
    return {
        'learning_path': _learning_path(thinking_session),
        'proposed_approach': str(
            getattr(thinking_session, 'proposed_approach', '') or ''
        )[:10000],
        'reference_approach': _reference_approach(preset) if preset else '',
        'stage_order': stage_order,
    }


def _extract_stage3_message(data: dict) -> str:
    message = str(data.get('message') or '').strip()
    if message:
        return message[:12000]
    messages = data.get('messages') or []
    if not isinstance(messages, list):
        return ''
    for item in reversed(messages):
        if isinstance(item, dict) and item.get('role') == 'user':
            return str(item.get('content') or '').strip()[:12000]
    return ''


def _request_id(data: dict) -> str:
    value = str(data.get('request_id') or '').strip()
    return value[:80] if value else uuid.uuid4().hex


def _capture_request_id(request_id):
    if len(request_id) > 64 or not re.fullmatch(r'[A-Za-z0-9_.:-]+', request_id):
        return hashlib.sha256(request_id.encode('utf-8')).hexdigest()
    return request_id


def _start_guided_turn(thinking_session, request_id, *, channel, question, stage, context=None, code=None):
    attempt_id = thinking_session.attempt_id
    if attempt_id is None:
        attempt = get_attempt(thinking_session.student_id, thinking_session.assignment_id)
        linked_session = ThinkingSession.query.filter_by(attempt_id=attempt.id).first()
        if attempt.attempt_no != 1 or (linked_session and linked_session.id != thinking_session.id):
            raise LearningCaptureConflict('做题轮次已更新，请刷新页面')
        thinking_session.attempt_id = attempt.id
        attempt_id = attempt.id
    turn, created = start_ai_turn(
        thinking_session.student_id, thinking_session.assignment_id,
        channel=channel, question=question, stage=stage, attempt_id=attempt_id,
        request_id=_capture_request_id(request_id), context=context, code=code,
    )
    db.session.commit()
    return turn, created


def _complete_guided_turn(turn_id, response=None, status='completed'):
    finish_ai_turn(turn_id, response=response, status=status)
    db.session.commit()


def _companion_log_contents(logs, student_id):
    references = {}
    for log in logs:
        if log.event_type == 'companion_chat' and log.content is None:
            turn_id = log.get_metadata().get('chat_turn_id')
            if isinstance(turn_id, int):
                references[log.id] = turn_id
    if not references:
        return {}
    turns = {
        turn.id: turn for turn in AIChatTurn.query.filter(
            AIChatTurn.student_id == student_id,
            AIChatTurn.id.in_(references.values()),
        )
    }
    return {
        log.id: (turns[references[log.id]].question if log.role == 'student'
                 else turns[references[log.id]].response)
        for log in logs if log.id in references and references[log.id] in turns
    }


def _capture_guided_error(turn_id, response=None, status='failed'):
    if turn_id is None:
        return
    try:
        _complete_guided_turn(turn_id, response, status)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('保存引导对话结束状态失败')


def _stage3_stream_response(work, start_message='正在处理阶段3对话...', *, turn_id=None):
    """Return a common SSE envelope for structured Stage3 operations."""
    def generate():
        try:
            yield sse_event({'type': 'start', 'message': start_message})
            result = work()
            if isinstance(result, dict):
                payload = {'type': 'done', 'done': True, 'result': result}
                payload.update(result)
            else:
                payload = {'type': 'done', 'done': True, 'result': result}
            yield sse_event(payload)
        except LearningCaptureConflict:
            db.session.rollback()
            _capture_guided_error(turn_id)
            yield sse_event({'type': 'error', 'error_code': 'LEARNING_ATTEMPT_CONFLICT',
                             'message': '做题轮次或请求已更新，请刷新页面'})
        except GeneratorExit:
            db.session.rollback()
            _capture_guided_error(turn_id, status='interrupted')
            raise
        except Exception:
            db.session.rollback()
            _capture_guided_error(turn_id)
            current_app.logger.exception('阶段3流式处理失败')
            yield sse_event({
                'type': 'error',
                'error': 'STAGE3_REQUEST_FAILED',
                'message': '阶段3处理失败，请稍后重试',
            })

    return captured_ai_sse_response(turn_id, generate())


def _unwrap_stage3_error(value):
    """Turn a legacy Flask error tuple into an exception for SSE callers."""
    if not isinstance(value, tuple):
        return value
    response = value[0]
    body = response.get_json(silent=True) if hasattr(response, 'get_json') else None
    message = (body or {}).get('error') or (body or {}).get('message') or '阶段3请求失败'
    raise RuntimeError(message)


def _stage3_validation_response(error_response, start_message):
    if wants_sse():
        return _stage3_stream_response(lambda: _unwrap_stage3_error(error_response), start_message)
    return error_response


def _stage3_forum_history(session_id: int):
    return MemoryStore(SqlAlchemyEventStore()).forum_events(session_id)


def _stage3_dialogue_seed(thinking_session, assignment) -> str:
    return ':'.join((
        str(getattr(thinking_session, 'id', '') or ''),
        str(getattr(thinking_session, 'student_id', '') or ''),
        str(getattr(assignment, 'id', '') or ''),
    ))


def _stage3_learner_name(thinking_session) -> str:
    student_id = str(getattr(thinking_session, 'student_id', '') or '').strip()
    user = User.query.filter_by(student_id=student_id).first() if student_id else None
    for value in (
        getattr(user, 'full_name', None),
        getattr(user, 'username', None),
        student_id,
    ):
        name = str(value or '').strip()
        if name:
            return name[:50]
    return '同学'


def _stage3_opening_concept(preset) -> str:
    getter = getattr(preset, 'get_key_steps', None)
    key_steps = getter() if callable(getter) else []
    if isinstance(key_steps, list):
        for item in key_steps:
            concept = str(item or '').strip()
            if concept:
                return concept[:80]
    return '题目的核心处理'


def _stage3_opening_payload(thinking_session, assignment, preset) -> dict:
    """Build wording only; speaking order and completion rules live elsewhere."""
    title = str(getattr(assignment, 'title', '') or '').strip() or '这道题'
    learner_name = _stage3_learner_name(thinking_session)
    concept = _stage3_opening_concept(preset)
    seed = _stage3_dialogue_seed(thinking_session, assignment)
    approach = str(getattr(thinking_session, 'proposed_approach', '') or '').strip()
    return {
        'teacher': sanitize_response(build_teacher_welcome(
            learner_name=learner_name,
            assignment_title=title,
            concept=concept,
            seed=seed,
        ))[:1200],
        'student': sanitize_response(build_student_initial_question(
            learner_name=learner_name,
            assignment_title=title,
            concept=concept,
            approach=approach,
            validation_only=_uses_adaptive_32_path(thinking_session),
            seed=seed,
        ))[:1200],
    }


def _stage3_initial_student_question(assignment, thinking_session=None, preset=None) -> str:
    """Let Xiaoming begin from the active learner path."""
    if thinking_session is None:
        return ''
    return _stage3_opening_payload(thinking_session, assignment, preset)['student']


def _ensure_stage3_initial_prompts(thinking_session, assignment, preset) -> bool:
    """Persist one Teacher welcome and one Xiaoming opening for a new forum."""
    if not _stage3_session_is_active(thinking_session):
        return False

    opening_payload = _stage3_opening_payload(thinking_session, assignment, preset)
    expected_by_role = {
        AgentRole.TEACHER_AGENT.value: opening_payload['teacher'],
        AgentRole.STUDENT_AGENT.value: opening_payload['student'],
    }

    existing_logs = ThinkingStageLog.query.filter_by(
        session_id=thinking_session.id,
        stage=3,
    ).all()
    added = False
    for log in existing_logs:
        metadata = log.get_metadata() or {}
        if (
            log.event_type == 'agent_message'
            and log.role in expected_by_role
            and bool(metadata.get('initial_prompt'))
            and log.content != expected_by_role[log.role]
        ):
            # These are system-authored openings, never learner content. Keep
            # restored sessions aligned with the current personalized wording.
            log.content = expected_by_role[log.role]
            added = True
    public_dialogue_logs = [
        log for log in existing_logs
        if log.event_type in {'agent_message', 'agent_user_message', 'chat'}
    ]
    if any(
        not bool((log.get_metadata() or {}).get('initial_prompt'))
        for log in public_dialogue_logs
    ):
        return added

    initial_roles = {
        log.role
        for log in public_dialogue_logs
        if bool((log.get_metadata() or {}).get('initial_prompt'))
    }
    openings = (
        (
            AgentRole.TEACHER_AGENT,
            opening_payload['teacher'],
            Stage3MessageKind.AGENT_MESSAGE,
        ),
        (
            AgentRole.STUDENT_AGENT,
            opening_payload['student'],
            Stage3MessageKind.STUDENT_PROBE,
        ),
    )
    for role, content, message_kind in openings:
        if role.value in initial_roles or not content:
            continue
        _log_event(
            thinking_session.id,
            3,
            'agent_message',
            role.value,
            content,
            metadata={
                'request_id': f'stage3-initial:{thinking_session.id}:{role.value}',
                'source_role': role.value,
                'target_role': Stage3Target.USER.value,
                'message_kind': message_kind.value,
                'visibility': 'public',
                'initial_prompt': True,
            },
        )
        added = True
    return added


def _stage3_target_role(data: dict, *, default_role: AgentRole | None = None, required: bool = False):
    value = str(data.get('target_role') or '').strip()
    if not value:
        if required or default_role is None:
            return None, 'TARGET_ROLE_REQUIRED'
        return default_role, None
    if value == Stage3Target.AUTO.value:
        return Stage3Target.AUTO, None
    try:
        return AgentRole(value), None
    except ValueError:
        return None, 'TARGET_ROLE_INVALID'


def _reply_to_event_id(data: dict):
    value = str(data.get('reply_to_event_id') or '').strip()
    return value or None


def _stage3_reply_event_exists(session_id: int, reply_to_event_id: str) -> bool:
    return any(
        str(item.get('event_id') or '') == str(reply_to_event_id)
        for item in _stage3_forum_history(session_id)
    )


def _stage3_forum_validation_error_response(error_code: str):
    messages = {
        'TARGET_ROLE_REQUIRED': '缺少目标对象',
        'TARGET_ROLE_INVALID': '目标对象无效',
        'REPLY_EVENT_NOT_FOUND': '回复目标不存在',
    }
    return jsonify({
        'error': messages.get(error_code, '请求无效'),
        'error_code': error_code,
    }), 400


def _stage3_runtime(data: dict, *, actor=current_user, defer_runtime=False):
    thinking_session = ThinkingSession.query.get(data.get('session_id'))
    if not actor or not thinking_session or thinking_session.student_id != actor.student_id:
        return None, None, 'SESSION_NOT_FOUND'
    if not _stage3_session_is_active(thinking_session):
        return thinking_session, None, 'STAGE3_NOT_ACTIVE'
    assignment = Assignment.query.get(thinking_session.assignment_id)
    if assignment and not can_access_assignment(assignment, actor):
        return thinking_session, None, 'ASSIGNMENT_NOT_ACCESSIBLE'
    preset = AssignmentThinkingPreset.query.filter_by(assignment_id=thinking_session.assignment_id).first()
    if not assignment:
        return thinking_session, None, 'STAGE3_UNAVAILABLE'
    preset = _review_preset(thinking_session, preset)
    if not preset:
        return thinking_session, None, 'PRESET_CHANGED'
    if defer_runtime:
        return thinking_session, None, None
    return thinking_session, build_feynman_runtime(thinking_session, assignment, preset), None


def _stage3_session_is_active(thinking_session) -> bool:
    if (
        getattr(thinking_session, 'current_stage', None) != 3
        or bool(getattr(thinking_session, 'stage3_completed', False))
        or getattr(thinking_session, 'status', None) != 'in_progress'
    ):
        return False
    return (
        _uses_adaptive_32_path(thinking_session)
        or bool(getattr(thinking_session, 'stage2_completed', False))
    )


def _stage2_session_is_active(thinking_session) -> bool:
    """Only an unfinished, in-progress Stage 2 session may accept Stage 2 work."""
    return (
        getattr(thinking_session, 'current_stage', None) == 2
        and not bool(getattr(thinking_session, 'stage2_completed', False))
        and getattr(thinking_session, 'status', None) == 'in_progress'
    )


def _stage1_session_is_active(thinking_session) -> bool:
    return (
        getattr(thinking_session, 'current_stage', None) == 1
        and getattr(thinking_session, 'status', None) == 'in_progress'
    )


def _voice_input_guard(session_id):
    """Allow speech input only for the active first learning stage.

    The browser UI hides speech controls later, but the server must also
    reject direct calls so Stage 2 and Stage 3 remain keyboard-only.
    """

    normalized_id = _safe_int(session_id)
    if normalized_id <= 0:
        return None, (jsonify({
            'error': '缺少有效学习会话',
            'error_code': 'SESSION_REQUIRED',
        }), 400)
    thinking_session = db.session.get(ThinkingSession, normalized_id)
    if not thinking_session or thinking_session.student_id != current_user.student_id:
        return None, (jsonify({
            'error': '会话不存在',
            'error_code': 'SESSION_NOT_FOUND',
        }), 403)
    assignment = db.session.get(Assignment, thinking_session.assignment_id)
    if not assignment or not can_access_assignment(assignment, current_user):
        return None, (jsonify({
            'error': '无权访问该作业',
            'error_code': 'ASSIGNMENT_NOT_ACCESSIBLE',
        }), 403)
    if not _stage1_session_is_active(thinking_session):
        return None, (jsonify({
            'error': '第二、第三阶段仅支持键盘手打，语音输入已禁用',
            'error_code': 'HAND_TYPED_INPUT_REQUIRED',
        }), 409)
    return thinking_session, None


def _quiz_version(preset):
    return content_version(preset_snapshot(preset)) if preset else None


def _adaptive_selection(ts):
    return ts.logs.filter_by(event_type='learning_path_selected').order_by(
        ThinkingStageLog.id.desc()
    ).first()


def _review_preset(ts, current):
    """Rebuild a transient, read-only preset from the last successful verification."""
    if ts.stage2_completed:
        passed = ts.logs.filter_by(stage=2, event_type="stage_pass").order_by(
            ThinkingStageLog.id.desc()
        ).first()
    elif _uses_adaptive_32_path(ts):
        # Reference learners discuss the exercise BEFORE submitting the quiz.
        passed = _adaptive_selection(ts)
    else:
        return current
    metadata = passed.get_metadata() if passed else {}
    snapshot = metadata.get("review_preset")
    if isinstance(snapshot, dict):
        if content_version(snapshot) != metadata.get("quiz_version"):
            return None
        return AssignmentThinkingPreset(
            assignment_id=ts.assignment_id, status="ready",
            reference_code=snapshot["reference_code"],
            key_steps=json.dumps(snapshot["key_steps"], ensure_ascii=False),
            quiz_steps=json.dumps(snapshot["quiz_steps"], ensure_ascii=False),
            difficulty_config=json.dumps(snapshot["difficulty_config"], ensure_ascii=False),
            algorithm_summary=snapshot["algorithm_summary"],
        )
    # Legacy sessions can use the live preset only if it predates the review.
    if metadata.get("quiz_version") or not current or not current.updated_at:
        return None
    cutoff = passed.created_at if passed else ts.started_at
    return current if cutoff and current.updated_at <= cutoff else None


def _restore_quiz_answers(ts, preset):
    if not ts.stage2_block_order:
        return None
    log = ts.logs.filter(ThinkingStageLog.stage == 2, ThinkingStageLog.event_type.in_(
        ("verify_attempt", "verification_unavailable")
    )).order_by(ThinkingStageLog.id.desc()).first()
    if not log:
        return None
    metadata = log.get_metadata()
    answers = metadata.get("answers")
    if not isinstance(answers, dict):
        return None
    fingerprints = metadata.get("quiz_items") or {}
    same_version = metadata.get("quiz_version") == _quiz_version(preset)
    if not metadata.get("quiz_version"):
        same_version = bool(preset.updated_at and preset.updated_at <= log.created_at)
    restored = {}
    for step in available_quiz(preset):
        key = str(step["step_id"])
        if not same_version and fingerprints.get(key) != content_version(step):
            continue
        answer = answers.get(key)
        if isinstance(answer, str) and (step["type"] != "choice" or answer in step["options"]):
            restored[key] = answer
    return restored


def _locked_preset(assignment_id):
    # A streamed response may run after Flask has removed the view's ORM session.
    return (AssignmentThinkingPreset.query.filter_by(assignment_id=assignment_id)
            .populate_existing().with_for_update().first())


def _check_current_quiz(session_id, version):
    session = lock_guided_session(session_id)
    if not _stage2_session_is_active(session):
        db.session.rollback()
        return None, None, 'STAGE2_NOT_ACTIVE'
    if _uses_adaptive_32_path(session):
        preset = _review_preset(session, session.assignment.thinking_preset)
    else:
        preset = _locked_preset(session.assignment_id)
    if not preset or version != _quiz_version(preset) or preset.status != 'ready':
        db.session.rollback()
        return None, None, 'QUIZ_CHANGED'
    return session, preset, None


def _replayed_description(ts, request_id, version, description, *, lock=False):
    if not request_id:
        return None
    rows = ts.logs.filter_by(stage=1, event_type="description_submit").filter(
        ThinkingStageLog.metadata_json.contains(json.dumps(request_id), autoescape=True)
    ).order_by(ThinkingStageLog.id.desc())
    if lock:
        rows = rows.with_for_update()
    for row in rows:
        meta = row.get_metadata()
        if meta.get("request_id") != request_id:
            continue
        if row.content != description or meta.get("quiz_version") != version:
            return {"success": False, "error_code": "REQUEST_CONFLICT", "feedback": "题目或回答已变化，请重新提交。"}
        return {"success": True, "score": meta["score"], "feedback": meta["feedback"],
                "passed": meta["score"] >= 50}
    return None


def _replayed_quiz_result(ts, request_id, version, answers, *, lock=False):
    """A lost response must not count the same incorrect attempt twice."""
    if not request_id:
        return None
    rows = ts.logs.filter_by(stage=2, event_type='verify_attempt').filter(
        ThinkingStageLog.metadata_json.contains(json.dumps(request_id), autoescape=True)
    ).order_by(ThinkingStageLog.id.desc())
    if lock:
        rows = rows.with_for_update()
    for row in rows:
        meta = row.get_metadata()
        if meta.get('request_id') != request_id:
            continue
        if meta.get('answers') != answers or meta.get('quiz_version') != version:
            return {'success': False, 'error_code': 'REQUEST_CONFLICT',
                    'feedback': '题目或答案已变化，请重新提交。'}
        if meta.get('passed'):
            return {'success': False, 'error_code': 'STAGE2_NOT_ACTIVE', 'feedback': '请同步学习进度'}
        wrong = meta['wrong_steps']
        return {
            'success': True, 'passed': False, 'wrong_steps': wrong,
            'feedback_details': meta['wrong_step_explanations'],
            'feedback': f'还有 {len(wrong)} 道步骤的答案不正确，请根据提示进行调整。',
            'current_stage': ts.current_stage, 'session_completed': False,
            'stage3': None, 'session_lifecycle': session_lifecycle_payload(ts),
            **_learning_path_payload(ts),
        }
    return None


def _stage2_runtime_error_response(error_code: str):
    if error_code == 'QUIZ_CHANGED':
        return jsonify({'error': '题目已更新，请重新核对答案', 'error_code': error_code}), 409
    if error_code == 'INVALID_PAYLOAD':
        return jsonify({'error': '请求数据格式不正确', 'error_code': error_code}), 400
    if error_code == 'SESSION_NOT_FOUND':
        return jsonify({'error': '会话不存在', 'error_code': error_code}), 403
    if error_code == 'ASSIGNMENT_NOT_ACCESSIBLE':
        return jsonify({'error': '无权访问该作业', 'error_code': error_code}), 403
    if error_code == 'STAGE2_NOT_ACTIVE':
        return jsonify({'error': '当前会话尚不可进行阶段2', 'error_code': error_code}), 409
    if error_code == 'DIRECT_CODE_SUBMISSION_REQUIRED':
        return jsonify({
            'error': '当前路线需要在代码编辑器中提交完整程序',
            'error_code': error_code,
        }), 409
    return jsonify({'error': '阶段2题目数据尚未准备好', 'error_code': error_code}), 503


def _stage3_runtime_error_response(error_code: str):
    if error_code == 'SESSION_NOT_FOUND':
        return jsonify({'error': '会话不存在', 'error_code': error_code}), 403
    if error_code == 'ASSIGNMENT_NOT_ACCESSIBLE':
        return jsonify({'error': '无权访问该作业', 'error_code': error_code}), 403
    if error_code == 'PRESET_CHANGED':
        return jsonify({'error': '无法确认原复盘版本，请重新开始学习或联系教师', 'error_code': error_code}), 409
    if error_code == 'STAGE3_NOT_ACTIVE':
        return jsonify({'error': '当前会话尚不可进行阶段3', 'error_code': error_code}), 409
    return jsonify({'error': '学习数据尚未准备好', 'error_code': error_code}), 503


def _stage3_completion_is_verified(thinking_session) -> bool:
    if (
        not bool(getattr(thinking_session, 'stage2_completed', False))
        or not bool(getattr(thinking_session, 'stage3_completed', False))
        or getattr(thinking_session, 'status', None) != 'completed'
    ):
        return False
    expected_stage = 2 if _uses_adaptive_32_path(thinking_session) else 3
    if getattr(thinking_session, 'current_stage', None) != expected_stage:
        return False
    stage_pass_logs = ThinkingStageLog.query.filter_by(
        session_id=thinking_session.id,
        stage=3,
        event_type='stage_pass',
    ).order_by(ThinkingStageLog.created_at.asc(), ThinkingStageLog.id.asc()).all()
    return any((log.get_metadata() or {}).get('validated') is True for log in stage_pass_logs)


def _stage3_request_result(session_id: int, request_id: str):
    return MemoryStore(SqlAlchemyEventStore()).find_request_result(session_id, request_id)


def _stage3_student_message_guard(
    session_id: int,
    message: str,
    request_id: str,
    *,
    reply_to_event_id: str | None = None,
):
    completed = _stage3_request_result(session_id, request_id)
    if completed is not None:
        return completed
    cleaned_current = "".join(message.split())
    if len(cleaned_current) < 5:
        return {
            'success': True,
            'response': '呃，你说的这也太简短了（需要5字以上），我感觉完全听不明白。能稍微详细一点解释吗？',
            'ready_for_code': False,
        }
    if reply_to_event_id:
        # A forum reply is already scoped to one concrete agent event. The
        # legacy global fuzzy comparison would mistake a new, related answer
        # for a duplicate simply because both mention the same concept.
        return None
    import difflib

    history_logs = ThinkingStageLog.query.filter_by(session_id=session_id, stage=3).all()
    runtime_roles = _runtime_role_by_request(history_logs)
    for log in history_logs:
        if log.role != 'student':
            continue
        meta = log.get_metadata() or {}
        if meta.get('request_id') == request_id:
            continue
        is_runtime_student_message = (
            log.event_type == 'agent_user_message' and
            runtime_roles.get(str(meta.get('request_id') or '')) == 'student_agent'
        )
        is_legacy_student_message = log.event_type == 'chat' and meta.get('panel') == 'student_agent'
        if not (is_runtime_student_message or is_legacy_student_message):
            continue
        if difflib.SequenceMatcher(None, "".join(log.content.split()).lower(), cleaned_current.lower()).ratio() > 0.8:
            return {
                'success': True,
                'response': '咦，这句话你刚才已经解释过一遍了呀！能不能换个思路，或者用别的话跟我说一下？',
                'ready_for_code': False,
            }
    return None


def _stage3_forum_payload(
    primary_payload: dict,
    interventions: list | None = None,
    *,
    user_goal: dict | None = None,
    forum_state: dict | None = None,
):
    payload = {
        'primary': dict(primary_payload),
        'interventions': list(interventions or []),
    }
    if user_goal is not None:
        payload['user_goal'] = dict(user_goal)
    if forum_state is not None:
        payload['forum_state'] = dict(forum_state)
    return payload


def _stage3_legacy_event_metadata(target_role: AgentRole):
    return {
        'source_role': Stage3Target.USER.value,
        'target_role': target_role.value,
        'message_kind': Stage3MessageKind.USER_MESSAGE.value,
        'visibility': 'public',
    }


def _run_stage3_legacy_turn(ts, runtime, message, request_id, target_role: AgentRole):
    if target_role is AgentRole.STUDENT_AGENT:
        guarded = _stage3_student_message_guard(
            ts.id,
            message,
            request_id,
        )
        if guarded is not None:
            return guarded.to_public_dict() if hasattr(guarded, 'to_public_dict') else guarded

    result = runtime.handle_chat(
        target_role,
        message,
        request_id=request_id,
        event_metadata=_stage3_legacy_event_metadata(target_role),
    )
    return result.to_public_dict()


def _run_stage3_forum_turn(ts, runtime, message, request_id, target_role, reply_to_event_id):
    orchestrator = Stage3Orchestrator(runtime)
    try:
        result = orchestrator.handle_user_message(
            message,
            target_role=target_role,
            request_id=request_id,
            reply_to_event_id=reply_to_event_id,
        )
    except ValueError:
        return _stage3_forum_validation_error_response('REPLY_EVENT_NOT_FOUND')
    _annotate_stage3_engagement(
        ts.id,
        request_id,
        message,
        routing=getattr(result, 'routing', None),
    )
    _maybe_complete_stage3_from_engagement(ts, request_id)
    # Agent events use short transactions of their own.  Commit the
    # server-owned engagement assessment at the forum-turn boundary even when
    # this message does not complete Stage 3.
    db.session.commit()
    payload = result.to_public_dict()
    payload['user_goal'] = _stage3_user_goal(ts.id)
    payload['forum_state'] = _stage3_forum_state(ts.id)
    payload['session_lifecycle'] = session_lifecycle_payload(ts)
    payload.update(_learning_path_payload(ts))
    return payload


@chat_time_budget(90)
def _record_stage3_reply(turn_id, work):
    try:
        payload = work()
        if not isinstance(payload, dict):
            _complete_guided_turn(turn_id, status='failed')
            return payload
        primary = payload.get('primary')
        if not isinstance(primary, dict):
            primary = payload
        reply = primary.get('response') or primary.get('feedback') or primary.get('message')
        _complete_guided_turn(
            turn_id, reply if isinstance(reply, str) else None,
            'failed' if primary.get('success') is False else 'completed',
        )
        return payload
    except Exception:
        db.session.rollback()
        _capture_guided_error(turn_id)
        raise


def _streamed_stage3_reply(turn_id, data, work):
    # The runtime owns ORM objects. Build it in the stream's session after
    # the turn has been committed and recheck access before calling the model.
    def run():
        turn = db.session.get(AIChatTurn, turn_id)
        actor = db.session.get(User, turn.student_id) if turn else None
        ts, runtime, error = _stage3_runtime(data, actor=actor)
        if error:
            raise LearningCaptureConflict(error)
        return work(ts, runtime)

    return _record_stage3_reply(turn_id, run)


def _stage3_capture_conflict():
    db.session.rollback()
    return jsonify({'error': '做题轮次或请求已更新，请刷新页面', 'error_code': 'LEARNING_ATTEMPT_CONFLICT'}), 409


def _dispatch_stage3_chat(target_role=None):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求数据格式不正确'}), 400
    start_message = {
        None: '论坛Agent正在协同分析...',
        AgentRole.TEACHER_AGENT: '老师Agent正在整理回复...',
        AgentRole.STUDENT_AGENT: '小明Agent正在思考追问...',
    }[target_role]
    message = _extract_stage3_message(data)
    if not message:
        return _stage3_validation_response((jsonify({'error': '缺少消息'}), 400), start_message)
    ts, runtime, error_code = _stage3_runtime(data, defer_runtime=wants_sse())
    if error_code:
        return _stage3_validation_response(_stage3_runtime_error_response(error_code), start_message)
    request_id = _request_id(data)

    if target_role is None:
        target_role, target_error = _stage3_target_role(data, required=True)
        if target_error:
            return _stage3_validation_response(
                _stage3_forum_validation_error_response(target_error), start_message,
            )
        reply_to_event_id = _reply_to_event_id(data)
        if reply_to_event_id and not _stage3_reply_event_exists(ts.id, reply_to_event_id):
            return _stage3_validation_response(
                _stage3_forum_validation_error_response('REPLY_EVENT_NOT_FOUND'), start_message,
            )
        channel = 'feynman_forum'

        def work(ts, runtime):
            return _run_stage3_forum_turn(ts, runtime, message, request_id, target_role, reply_to_event_id)
    else:
        channel = 'feynman_teacher' if target_role is AgentRole.TEACHER_AGENT else 'feynman_student'
        reply_to_event_id = None

        def work(ts, runtime):
            return _run_stage3_legacy_turn(ts, runtime, message, request_id, target_role)

    turn, created = _start_guided_turn(
        ts, request_id, channel=channel, question=message, stage=3,
        context={'target_role': target_role.value, 'reply_to_event_id': reply_to_event_id},
    )
    if not created and turn.status == 'generating':
        return jsonify({'error': '对话仍在处理中，请稍后重试'}), 409
    turn_id = turn.id
    if wants_sse():
        return _stage3_stream_response(
            lambda: _unwrap_stage3_error(_streamed_stage3_reply(turn_id, data, work)),
            start_message, turn_id=turn_id,
        )
    payload = _record_stage3_reply(turn_id, lambda: work(ts, runtime))
    return payload if isinstance(payload, tuple) else jsonify(payload)


def _stable_event_order(logs):
    return sorted(
        logs,
        key=lambda log: (
            getattr(log, 'created_at', None) or dt.min,
            getattr(log, 'id', None) or 0,
        ),
    )


def _runtime_role_by_request(logs):
    roles = {}
    for log in logs:
        if log.event_type != 'agent_message' or log.role not in ('teacher_agent', 'student_agent'):
            continue
        request_id = (log.get_metadata() or {}).get('request_id')
        if request_id:
            roles[str(request_id)] = log.role
    return roles


def _public_code_review(log):
    metadata = log.get_metadata() or {}
    result_payload = metadata.get('agent_result') or {}
    public_content = metadata.get('public_content') or (
        result_payload.get('public_content') if isinstance(result_payload, dict) else {}
    ) or {}
    if not isinstance(public_content, dict):
        return None
    tool_call = metadata.get('tool_call') or {}
    generated_by_tool = log.event_type == 'tool_result' and (
        not tool_call or (isinstance(tool_call, dict) and tool_call.get('name') == 'generate_buggy_attempt')
    )
    generated_by_result = log.event_type == 'agent_message' and log.role == 'student_agent'
    buggy_code = public_content.get('buggy_code')
    if not (generated_by_tool or generated_by_result) or not isinstance(buggy_code, str):
        return None
    return {
        'request_id': str(metadata.get('request_id') or ''),
        'buggy_code': buggy_code,
        'message': str(public_content.get('message') or log.content or ''),
    }


def _stage3_default_coverage_summary():
    return {
        'coverage_score': 0.0,
        'ready_for_code': False,
        'unresolved_concepts': [],
        'concept_coverage': [],
    }


def _stage3_safe_coverage_summary(session_id: int):
    snapshot = MemoryStore(SqlAlchemyEventStore()).load(session_id)
    raw_coverage = snapshot.state.concept_coverage if isinstance(snapshot.state.concept_coverage, list) else []
    concept_coverage = []
    for item in raw_coverage:
        if not isinstance(item, dict):
            continue
        concept = str(item.get('concept') or '').strip()
        status = str(item.get('status') or '').strip()
        if not concept or not status:
            continue
        raw_dimensions = item.get('used_dimensions')
        if not isinstance(raw_dimensions, (list, tuple)):
            raw_dimensions = item.get('asked_dimensions')
        if not isinstance(raw_dimensions, (list, tuple)):
            raw_dimensions = []
        concept_coverage.append({
            'concept': concept,
            'status': status,
            'asked_dimensions': [
                value.strip()
                for value in raw_dimensions
                if isinstance(value, str) and value.strip()
            ],
            'accepted_evidence_count': _safe_int(item.get('accepted_evidence_count')),
            'attempts': _safe_int(item.get('attempts')),
        })
    coverage_score = _safe_float(snapshot.state.coverage_score)
    raw_unresolved = snapshot.state.unresolved_concepts
    if not isinstance(raw_unresolved, (list, tuple)):
        raw_unresolved = []
    unresolved = [
        value.strip()
        for value in raw_unresolved
        if isinstance(value, str) and value.strip()
    ]
    summary = {
        'coverage_score': coverage_score,
        'ready_for_code': bool(snapshot.state.ready_for_code),
        'unresolved_concepts': unresolved,
        'concept_coverage': concept_coverage,
    }
    intent = _safe_stage3_probe_target(snapshot.state.student_probe_intent)
    if intent is not None:
        summary['student_probe_intent'] = intent
    return summary, snapshot.state.pending_probe


def _safe_stage3_probe_target(value):
    if not isinstance(value, dict):
        return None
    concept = str(value.get('concept') or '').strip()
    dimension = str(value.get('dimension') or '').strip()
    if not concept or not dimension:
        return None
    return {'concept': concept, 'dimension': dimension}


def _stage3_forum_state(session_id: int):
    coverage_summary, pending_probe = _stage3_safe_coverage_summary(session_id)
    pending_target = _safe_stage3_probe_target(pending_probe)
    intent_target = _safe_stage3_probe_target(coverage_summary.get('student_probe_intent'))
    reply_to_event_id = None
    # Xiaoming is the primary teaching target.  The Teacher remains available
    # in its independent panel only when the learner actively asks for help.
    target_role = AgentRole.STUDENT_AGENT.value
    student_target = pending_target or intent_target
    if isinstance(student_target, dict) and student_target:
        target_role = AgentRole.STUDENT_AGENT.value
        if pending_target:
            for event in reversed(_stage3_forum_history(session_id)):
                if (
                    event.get('source_role') == AgentRole.STUDENT_AGENT.value
                    and event.get('message_kind') == Stage3MessageKind.STUDENT_PROBE.value
                ):
                    event_id = event.get('event_id')
                    reply_to_event_id = str(event_id) if event_id else None
                    break
    return {
        'target_role': target_role,
        'reply_to_event_id': reply_to_event_id,
        'coverage_summary': coverage_summary,
    }


def _stage3_user_message_logs(session_id: int):
    return ThinkingStageLog.query.filter_by(
        session_id=session_id,
        stage=3,
        event_type='agent_user_message',
        role='student',
    ).order_by(
        ThinkingStageLog.created_at.asc(),
        ThinkingStageLog.id.asc(),
    ).all()


def _annotate_stage3_engagement(
    session_id: int,
    request_id: str,
    message: str,
    routing=None,
):
    """Persist the server's bounded validity decision on the current turn."""
    logs = _stage3_user_message_logs(session_id)
    current_log = next((
        log
        for log in logs
        if str((log.get_metadata() or {}).get('request_id') or '') == str(request_id)
    ), None)
    if current_log is None:
        return None

    metadata = current_log.get_metadata() or {}
    stored = metadata.get('engagement_assessment')
    if (
        isinstance(stored, dict)
        and stored.get('source') == ASSESSMENT_SOURCE
        and stored.get('version') == ASSESSMENT_VERSION
        and isinstance(stored.get('valid_message'), bool)
        and isinstance(stored.get('valid_question'), bool)
    ):
        return EngagementAssessment(
            valid_message=stored['valid_message'],
            valid_question=stored['valid_question'],
            reason=str(stored.get('reason') or 'stored'),
            intent=str(stored.get('intent') or ''),
        )

    previous_messages = []
    for log in logs:
        if log.id == current_log.id:
            break
        if log.content:
            previous_messages.append(log.content)

    # Only the persisted event and messages that precede it are evidence for
    # a missing assessment.  Replay payloads and later messages cannot alter
    # an earlier validity decision.
    assessment = assess_stage3_message(
        str(current_log.content or ''),
        previous_messages=previous_messages,
        task_context=_stage3_engagement_task_context(session_id),
    )
    metadata['engagement_assessment'] = assessment.to_metadata()
    current_log.metadata_json = json.dumps(metadata, ensure_ascii=False)
    db.session.flush()
    return assessment


def _stage3_engagement_summary(session_id: int):
    events = [
        {
            'id': log.id,
            'content': log.content,
            'created_at': log.created_at,
            'metadata': log.get_metadata() or {},
        }
        for log in _stage3_user_message_logs(session_id)
    ]
    return summarize_stage3_engagement(
        events,
        task_context=_stage3_engagement_task_context(session_id),
    )


def _stage3_engagement_task_context(session_id: int):
    """Return bounded, server-owned assignment terms used for relevance."""
    thinking_session = db.session.get(ThinkingSession, session_id)
    if not thinking_session:
        return []
    assignment = db.session.get(Assignment, thinking_session.assignment_id)
    preset = _review_preset(thinking_session, assignment.thinking_preset if assignment else None)
    values = [getattr(assignment, 'title', '')]
    key_steps = preset.get_key_steps() if preset else []
    if isinstance(key_steps, list):
        values.extend(key_steps[:20])
    return [
        str(value).strip()[:32]
        for value in values
        if isinstance(value, str) and str(value).strip()
    ]


def _attach_review_version(ts, preset):
    passed = ts.logs.filter_by(stage=3, event_type='stage_pass').order_by(
        ThinkingStageLog.id.desc()
    ).first()
    if passed and passed.get_metadata().get('validated') is True:
        metadata = passed.get_metadata()
        metadata['quiz_version'] = _quiz_version(preset)
        passed.metadata_json = json.dumps(metadata, ensure_ascii=False)


def _stage3_completion_event(session_id: int):
    logs = ThinkingStageLog.query.filter_by(
        session_id=session_id,
        stage=3,
        event_type='stage_pass',
    ).order_by(
        ThinkingStageLog.created_at.desc(),
        ThinkingStageLog.id.desc(),
    ).all()
    for log in logs:
        metadata = log.get_metadata() or {}
        if metadata.get('validated') is True:
            return metadata
    return {}


def _maybe_complete_stage3_from_engagement(thinking_session, request_id: str):
    """Complete Stage 3 when any server-owned learning threshold is met."""
    locked_session = lock_guided_session(thinking_session.id)
    if locked_session is None:
        return summarize_stage3_engagement([])
    thinking_session = locked_session
    engagement = _stage3_engagement_summary(thinking_session.id)
    coverage_summary, _ = _stage3_safe_coverage_summary(thinking_session.id)
    covered_concepts = sum(
        1
        for item in coverage_summary.get('concept_coverage', [])
        if isinstance(item, dict) and item.get('status') == 'covered'
    )

    completion_reasons = []
    if covered_concepts >= 3:
        completion_reasons.append('knowledge_coverage')
    if engagement.get('questions_complete') is True:
        completion_reasons.append('effective_questions')
    if engagement.get('active_conversation_complete') is True:
        completion_reasons.append('active_conversation')

    completion_event = _stage3_completion_event(thinking_session.id)
    if completion_reasons and _stage3_session_is_active(thinking_session):
        completed_at = dt.utcnow()
        adaptive_path = _uses_adaptive_32_path(thinking_session)
        if not completion_event:
            _log_event(
                thinking_session.id,
                3,
                'stage_pass',
                'system',
                '已达到阶段三学习互动完成条件。',
                metadata={
                    'request_id': request_id,
                    'source': 'engagement_completion',
                    'validated': True,
                    'quiz_version': _quiz_version(_review_preset(
                        thinking_session, thinking_session.assignment.thinking_preset
                    )),
                    'completion_reasons': completion_reasons,
                    'covered_concepts': covered_concepts,
                    'effective_question_count': engagement.get('effective_question_count', 0),
                    'active_message_count': engagement.get('active_message_count', 0),
                    'active_seconds': engagement.get('active_seconds', 0),
                    'learning_path': _learning_path(thinking_session),
                    'next_stage': 2 if adaptive_path else None,
                },
            )
        close_guided_intervals(thinking_session)
        thinking_session.stage3_completed = True
        if adaptive_path:
            # “有思路”路线只在此确认思路可实现，随后回到阶段2完成程序构建。
            thinking_session.current_stage = 2
            thinking_session.status = 'in_progress'
            thinking_session.completed_at = None
        else:
            thinking_session.status = 'completed'
            thinking_session.completed_at = thinking_session.completed_at or completed_at
            if thinking_session.started_at:
                elapsed = max(0, int((completed_at - thinking_session.started_at).total_seconds()))
                thinking_session.total_time_seconds = max(
                    int(thinking_session.total_time_seconds or 0),
                    elapsed,
                )
            if has_request_context():
                _record_demo_guided_submission(thinking_session)
        db.session.commit()
        completion_event = _stage3_completion_event(thinking_session.id)

    engagement['completion_reasons'] = list(
        completion_event.get('completion_reasons') or completion_reasons
    )
    engagement['covered_concepts'] = covered_concepts
    return engagement


def _stage3_user_goal(session_id: int, preset=None):
    """Return a safe, finite learning goal for the Stage 3 UI."""
    thinking_session = ThinkingSession.query.get(session_id)
    if not thinking_session:
        return build_stage3_user_goal(
            key_concepts=[],
            coverage_summary=_stage3_default_coverage_summary(),
        )
    active_preset = preset or _review_preset(thinking_session, thinking_session.assignment.thinking_preset)
    getter = getattr(active_preset, 'get_key_steps', None)
    key_concepts = getter() if callable(getter) else getattr(active_preset, 'key_steps', [])
    if not isinstance(key_concepts, list):
        key_concepts = []
    difficulty_getter = getattr(active_preset, 'get_difficulty_config', None)
    difficulty = difficulty_getter() if callable(difficulty_getter) else getattr(
        active_preset, 'difficulty_config', {}
    )
    try:
        coverage_config = load_coverage_config(difficulty, key_concepts)
        min_coverage = coverage_config.min_coverage
    except ValueError:
        min_coverage = 0.8

    snapshot = MemoryStore(SqlAlchemyEventStore()).load(session_id)
    coverage_summary, pending_probe = _stage3_safe_coverage_summary(session_id)
    if isinstance(pending_probe, dict):
        concept = str(pending_probe.get('concept') or '').strip()
        dimension = str(pending_probe.get('dimension') or '').strip()
        if concept and dimension:
            coverage_summary['pending_probe'] = {
                'concept': concept,
                'dimension': dimension,
            }
    engagement_summary = _stage3_engagement_summary(session_id)
    completion_event = _stage3_completion_event(session_id)
    engagement_summary['completion_reasons'] = list(
        completion_event.get('completion_reasons') or []
    )
    goal = build_stage3_user_goal(
        key_concepts=key_concepts,
        coverage_summary=coverage_summary,
        phase=snapshot.state.phase,
        state_status=snapshot.state.status,
        session_status=(
            'completed'
            if bool(getattr(thinking_session, 'stage3_completed', False))
            else getattr(thinking_session, 'status', 'in_progress')
        ),
        code_review_status=snapshot.state.code_review_status,
        min_coverage=min_coverage,
        engagement_summary=engagement_summary,
    )
    computed_progress = max(0, min(100, _safe_int(goal.get('progress_percent'))))
    saved_progress = max(
        0,
        min(100, _safe_int(getattr(thinking_session, 'stage3_progress_high_water', 0))),
    )
    highest_progress = max(computed_progress, saved_progress)
    if highest_progress > saved_progress:
        thinking_session.stage3_progress_high_water = highest_progress
        db.session.flush()
    goal['progress_percent'] = highest_progress
    if _uses_adaptive_32_path(thinking_session):
        goal['title'] = '验证所选思路能否编程实现'
        goal['description'] = (
            '围绕核心步骤、正确性和边界情况完成问答；验证通过后进入阶段二编程交卷。'
        )
        if goal.get('status') == 'complete':
            goal['next_action'] = '思路已经通过问答验证，下一步进入阶段二完成程序构建与校验。'
        for step in goal.get('steps', []):
            if isinstance(step, dict) and step.get('id') == 'complete':
                step['label'] = '确认所选思路可以编程实现'
    return goal


def _stage3_payload_with_goal(payload, thinking_session, runtime=None):
    del runtime  # The route-owned goal also applies the persisted high-water mark.
    result = dict(payload or {})
    result['user_goal'] = _stage3_user_goal(thinking_session.id)
    result['session_lifecycle'] = session_lifecycle_payload(thinking_session)
    result.update(_learning_path_payload(thinking_session))
    return result


def _request_is_local() -> bool:
    remote_addr = str(request.remote_addr or '').strip()
    if not remote_addr:
        return False
    try:
        return ipaddress.ip_address(remote_addr).is_loopback
    except ValueError:
        return False


def _safe_int(value, default: int = 0) -> int:
    try:
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value, default: float = 0.0):
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _stage3_trace_target_role(log):
    metadata = log.get_metadata() or {}
    value = str(metadata.get('target_role') or '').strip()
    if value:
        return value
    panel = str(metadata.get('panel') or '').strip()
    if panel in {AgentRole.TEACHER_AGENT.value, AgentRole.STUDENT_AGENT.value}:
        return panel
    if log.event_type == 'agent_message':
        return Stage3Target.USER.value
    return None


def _stage3_trace_tool_name(metadata: dict):
    tool_call = metadata.get('tool_call')
    if not isinstance(tool_call, dict):
        return None
    value = str(tool_call.get('name') or '').strip()
    return value or None


def _stage3_trace_coverage_score(metadata: dict):
    state_patch = metadata.get('state_patch')
    if isinstance(state_patch, dict) and isinstance(state_patch.get('coverage_score'), (int, float)):
        return _safe_float(state_patch['coverage_score'], None)
    state = metadata.get('state')
    if isinstance(state, dict) and isinstance(state.get('coverage_score'), (int, float)):
        return _safe_float(state['coverage_score'], None)
    return None


def _stage3_trace_entries(session_id: int):
    logs = ThinkingStageLog.query.filter_by(
        session_id=session_id,
        stage=3,
    ).order_by(
        ThinkingStageLog.created_at.asc(),
        ThinkingStageLog.id.asc(),
    ).all()
    trace = []
    for log in _stable_event_order(logs):
        metadata = log.get_metadata() or {}
        input_kind = str(metadata.get('input_kind') or '').strip() or None
        ui_action = str(metadata.get('ui_action') or '').strip() or None
        trace.append({
            'event_type': str(log.event_type or ''),
            'role': str(log.role or ''),
            'target_role': _stage3_trace_target_role(log),
            'input_kind': input_kind,
            'tool_name': _stage3_trace_tool_name(metadata),
            'coverage_score': _stage3_trace_coverage_score(metadata),
            'ui_action': ui_action,
        })
    return trace


def _demo_guided_assignment(assignment_id):
    """Return the current temporary guided assignment, if this is a demo request."""
    run_id = current_demo_run_id()
    if not run_id or not getattr(current_user, 'is_demo', False):
        return None
    assignment = Assignment.query.get(assignment_id)
    if assignment and is_demo_guided_assignment(assignment):
        return assignment
    return None


def _check_and_trigger_stale_preset(preset, assignment_id):
    """
    检查演示预设是否需要在临时库中恢复。

    普通学生的 GET 请求不能改变预设状态，也不能投递 AI 后台任务；正式
    预设由教师明确生成/重试入口负责维护。
    """
    # 演示作业的预设完全属于当前临时库。无论之前的后台任务把它标成
    # failed、generating 还是缺少字段，都在当前临时库内恢复固定教学数据，
    # 不向正式任务队列投递任何任务。
    demo_assignment = _demo_guided_assignment(assignment_id)
    if demo_assignment:
        if student_status(preset) != 'ready':
            repaired = ensure_demo_guided_preset(demo_assignment)
            if repaired:
                db.session.commit()
                return repaired
        return preset

    return preset


def _record_demo_guided_submission(thinking_session):
    """Create one idempotent 0–100 submission when a demo run is completed."""
    run_id = current_demo_run_id()
    if (
        not run_id
        or not getattr(current_user, 'is_demo', False)
        or not is_active_demo_run(run_id)
    ):
        return None

    assignment = Assignment.query.get(thinking_session.assignment_id)
    if not is_demo_guided_assignment(assignment):
        return None

    marker = f'/* codesense-demo-guided-session:{thinking_session.id} */'
    submission = Submission.query.filter(
        Submission.student_id == current_user.student_id,
        Submission.assignment_id == assignment.id,
        Submission.code.like(f'{marker}%'),
    ).first()
    if submission and submission.status == 'evaluated':
        return submission
    if not submission:
        submission = Submission(
            student_id=current_user.student_id,
            assignment_id=assignment.id,
            code=marker,
            language='c',
        )
        db.session.add(submission)

    # 阶段一已经是百分制，示范提交也直接使用同一评分约定。
    stage1_score = float(thinking_session.stage1_score or 80)
    score = max(0, min(100, int(round(stage1_score))))
    preset = AssignmentThinkingPreset.query.filter_by(
        assignment_id=assignment.id,
    ).first()
    preset = _review_preset(thinking_session, preset)
    reference_code = preset.reference_code if preset else ''
    submission.code = f'{marker}\n{reference_code or "int main(void) { return 0; }"}'
    submission.score = score
    submission.status = 'evaluated'
    submission.feedback = '已完成三阶段引导式学习，提交记录用于展示学习闭环。'
    submission.ai_feedback = json.dumps({
        'overall_score': score,
        'algorithm_score': score,
        'style_score': score,
        'functionality_score': score,
        'efficiency_score': max(0, score - 20),
        'readability_score': score,
        'source': 'guided_demo_completion',
    }, ensure_ascii=False)
    submission.sandbox_status = 'passed'
    submission.sandbox_passed = 3
    submission.sandbox_total = 3
    submission.sandbox_detail = json.dumps({
        'source': 'guided_demo_completion',
        'cases': [
            {'index': 1, 'status': 'passed'},
            {'index': 2, 'status': 'passed'},
            {'index': 3, 'status': 'passed'},
        ],
    }, ensure_ascii=False)
    submission.submitted_at = thinking_session.completed_at or dt.utcnow()
    db.session.flush()

    evaluated_scores = [
        row.score for row in Submission.query.filter_by(
            assignment_id=assignment.id,
            status='evaluated',
        ).all() if row.score is not None
    ]
    assignment.count = len(evaluated_scores)
    assignment.total_score = sum(evaluated_scores)
    assignment.average_score = (
        sum(evaluated_scores) / len(evaluated_scores)
        if evaluated_scores else 0.0
    )

    student = db.session.get(User, current_user.student_id)
    if student:
        student_scores = [
            row.score for row in Submission.query.filter_by(
                student_id=student.student_id,
                status='evaluated',
            ).all() if row.score is not None
        ]
        student.submit_count = len(student_scores)
        student.user_tscore = sum(student_scores)
        student.user_ascore = (
            sum(student_scores) / len(student_scores)
            if student_scores else 0.0
        )

    db.session.commit()

    # 完成记录写入后按正常提交路径刷新临时 AI 分析。
    try:
        from models import AbilityTrend
        from tasks.ability_analysis import trigger_analysis_if_needed

        AbilityTrend.mark_as_outdated(current_user.student_id)
        trigger_analysis_if_needed(
            current_user.student_id,
            demo_run_id=run_id,
        )
    except Exception as error:
        current_app.logger.warning('引导式学习完成后的 AI 刷新未启动: %s', error)

    return submission


# ============================================================
# 页面路由
# ============================================================

@thinking.route('/<int:assignment_id>')
@login_required
@student_required
def arena(assignment_id):
    """三阶段学习主页面"""
    assignment = Assignment.query.get_or_404(assignment_id)
    if not can_access_assignment(assignment, current_user):
        abort(403)
    preset = AssignmentThinkingPreset.query.filter_by(assignment_id=assignment_id).first()
    
    # 公开演示预设允许在隔离临时库中恢复；正式账号的页面 GET 只能读状态，
    # 不能重置预设、创建记录或投递 AI 任务。
    preset = _check_and_trigger_stale_preset(preset, assignment_id)

    attempt = LearningAttempt.query.filter_by(
        student_id=current_user.student_id, assignment_id=assignment_id,
    ).order_by(LearningAttempt.attempt_no.desc()).first()
    existing_session = (
        ThinkingSession.query.filter_by(attempt_id=attempt.id).first()
        if attempt else legacy_in_progress_session(current_user.student_id, assignment_id)
    )

    if existing_session and (existing_session.stage2_completed or _uses_adaptive_32_path(existing_session)):
        review = _review_preset(existing_session, preset)
        preset_status = student_status(review, existing_session)
        if not review and existing_session.status != 'completed':
            preset_status = 'changed' if student_status(preset) == 'ready' else 'failed'
    else:
        preset_status = student_status(preset, existing_session)
    return render_template('thinking/arena.html',
                           assignment=assignment,
                           preset_status=preset_status,
                           existing_session=existing_session,
                           debug_tools_enabled=(
                               (current_app.debug or current_app.testing)
                               and _request_is_local()
                           ),
                           is_demo_experience=(
                               current_user.student_id == DEMO_STUDENT_ID
                               and is_demo_guided_assignment(assignment)
                           ))


# ============================================================
# API: 会话管理
# ============================================================

@thinking.route('/api/start_session', methods=['POST'])
@login_required
@student_required
def start_session():
    """创建或恢复学习会话"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        assignment_id = _safe_int(data.get('assignment_id'))

        if not assignment_id:
            return jsonify({'error': '缺少作业ID'}), 400

        assignment = Assignment.query.get(assignment_id)
        if not assignment:
            return jsonify({'error': '作业不存在'}), 404
        if not can_access_assignment(assignment, current_user):
            return jsonify({'error': '无权访问该作业'}), 403

        # 检查预设是否就绪
        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=assignment_id).first()
        preset = _check_and_trigger_stale_preset(preset, assignment_id)
        status = student_status(preset)
        if status != 'ready':
            # A broken legacy quiz must not invalidate an already completed stage.
            last = LearningAttempt.query.filter_by(
                student_id=current_user.student_id, assignment_id=assignment_id,
            ).order_by(LearningAttempt.attempt_no.desc()).first()
            prior = (ThinkingSession.query.filter_by(attempt_id=last.id).first() if last else
                     legacy_in_progress_session(current_user.student_id, assignment_id))
            if prior and (prior.stage2_completed or _uses_adaptive_32_path(prior)):
                preset = _review_preset(prior, preset)
                if not preset and prior.status != 'completed':
                    return _stage3_runtime_error_response('PRESET_CHANGED')
            if student_status(preset, prior) != 'ready':
                return jsonify({'error': '学习数据尚未准备完整，请联系教师重新生成', 'preset_status': status}), 503

        attempt = get_attempt(
            current_user.student_id, assignment_id,
            expected_attempt_id=data.get('attempt_id'),
        )
        existing = ThinkingSession.query.filter_by(attempt_id=attempt.id).populate_existing().with_for_update().first()
        if existing is None and attempt.attempt_no == 1:
            legacy = legacy_in_progress_session(current_user.student_id, assignment_id, for_update=True)
            if legacy is not None:
                try:
                    with db.session.begin_nested():
                        legacy.attempt_id = attempt.id
                        db.session.flush()
                    existing = legacy
                except IntegrityError:
                    existing = ThinkingSession.query.filter_by(attempt_id=attempt.id).one()

        new_session = None
        if existing is None:
            try:
                with db.session.begin_nested():
                    new_session = ThinkingSession(
                        student_id=current_user.student_id, assignment_id=assignment_id,
                        attempt_id=attempt.id, current_stage=1,
                    )
                    db.session.add(new_session)
                    db.session.flush()
                    _log_event(new_session.id, 1, 'session_start', 'student', '开始引导式学习')
            except IntegrityError:
                new_session = None
                existing = ThinkingSession.query.filter_by(attempt_id=attempt.id).one()

        if existing:
            if (
                _learning_path(existing) == LEARNING_PATH_UNDECIDED
                and (
                    existing.current_stage != 1
                    or bool(existing.stage1_description)
                    or bool(existing.stage2_completed)
                    or bool(existing.stage3_completed)
                )
            ):
                # 历史会话都来自原有 1→2→3 流程，恢复时显式归入普通路线。
                existing.learning_path = LEARNING_PATH_GUIDED
            if _uses_direct_code_path(existing) and existing.status == 'in_progress':
                # 旧版本曾把自定义思路送入阶段3；恢复时按新规则直接交卷。
                existing.current_stage = 2
                existing.stage3_completed = False
            if existing.stage2_completed or _uses_adaptive_32_path(existing):
                preset = _review_preset(existing, preset)
                if not preset and existing.status != 'completed':
                    return _stage3_runtime_error_response('PRESET_CHANGED')
                # An older, late stage-one reply could rewind an already verified quiz.
                # Resume only from recorded evidence, never mark an unverified quiz passed.
                if (existing.status == 'in_progress' and existing.current_stage == 2
                        and _learning_path(existing) == LEARNING_PATH_GUIDED
                        and existing.stage2_completed and not existing.stage3_completed
                        and existing.logs.filter_by(stage=2, event_type='stage_pass').first()):
                    existing.current_stage = 3
            if _stage3_session_is_active(existing):
                _maybe_complete_stage3_from_engagement(
                    existing,
                    f'stage3-resume:{existing.id}',
                )
            _ensure_stage3_initial_prompts(existing, assignment, preset)
            db.session.commit()
            lifecycle = session_lifecycle_payload(existing)
            forum_history = _stage3_forum_history(existing.id)
            forum_state = _stage3_forum_state(existing.id)
            
            # 加载伴学历史 (全部阶段)
            companion_logs = ThinkingStageLog.query.filter_by(
                session_id=existing.id,
                event_type='companion_chat'
            ).order_by(
                ThinkingStageLog.created_at.asc(), ThinkingStageLog.id.asc()
            ).all()
            companion_logs = _stable_event_order(companion_logs)
            companion_contents = _companion_log_contents(companion_logs, existing.student_id)
            companion_history = [{
                'role': log.role,
                'content': companion_contents.get(log.id, log.content)
            } for log in companion_logs]

            # 加载阶段3历史
            stage3_logs = ThinkingStageLog.query.filter_by(
                session_id=existing.id,
                stage=3
            ).order_by(
                ThinkingStageLog.created_at.asc(), ThinkingStageLog.id.asc()
            ).all()
            stage3_logs = _stable_event_order(stage3_logs)

            teacher_history = []
            student_history = []
            buggy_code_info = None
            runtime_roles = _runtime_role_by_request(stage3_logs)
            restored_code_requests = set()
            unattributed_runtime_users = []

            for log in stage3_logs:
                if log.event_type == 'chat':
                    meta = log.get_metadata() or {}
                    if log.role == 'teacher_agent' or (log.role == 'student' and meta.get('panel') == 'teacher_agent'):
                        teacher_history.append({
                            'role': 'user' if log.role == 'student' else 'assistant',
                            'content': log.content
                        })
                    elif log.role == 'student_agent' or (log.role == 'student' and meta.get('panel') == 'student_agent'):
                        student_history.append({
                            'role': 'user' if log.role == 'student' else 'assistant',
                            'content': log.content
                        })
                elif log.event_type == 'write_code':
                    meta = log.get_metadata() or {}
                    buggy_code_info = {'buggy_code': meta.get('buggy_code', ''), 'message': log.content}
                    student_history.append({'role': 'assistant', 'content': log.content})
                elif log.event_type == 'agent_user_message':
                    if not (log.content or '').strip():
                        continue
                    role = runtime_roles.get(str((log.get_metadata() or {}).get('request_id') or ''))
                    message = {'role': 'user', 'content': log.content}
                    if role == 'teacher_agent':
                        teacher_history.append(message)
                    elif role == 'student_agent':
                        student_history.append(message)
                    else:
                        unattributed_runtime_users.append(message)
                elif log.event_type == 'agent_message':
                    code_review = _public_code_review(log)
                    if code_review:
                        if code_review['request_id'] not in restored_code_requests:
                            restored_code_requests.add(code_review['request_id'])
                            buggy_code_info = {'buggy_code': code_review['buggy_code'], 'message': code_review['message']}
                            student_history.append({'role': 'assistant', 'content': code_review['message']})
                        continue
                    message = {'role': 'assistant', 'content': log.content}
                    if log.role == 'teacher_agent':
                        teacher_history.extend(unattributed_runtime_users)
                        unattributed_runtime_users = []
                        teacher_history.append(message)
                    elif log.role == 'student_agent':
                        student_history.extend(unattributed_runtime_users)
                        unattributed_runtime_users = []
                        student_history.append(message)
                elif log.event_type == 'tool_result':
                    code_review = _public_code_review(log)
                    if code_review:
                        restored_code_requests.add(code_review['request_id'])
                        buggy_code_info = {'buggy_code': code_review['buggy_code'], 'message': code_review['message']}
                        student_history.append({'role': 'assistant', 'content': code_review['message']})
                elif log.event_type == 'fix_code':
                    student_history.append({
                        'role': 'user',
                        'content': f"【提交代码修复】\n{log.content}"
                    })

            stage2_block_order = _restore_quiz_answers(existing, preset) if preset else None

            user_goal = _stage3_user_goal(existing.id, preset=preset)
            # Persist a newly discovered high-water mark before returning a
            # restored session so refreshes can never lower the progress bar.
            db.session.commit()
            return jsonify({
                'success': True,
                'session_id': existing.id,
                'attempt_id': attempt.id,
                'current_stage': existing.current_stage,
                'resumed': True,
                'elapsed_seconds': lifecycle['elapsed_seconds'],
                'session_lifecycle': lifecycle,
                'stage1_description': existing.stage1_description,
                'stage1_score': existing.stage1_score,
                'stage2_block_order': stage2_block_order,
                'companion_history': companion_history,
                'forum_history': forum_history,
                'forum_openings': _stage3_opening_payload(existing, assignment, preset),
                'forum_state': forum_state,
                'user_goal': user_goal,
                'teacher_history': teacher_history,
                'student_history': student_history,
                'buggy_code_info': buggy_code_info,
                'preset': _serialize_preset(preset),
                **_learning_path_payload(existing, preset),
            })

        db.session.commit()

        lifecycle = session_lifecycle_payload(new_session)

        return jsonify({
            'success': True,
            'session_id': new_session.id,
            'attempt_id': attempt.id,
            'current_stage': 1,
            'resumed': False,
            'elapsed_seconds': lifecycle['elapsed_seconds'],
            'session_lifecycle': lifecycle,
            'forum_history': [],
            'forum_openings': _stage3_opening_payload(new_session, assignment, preset),
            'forum_state': {
                'target_role': Stage3Target.AUTO.value,
                'reply_to_event_id': None,
                'coverage_summary': _stage3_default_coverage_summary(),
            },
            'user_goal': _stage3_user_goal(new_session.id, preset=preset),
            'teacher_history': [],
            'student_history': [],
            'buggy_code_info': None,
            'preset': _serialize_preset(preset),
            **_learning_path_payload(new_session, preset),
        })

    except LearningCaptureConflict:
        db.session.rollback()
        return jsonify({'error': '做题轮次已更新，请刷新页面', 'error_code': 'LEARNING_ATTEMPT_CONFLICT'}), 409
    except Exception:
        db.session.rollback()
        current_app.logger.exception('创建学习会话失败')
        return jsonify({'error': '创建会话失败，请稍后重试'}), 500


@thinking.route('/api/learning-path', methods=['POST'])
@login_required
@student_required
def select_learning_path():
    """Choose the persisted 1→2→3 or adaptive 3→2 learning route."""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        session_id = _safe_int(data.get('session_id'))
        requested_path = str(data.get('learning_path') or '').strip()
        if requested_path not in {
            LEARNING_PATH_GUIDED,
            LEARNING_PATH_REFERENCE,
            LEARNING_PATH_CUSTOM,
        }:
            return jsonify({
                'error': '学习路线无效',
                'error_code': 'LEARNING_PATH_INVALID',
            }), 400

        thinking_session = lock_guided_session(session_id)
        if not thinking_session or thinking_session.student_id != current_user.student_id:
            return jsonify({'error': '会话不存在'}), 403
        assignment = Assignment.query.get(thinking_session.assignment_id)
        if not assignment or not can_access_assignment(assignment, current_user):
            return jsonify({'error': '无权访问该作业'}), 403
        preset = AssignmentThinkingPreset.query.filter_by(
            assignment_id=thinking_session.assignment_id,
        ).first()
        if _uses_adaptive_32_path(thinking_session):
            preset = _review_preset(thinking_session, preset)
        if not preset or preset.status != 'ready':
            return jsonify({'error': '学习数据尚未准备好'}), 503

        current_path = _learning_path(thinking_session)
        if current_path != LEARNING_PATH_UNDECIDED:
            if current_path != requested_path:
                return jsonify({
                    'error': '本次学习路线已经确定；如需更换，请重新开始学习',
                    'error_code': 'LEARNING_PATH_LOCKED',
                }), 409
            payload = {
                'success': True,
                'current_stage': thinking_session.current_stage,
                'session_lifecycle': session_lifecycle_payload(thinking_session),
                'forum_openings': _stage3_opening_payload(
                    thinking_session, assignment, preset
                ),
                **_learning_path_payload(thinking_session, preset),
            }
            if _uses_direct_code_path(thinking_session):
                payload['redirect_url'] = url_for(
                    'assignments.submit_code',
                    assignment_id=thinking_session.assignment_id,
                )
            return jsonify(payload)

        if not _stage1_session_is_active(thinking_session) or thinking_session.stage1_description:
            return jsonify({
                'error': '学习已经开始，不能再更换路线',
                'error_code': 'LEARNING_PATH_LOCKED',
            }), 409

        approach = ''
        if requested_path == LEARNING_PATH_CUSTOM:
            raw_approach = data.get('proposed_approach', '')
            if not isinstance(raw_approach, str):
                return jsonify({'error': '思路格式不正确'}), 400
            approach = raw_approach.strip()
            if len(approach) < 5:
                return jsonify({'error': '请至少用5个字说明你的思路'}), 400
            if len(approach) > 10000:
                return jsonify({'error': '思路不能超过10000个字符'}), 413

        metadata = {
            'learning_path': requested_path,
            'stage_order': (
                [3, 2] if requested_path in ADAPTIVE_LEARNING_PATHS
                else [2] if requested_path in DIRECT_CODE_LEARNING_PATHS
                else [1, 2, 3]
            ),
        }
        if requested_path == LEARNING_PATH_REFERENCE:
            db.session.refresh(preset, with_for_update=True)
            version = _quiz_version(preset)
            if student_status(preset) != 'ready' or data.get('quiz_version', version) != version:
                db.session.rollback()
                return _stage2_runtime_error_response('QUIZ_CHANGED')
            approach = _reference_approach(preset)
            metadata.update(review_preset=preset_snapshot(preset), quiz_version=version,
                            annotation_revision_id=get_annotation_revision(assignment.id).id)
        thinking_session.learning_path = requested_path
        thinking_session.proposed_approach = approach or None
        _log_event(
            thinking_session.id,
            1,
            'learning_path_selected',
            'student',
            approach or '从第一阶段开始学习',
            metadata=metadata,
        )

        if requested_path in ADAPTIVE_LEARNING_PATHS:
            close_guided_intervals(thinking_session)
            thinking_session.stage1_description = approach
            thinking_session.current_stage = 3
            thinking_session.stage2_completed = False
            thinking_session.stage3_completed = False
            thinking_session.stage3_progress_high_water = 0
            _ensure_stage3_initial_prompts(thinking_session, assignment, preset)
        elif requested_path in DIRECT_CODE_LEARNING_PATHS:
            close_guided_intervals(thinking_session)
            thinking_session.stage1_description = approach
            thinking_session.current_stage = 2
            thinking_session.stage2_completed = False
            thinking_session.stage3_completed = False
            thinking_session.stage3_progress_high_water = 0

        db.session.commit()
        payload = {
            'success': True,
            'current_stage': thinking_session.current_stage,
            'session_lifecycle': session_lifecycle_payload(thinking_session),
            'forum_history': (
                _stage3_forum_history(thinking_session.id)
                if _uses_adaptive_32_path(thinking_session) else []
            ),
            'forum_openings': _stage3_opening_payload(
                thinking_session, assignment, preset
            ),
            'forum_state': (
                _stage3_forum_state(thinking_session.id)
                if _uses_adaptive_32_path(thinking_session) else None
            ),
            'user_goal': (
                _stage3_user_goal(thinking_session.id, preset=preset)
                if _uses_adaptive_32_path(thinking_session) else None
            ),
            **_learning_path_payload(thinking_session, preset),
        }
        if _uses_direct_code_path(thinking_session):
            payload['redirect_url'] = url_for(
                'assignments.submit_code',
                assignment_id=thinking_session.assignment_id,
            )
        return jsonify(payload)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('选择学习路线失败')
        return jsonify({'error': '选择学习路线失败，请稍后重试'}), 500


# ============================================================
# API: 阶段1 — 自然语言描述
# ============================================================

def _stage1_questions(preset):
    """Keep display, hints and validation on the same ordered question list."""
    values = (preset.get_difficulty_config() or {}).get('guided_questions')
    if not isinstance(values, list):
        values = []
    questions = [q[:500].strip() for q in values if isinstance(q, str) and q[:500].strip()]
    return questions[:10] or [
        "本题需要设计几个循环？循环的截止条件是什么？",
        "需要使用哪些辅助数据结构或变量（如数组、小根堆、指针等）？",
        "输入数据的读取和输出结果的打印如何对应到算法流程中？",
    ]


def _stage1_answers_complete(description, questions):
    """Accept the existing numbered form and unnumbered single-question clients."""
    if len(questions) == 1 and "【问题" not in description:
        return bool(re.sub(r"^【回答】\s*[:：]?", "", description).strip())
    blocks = re.split(r"\n(?=【问题 \d+】)", description.replace("\r\n", "\n"))
    if len(blocks) != len(questions):
        return False
    for index, (block, question) in enumerate(zip(blocks, questions), 1):
        prefix = f"【问题 {index}】：{question}\n【回答】："
        if not block.startswith(prefix) or not block[len(prefix):].strip():
            return False
    return True


@thinking.route('/api/stage1/submit', methods=['POST'])
@login_required
@student_required
def stage1_submit():
    """提交自然语言描述并获取评判（结构化回答优先走本地快速检查）。"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        session_id = data.get('session_id')
        raw_description = data.get('description', '')
        if not isinstance(raw_description, str):
            return jsonify({'error': '思路描述格式不正确'}), 400
        description = raw_description.strip()

        if not description or len(description) < 5:
            return jsonify({'error': '请提供更详细的思路描述（至少5个字）'}), 400
        if len(description) > 10000:
            return jsonify({'error': '思路描述不能超过 10000 个字符'}), 413

        ts = ThinkingSession.query.get(session_id)
        if not ts or ts.student_id != current_user.student_id:
            return jsonify({'error': '会话不存在或无权访问'}), 403
        if not _stage1_session_is_active(ts):
            return jsonify({'error': '当前会话不可进行阶段1', 'error_code': 'STAGE1_NOT_ACTIVE'}), 409
        # 获取预设的关键步骤
        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=ts.assignment_id).first()
        if not preset:
            return jsonify({'error': '预设数据不存在'}), 500

        key_steps = preset.get_key_steps()
        assignment = Assignment.query.get(ts.assignment_id)
        if not assignment or not can_access_assignment(assignment, current_user):
            return jsonify({'error': '无权访问该作业'}), 403

        # A generic checkpoint such as "loop boundary" cannot establish which
        # range is correct without the assignment's actual requirements.
        assignment_title = f"{assignment.title}\n题目要求：{(assignment.description or '')[:4000]}"
        session_student_id = current_user.student_id
        version = _quiz_version(preset)
        if data.get('quiz_version', version) != version:
            return _stage2_runtime_error_response('QUIZ_CHANGED')

        if not _stage1_answers_complete(description, _stage1_questions(preset)):
            return jsonify({'error': '请先填写每一道引导问题的回答。',
                            'error_code': 'STAGE1_INCOMPLETE'}), 400

        request_id = data.get('request_id')
        if request_id is not None and (not isinstance(request_id, str)
                                       or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', request_id)):
            return _stage2_runtime_error_response('INVALID_PAYLOAD')

        initial_replay = _replayed_description(ts, request_id, version, description)

        @chat_time_budget(90)
        def evaluate_submission():
            if initial_replay is not None:
                return initial_replay
            try:
                score, feedback = evaluate_description(description, key_steps, assignment_title)
            except (RuntimeError, TimeoutError):
                db.session.rollback()
                return {'success': False, 'error_code': 'EVALUATION_UNAVAILABLE',
                        'feedback': '暂时无法评价，请保留回答并稍后重试。'}

            active_session = lock_guided_session(session_id)
            if (not _stage1_session_is_active(active_session)
                    or active_session.student_id != session_student_id
                    or _learning_path(active_session) not in (LEARNING_PATH_UNDECIDED, LEARNING_PATH_GUIDED)):
                db.session.rollback()
                return {'success': False, 'error_code': 'STAGE1_NOT_ACTIVE',
                        'feedback': '学习进度已更新，请同步状态。'}
            current_preset = _locked_preset(active_session.assignment_id)
            if not current_preset or current_preset.status != 'ready' or _quiz_version(current_preset) != version:
                db.session.rollback()
                return {'success': False, 'error_code': 'QUIZ_CHANGED', 'feedback': '题目已更新。'}

            replay = _replayed_description(active_session, request_id, version, description, lock=True)
            if replay is not None:
                db.session.rollback()
                return replay
            active_session.learning_path = LEARNING_PATH_GUIDED
            active_session.stage1_description = description
            active_session.stage1_score = score

            # 记录日志
            revision = get_annotation_revision(active_session.assignment_id)
            _log_event(session_id, 1, 'description_submit', 'student', description,
                       metadata={'score': score, 'feedback': feedback, 'quiz_version': version, 'request_id': request_id,
                                 'annotation_revision_id': revision.id})

            passed = score >= 50
            if passed:
                close_guided_intervals(active_session)
                active_session.current_stage = 2
                _log_event(session_id, 1, 'stage_pass', 'system', f'阶段1通过，匹配度: {score}分')

            db.session.commit()
            return {
                'success': True,
                'score': score,
                'feedback': feedback,
                'passed': passed,
            }

        if wants_sse():
            return sse_response(sse_blocking_events(
                evaluate_submission,
                start_message='正在检查关键点（先快速分析，必要时再请求 AI）...'
            ))
        return jsonify(evaluate_submission())

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('阶段1提交失败')
        return jsonify({'error': '提交失败，请稍后重试'}), 500


@thinking.route('/api/stage1/hint', methods=['POST'])
@login_required
@student_required
def stage1_hint():
    """阶段1请求AI提示"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        session_id = data.get('session_id')
        description = data.get('description', '')
        if not isinstance(description, str):
            return jsonify({'error': '思路描述格式不正确'}), 400
        description = description.strip()
        if len(description) > 10000:
            return jsonify({'error': '思路描述不能超过 10000 个字符'}), 413

        ts = ThinkingSession.query.get(session_id)
        if not ts or ts.student_id != current_user.student_id:
            return jsonify({'error': '会话不存在'}), 403
        if not _stage1_session_is_active(ts):
            return jsonify({'error': '当前会话不可请求阶段1提示', 'error_code': 'STAGE1_NOT_ACTIVE'}), 409

        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=ts.assignment_id).first()
        assignment = Assignment.query.get(ts.assignment_id)
        if not assignment or not can_access_assignment(assignment, current_user):
            return jsonify({'error': '无权访问该作业'}), 403
        key_steps = preset.get_key_steps() if preset else []
        assignment_title = assignment.title
        initial_hint_count = ts.stage1_hint_count
        session_student_id = current_user.student_id

        if wants_sse():
            def stream_hint():
                yield sse_event({
                    'type': 'start',
                    'message': '正在根据你的思路生成提示...'
                })
                chunks = []
                streamed_chars = 0
                try:
                    for chunk in generate_stage1_hint_stream(
                        description,
                        key_steps,
                        assignment_title,
                        initial_hint_count,
                    ):
                        if not chunk:
                            continue
                        text = str(chunk)
                        remaining = 20000 - streamed_chars
                        if remaining <= 0:
                            break
                        text = text[:remaining]
                        if not text:
                            break
                        streamed_chars += len(text)
                        chunks.append(text)
                        yield sse_event({'type': 'delta', 'content': text})
                    hint = sanitize_response(''.join(chunks)) or (
                        '建议分三步描述：1. 定义所需变量并读取输入；2. 遍历数据进行核心逻辑判断；3. 打印最终结果。'
                    )
                    active_session = db.session.get(ThinkingSession, session_id)
                    if active_session is None or active_session.student_id != session_student_id:
                        raise RuntimeError('学习会话已失效')
                    active_session.stage1_hint_count += 1
                    hint_event = _log_event(
                        session_id, 1, 'hint_request', 'student', description,
                        metadata={'hint': hint, 'hint_count': active_session.stage1_hint_count,
                                  'hint_level': active_session.stage1_hint_count},
                    )
                    db.session.commit()
                    yield sse_event({
                        'type': 'done',
                        'done': True,
                        'content': hint,
                        'hint': hint,
                        'hint_count': active_session.stage1_hint_count,
                        'hint_event_id': hint_event.id,
                    })
                except Exception as stream_error:
                    db.session.rollback()
                    current_app.logger.exception('阶段1流式提示失败')
                    yield sse_event({
                        'type': 'error',
                        'error': 'STAGE1_HINT_FAILED',
                        'message': '生成阶段1提示失败，请稍后重试',
                    })

            return sse_response(stream_hint())

        hint = generate_stage1_hint(description, key_steps, assignment_title, ts.stage1_hint_count)

        # 更新提示计数
        ts.stage1_hint_count += 1
        hint_event = _log_event(session_id, 1, 'hint_request', 'student', description,
                                metadata={'hint': hint, 'hint_count': ts.stage1_hint_count,
                                          'hint_level': ts.stage1_hint_count})

        db.session.commit()

        result = {
            'success': True,
            'hint': hint,
            'hint_count': ts.stage1_hint_count,
        }
        if data.get('track_hint_display') is True:
            result['hint_event_id'] = hint_event.id
        return jsonify(result)

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('阶段1提示失败')
        return jsonify({'error': '生成阶段1提示失败，请稍后重试'}), 500


# ============================================================
# API: 阶段2 — 积木编程
# ============================================================

@thinking.route('/api/stage2/verify', methods=['POST'])
@login_required
@student_required
def stage2_verify():
    """验证选择与填空答题结果"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return _stage2_runtime_error_response('INVALID_PAYLOAD')
        session_id = data.get('session_id')
        quiz_answers = data.get('quiz_answers', {})
        if not isinstance(quiz_answers, dict) or len(quiz_answers) > 100:
            return _stage2_runtime_error_response('INVALID_PAYLOAD')
        for key, value in quiz_answers.items():
            if not isinstance(value, str) or len(value) > 2000:
                return _stage2_runtime_error_response('INVALID_PAYLOAD')

        ts = ThinkingSession.query.get(session_id)
        if not ts or ts.student_id != current_user.student_id:
            return _stage2_runtime_error_response('SESSION_NOT_FOUND')
        if not _stage2_session_is_active(ts):
            return _stage2_runtime_error_response('STAGE2_NOT_ACTIVE')
        if _uses_direct_code_path(ts):
            return _stage2_runtime_error_response('DIRECT_CODE_SUBMISSION_REQUIRED')

        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=ts.assignment_id).first()
        if _uses_adaptive_32_path(ts):
            preset = _review_preset(ts, preset)
            if not preset:
                return _stage3_runtime_error_response('PRESET_CHANGED')
        quiz_steps = available_quiz(preset)
        assignment = Assignment.query.get(ts.assignment_id)
        if assignment and not can_access_assignment(assignment, current_user):
            return _stage2_runtime_error_response('ASSIGNMENT_NOT_ACCESSIBLE')
        if not assignment or not quiz_steps:
            return _stage2_runtime_error_response('STAGE2_UNAVAILABLE')
        version = _quiz_version(preset)
        if data.get('quiz_version', version) != version:
            return _stage2_runtime_error_response('QUIZ_CHANGED')
        if set(quiz_answers) != {str(step['step_id']) for step in quiz_steps}:
            return _stage2_runtime_error_response('INVALID_PAYLOAD')
        for step in quiz_steps:
            answer = quiz_answers[str(step['step_id'])]
            if not answer.strip() or (step['type'] == 'choice' and answer not in step['options']):
                return _stage2_runtime_error_response('INVALID_PAYLOAD')

        request_id = data.get('request_id')
        if request_id is not None and (not isinstance(request_id, str)
                                       or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}', request_id)):
            return _stage2_runtime_error_response('INVALID_PAYLOAD')

        initial_replay = _replayed_quiz_result(ts, request_id, version, quiz_answers)
        reference_code = preset.reference_code or ''

        @chat_time_budget(90)
        def verify_submission():
            if initial_replay is not None:
                return initial_replay
            passed = True
            wrong_steps = []
            unavailable = False
            from utils.thinking_ai import check_quiz_equivalence
            wrong_step_explanations = {}

            for step in quiz_steps:
                step_id = str(step.get('step_id', ''))
                correct_raw = step.get('correct_answer', '')
                student_raw = quiz_answers.get(step_id, '')

                if step['type'] == 'choice':
                    if student_raw != correct_raw:
                        passed = False
                        wrong_steps.append(step_id)
                        wrong_step_explanations[step_id] = step.get('explanation') or '请核对选项。'
                    continue
                before = step.get('context_before') or ''
                after = step.get('context_after') or ''
                student_code = before + student_raw + after
                correct_code = before + correct_raw + after
                if broken_decimal(student_code):
                    passed = False
                    wrong_steps.append(step_id)
                    wrong_step_explanations[step_id] = '小数点和数字之间不能留空格。'
                    continue
                if same_code(student_code, correct_code):
                    continue
                if changed_literal_spacing(student_raw, correct_raw):
                    passed = False
                    wrong_steps.append(step_id)
                    wrong_step_explanations[step_id] = '请核对引号内的空格，输出格式需要与题目一致。'
                    continue
                if check_fill_syntax(reference_code, correct_code, student_code) is False:
                    passed = False
                    wrong_steps.append(step_id)
                    wrong_step_explanations[step_id] = '请检查填空内容与前后代码能否组成合法的 C++ 语句。'
                    continue
                equiv_check = check_quiz_equivalence(
                    student_answer=student_code,
                    correct_answer=correct_code,
                    question=step.get('question', ''),
                    reference_code=reference_code,
                    report_unavailable=True,
                )
                if equiv_check.get('equivalent') is None:
                    unavailable = True
                    break
                if equiv_check.get('equivalent'):
                    continue
                passed = False
                wrong_steps.append(step_id)
                wrong_step_explanations[step_id] = (
                    equiv_check.get('reason') or step.get('explanation', '请再想想')
                )

            ts, preset, error = _check_current_quiz(session_id, version)
            if error:
                return {'success': False, 'error_code': error, 'feedback': '学习数据已更新，请同步状态'}
            # A concurrent verification might have committed while we awaited the model.
            previous = _replayed_quiz_result(ts, request_id, version, quiz_answers, lock=True)
            if previous is not None:
                db.session.rollback()
                return previous
            ts.stage2_block_order = json.dumps(quiz_answers, ensure_ascii=False)
            attempt_metadata = {
                'request_id': request_id, 'answers': quiz_answers, 'quiz_version': version,
                'quiz_items': {str(step['step_id']): content_version(step) for step in quiz_steps},
            }
            selection = _adaptive_selection(ts) if _uses_adaptive_32_path(ts) else None
            revision_id = selection.get_metadata().get('annotation_revision_id') if selection else None
            if not revision_id:
                revision_id = get_annotation_revision(ts.assignment_id).id
            if unavailable:
                # Preserve the answer, but keep provider failures out of
                # incorrect-answer counts and knowledge-gap analysis.
                _log_event(session_id, 2, 'verification_unavailable', 'system', '', metadata={
                    **attempt_metadata, 'annotation_revision_id': revision_id,
                })
                db.session.commit()
                return {'success': False, 'feedback': '暂时无法核对答案，已保留填写内容，请稍后重试。'}
            _log_event(
                session_id, 2, 'verify_attempt', 'student', '',
                metadata={
                    **attempt_metadata,
                    'passed': passed,
                    'wrong_steps': wrong_steps,
                    'wrong_step_explanations': wrong_step_explanations,
                    'annotation_revision_id': revision_id,
                },
            )
            if passed:
                close_guided_intervals(ts)
                ts.stage2_completed = True
                _log_event(session_id, 2, 'stage_pass', 'system', '逐步构建程序验证通过', metadata={
                    'quiz_version': version, 'review_preset': preset_snapshot(preset),
                    'annotation_revision_id': revision_id,
                })
                if _uses_adaptive_32_path(ts) and ts.stage3_completed:
                    ts.current_stage = 2
                    ts.status = 'completed'
                    ts.completed_at = ts.completed_at or dt.utcnow()
                    if ts.started_at:
                        elapsed = max(0, int((ts.completed_at - ts.started_at).total_seconds()))
                        ts.total_time_seconds = max(int(ts.total_time_seconds or 0), elapsed)
                    _log_event(session_id, 2, 'session_complete', 'system', '思路验证与程序构建均已完成',
                               metadata={'learning_path': _learning_path(ts), 'validated': True,
                                         'quiz_version': version})
                    if has_request_context():
                        _record_demo_guided_submission(ts)
                else:
                    ts.current_stage = 3
                    _ensure_stage3_initial_prompts(ts, ts.assignment, preset)
            else:
                _log_event(
                    session_id, 2, 'verify_fail', 'system', '验证未通过',
                    metadata={
                        'wrong_steps': wrong_steps,
                        'wrong_step_explanations': wrong_step_explanations,
                    },
                )

            db.session.commit()
            feedback = (
                f'还有 {len(wrong_steps)} 道步骤的答案不正确，请根据提示进行调整。'
                if not passed else ''
            )
            return {
                'success': True,
                'passed': passed,
                'stage3': {
                    'forum_history': _stage3_forum_history(session_id),
                    'forum_state': _stage3_forum_state(session_id),
                    'user_goal': _stage3_user_goal(session_id, preset=preset),
                    'session_lifecycle': session_lifecycle_payload(ts),
                } if passed and ts.current_stage == 3 else None,
                'wrong_steps': wrong_steps,
                'feedback_details': wrong_step_explanations,
                'feedback': feedback,
                'current_stage': ts.current_stage,
                'session_completed': ts.status == 'completed',
                'session_lifecycle': session_lifecycle_payload(ts),
                **_learning_path_payload(ts, preset),
            }

        if wants_sse():
            return sse_response(sse_blocking_events(
                verify_submission,
                start_message='正在检查积木顺序和答案...'
            ))
        return jsonify(verify_submission())

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('阶段2验证失败')
        return jsonify({'error': '阶段2验证失败，请稍后重试'}), 500


@thinking.route('/api/stage2/hint', methods=['POST'])
@login_required
@student_required
def stage2_hint():
    """阶段2请求AI提示"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return _stage2_runtime_error_response('INVALID_PAYLOAD')
        session_id = data.get('session_id')
        current_block_ids = data.get('current_blocks', [])
        if not isinstance(current_block_ids, list) or len(current_block_ids) > 100:
            return _stage2_runtime_error_response('INVALID_PAYLOAD')
        if any(not isinstance(block_id, (str, int)) or len(str(block_id)) > 200 for block_id in current_block_ids):
            return _stage2_runtime_error_response('INVALID_PAYLOAD')
        current_block_ids = [str(block_id) for block_id in current_block_ids]

        ts = ThinkingSession.query.get(session_id)
        if not ts or ts.student_id != current_user.student_id:
            return _stage2_runtime_error_response('SESSION_NOT_FOUND')
        if not _stage2_session_is_active(ts):
            return _stage2_runtime_error_response('STAGE2_NOT_ACTIVE')

        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=ts.assignment_id).first()
        if _uses_adaptive_32_path(ts):
            preset = _review_preset(ts, preset)
            if not preset:
                return _stage3_runtime_error_response('PRESET_CHANGED')
        assignment = Assignment.query.get(ts.assignment_id)
        if assignment and not can_access_assignment(assignment, current_user):
            return _stage2_runtime_error_response('ASSIGNMENT_NOT_ACCESSIBLE')
        steps = available_quiz(preset)
        if not assignment or not steps:
            return _stage2_runtime_error_response('STAGE2_UNAVAILABLE')

        version = _quiz_version(preset)
        if data.get('quiz_version', version) != version:
            return _stage2_runtime_error_response('QUIZ_CHANGED')
        answers = data.get('quiz_answers', {})
        if not isinstance(answers, dict) or len(answers) > 100 or any(
            not isinstance(value, str) or len(value) > 2000 for value in answers.values()
        ):
            return _stage2_runtime_error_response('INVALID_PAYLOAD')
        # Use server questions and the student's current draft, never the answer key.
        questions = [{
            'id': str(step['step_id']), 'question': step['question'],
            'before': step.get('context_before', ''), 'after': step.get('context_after', ''),
        } for step in steps]
        answers = {q['id']: answers[q['id']].strip() for q in questions if answers.get(q['id'], '').strip()}
        current_block_ids = list(answers) if 'quiz_answers' in data else current_block_ids
        if wants_sse():
            def stream_hint():
                yield sse_event({
                    'type': 'start',
                    'message': '正在根据当前积木状态生成提示...'
                })
                chunks = []
                streamed_chars = 0
                try:
                    for chunk in generate_stage2_hint_stream(
                        ts.stage1_description or '',
                        current_block_ids,
                        questions,
                        assignment.title,
                        ts.stage2_hint_count,
                    ):
                        if not chunk:
                            continue
                        text = str(chunk)
                        remaining = 20000 - streamed_chars
                        if remaining <= 0:
                            break
                        text = text[:remaining]
                        if not text:
                            break
                        streamed_chars += len(text)
                        chunks.append(text)
                        yield sse_event({'type': 'delta', 'content': text})
                    hint = (sanitize_response(''.join(chunks)) or (
                        '回想你在第一阶段描述的思路，下一步该做什么？'
                    ))[:20000]
                    active, _, error = _check_current_quiz(session_id, version)
                    if error:
                        yield sse_event({'type': 'error', 'error_code': error, 'message': '学习数据已更新，请同步状态'})
                        return
                    active.stage2_hint_count += 1
                    hint_event = _log_event(
                        session_id, 2, 'hint_request', 'student', json.dumps(current_block_ids),
                        metadata={'hint': hint, 'hint_count': active.stage2_hint_count,
                                  'hint_level': active.stage2_hint_count},
                    )
                    db.session.commit()
                    yield sse_event({
                        'type': 'done',
                        'done': True,
                        'content': hint,
                        'hint': hint,
                        'hint_count': active.stage2_hint_count,
                        'hint_event_id': hint_event.id,
                    })
                except Exception as stream_error:
                    db.session.rollback()
                    current_app.logger.exception('阶段2流式提示失败')
                    yield sse_event({
                        'type': 'error',
                        'error': 'STAGE2_HINT_FAILED',
                        'message': '生成阶段2提示失败，请稍后重试',
                    })

            return sse_response(stream_hint())

        hint = generate_stage2_hint(
            ts.stage1_description or '',
            current_block_ids,
            questions,
            assignment.title,
            ts.stage2_hint_count
        )

        active, _, error = _check_current_quiz(session_id, version)
        if error:
            return _stage2_runtime_error_response(error)
        active.stage2_hint_count += 1
        hint_event = _log_event(session_id, 2, 'hint_request', 'student', json.dumps(current_block_ids),
                                metadata={'hint': hint, 'hint_count': active.stage2_hint_count,
                                          'hint_level': active.stage2_hint_count})

        db.session.commit()

        result = {
            'success': True,
            'hint': hint,
            'hint_count': active.stage2_hint_count,
        }
        if data.get('track_hint_display') is True:
            result['hint_event_id'] = hint_event.id
        return jsonify(result)

    except Exception as e:
        db.session.rollback()
        current_app.logger.exception('阶段2提示失败')
        return jsonify({'error': '生成阶段2提示失败，请稍后重试'}), 500


@thinking.route('/api/companion/chat', methods=['POST'])
@login_required
@student_required
def companion_chat():
    """伴学自由对话"""
    turn_id = None
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        session_id = data.get('session_id')
        raw_messages = data.get('messages', [])
        if not isinstance(raw_messages, list) or len(raw_messages) > 40:
            return jsonify({'error': '对话历史格式不正确或过长'}), 400
        messages = []
        total_message_chars = 0
        for item in raw_messages:
            if not isinstance(item, dict) or item.get('role') not in {'user', 'assistant'}:
                return jsonify({'error': '对话消息格式不正确'}), 400
            content = item.get('content', '')
            if not isinstance(content, str) or len(content) > 4000:
                return jsonify({'error': '单条对话消息不能超过 4000 个字符'}), 413
            content = content.strip()
            total_message_chars += len(content)
            if total_message_chars > 50000:
                return jsonify({'error': '对话内容总长度不能超过 50000 个字符'}), 413
            messages.append({'role': item['role'], 'content': content})

        ts = ThinkingSession.query.get(session_id)
        if not ts or ts.student_id != current_user.student_id:
            return jsonify({'error': '会话不存在'}), 403
        if getattr(ts, 'status', None) != 'in_progress':
            return jsonify({'error': '当前学习会话已结束', 'error_code': 'SESSION_NOT_ACTIVE'}), 409

        preset = _review_preset(ts, AssignmentThinkingPreset.query.filter_by(
            assignment_id=ts.assignment_id
        ).first())
        assignment = Assignment.query.get(ts.assignment_id)
        if not assignment or not can_access_assignment(assignment, current_user):
            return jsonify({'error': '无权访问该作业'}), 403
        if ts.stage2_completed and not preset:
            return _stage3_runtime_error_response('PRESET_CHANGED')

        assignment_title = assignment.title
        assignment_description = assignment.description or ''
        preset_key_steps = preset.get_key_steps() if preset else []
        stage1_description = ts.stage1_description or ''
        session_stage = ts.current_stage or 1

        current_stage = max(1, min(3, _safe_int(data.get('current_stage'), ts.current_stage or 1)))
        stage2_state = data.get('stage2_state', {})
        student_state = data.get('student_state', {})
        if not isinstance(stage2_state, dict) or not isinstance(student_state, dict):
            return jsonify({'error': '学习状态格式不正确'}), 400
        try:
            if len(json.dumps(student_state, ensure_ascii=False)) > 50000:
                return jsonify({'error': '学习状态数据过大'}), 413
            if len(json.dumps(stage2_state, ensure_ascii=False)) > 50000:
                return jsonify({'error': '阶段状态数据过大'}), 413
        except (TypeError, ValueError):
            return jsonify({'error': '学习状态格式不正确'}), 400
        if not stage2_state and 'stage2' in student_state:
            stage2_state = student_state.get('stage2', {})
        if not isinstance(stage2_state, dict):
            stage2_state = {}

        question = next((item['content'] for item in reversed(messages) if item['role'] == 'user'), None)
        turn, created = _start_guided_turn(
            ts, _request_id(data), channel='guided_companion', question=question,
            stage=ts.current_stage or 1,
        )
        turn_id = turn.id
        if not created:
            if turn.status != 'completed':
                return jsonify({'error': '该对话请求已经使用，请重新发送'}), 409
            payload = {'success': True, 'response': turn.response}
            return sse_response(sse_blocking_events(lambda: payload)) if wants_sse() else jsonify(payload)

        if wants_sse():
            def stream_companion():
                chunks = []
                try:
                    yield sse_event({
                        'type': 'start',
                        'message': '伴学助手正在思考...'
                    })
                    for chunk in companion_agent_chat_stream(
                        messages,
                        assignment_title,
                        preset_key_steps,
                        stage1_description,
                        current_stage=current_stage,
                        stage2_state=stage2_state,
                        assignment_description=assignment_description,
                        student_state=student_state,
                    ):
                        if not chunk:
                            continue
                        text = str(chunk)
                        remaining = 20000 - sum(len(item) for item in chunks)
                        if remaining <= 0:
                            break
                        text = text[:remaining]
                        if not text:
                            break
                        chunks.append(text)
                        yield sse_event({'type': 'delta', 'content': text})

                    response_text = re.sub(
                        r'\[GENERATE_IMAGE:\s*(.*?)\]', '', ''.join(chunks)
                    )
                    response_text = sanitize_response(response_text)[:20000]
                    if question is not None:
                        _log_event(session_id, session_stage, 'companion_chat', 'student', None,
                                   metadata={'chat_turn_id': turn_id})
                    _log_event(session_id, session_stage, 'companion_chat', 'companion_agent', None,
                               metadata={'chat_turn_id': turn_id})
                    _complete_guided_turn(turn_id, response_text)
                    yield sse_event({
                        'type': 'done',
                        'done': True,
                        'content': response_text,
                        'response': response_text,
                    })
                except GeneratorExit:
                    db.session.rollback()
                    _capture_guided_error(turn_id, ''.join(chunks) or None, 'interrupted')
                    raise
                except Exception:
                    db.session.rollback()
                    _capture_guided_error(turn_id, ''.join(chunks) or None)
                    current_app.logger.exception('伴学流式对话失败')
                    yield sse_event({
                        'type': 'error',
                        'error': 'COMPANION_CHAT_FAILED',
                        'message': '伴学助手暂时不可用，请稍后重试',
                    })

            return captured_ai_sse_response(turn_id, stream_companion())

        response_text = companion_agent_chat(
            messages,
            assignment_title,
            preset_key_steps,
            stage1_description,
            current_stage=current_stage,
            stage2_state=stage2_state,
            assignment_description=assignment_description,
            student_state=student_state
        )

        # 记录日志
        if question is not None:
            _log_event(session_id, ts.current_stage, 'companion_chat', 'student', None,
                       metadata={'chat_turn_id': turn_id})
        _log_event(session_id, ts.current_stage, 'companion_chat', 'companion_agent', None,
                   metadata={'chat_turn_id': turn_id})

        _complete_guided_turn(turn_id, response_text)

        return jsonify({
            'success': True,
            'response': response_text
        })

    except LearningCaptureConflict:
        db.session.rollback()
        return jsonify({'error': '做题轮次已更新，请刷新页面', 'error_code': 'LEARNING_ATTEMPT_CONFLICT'}), 409
    except Exception:
        db.session.rollback()
        _capture_guided_error(turn_id)
        current_app.logger.exception('伴学对话失败')
        return jsonify({'error': '伴学助手暂时不可用，请稍后重试'}), 500


@thinking.route('/api/stt/optimize', methods=['POST'])
@login_required
@student_required
def stt_optimize():
    """使用大模型智能优化语音识别文本（修正错别字并自动添加中文标点）"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        _, voice_error = _voice_input_guard(data.get('session_id'))
        if voice_error:
            return voice_error
        text = data.get('text', '')
        if not isinstance(text, str):
            return jsonify({'error': '语音文本格式不正确'}), 400
        text = text.strip()
        if len(text) > 20000:
            return jsonify({'error': '语音文本不能超过 20000 个字符'}), 413
        if not text:
            return jsonify({'success': True, 'optimized_text': ''})
            
        from services.llm_client import SharedLLMClient
        client = SharedLLMClient()
        if not client.is_available():
            if wants_sse():
                return sse_response(sse_blocking_events(
                    lambda: {
                        'success': True,
                        'optimized_text': text,
                        'content': text,
                    },
                    start_message='正在整理语音文本...'
                ))
            return jsonify({'success': True, 'optimized_text': text})
            
        system_prompt = """你是一个语音转文字（STT）优化助手。
你的任务是将一段可能有语音识别错误（如同音字错误、中英混杂标点缺失、没有断句）的粗糙口语文本，整理为通顺、排版正确、带合适中文标点的自然文本。

优化规则：
1. 【仅修正语音识别错误和错别字】：例如将 "大小安" 修正为 "大小n"，"目标之K" 修正为 "目标值k"，"在输入" 修正为 "再输入"，"最后输出目标时" 修正为 "最后输出目标值"。
2. 【补充缺失的标点】：合理添加逗号（，）、句号（。）、顿号（、）、问号（？）等中文标点。
3. 【保持原意和口语化语气】：绝对不要重写、扩写或改变用户的原意和口语叙述节奏。只做最小程度的纠错和标点补充。
4. 【直接输出结果】：只返回优化后的文本，不要输出任何解释或多余的文字。"""

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"请优化以下语音识别文本：\n{text}"}
        ]

        if wants_sse():
            def stream_optimized_text():
                yield sse_event({
                    'type': 'start',
                    'message': '正在整理语音文本...'
                })
                chunks = []
                try:
                    for chunk in client.chat_stream(
                        messages,
                        temperature=0.2,
                        max_tokens=300,
                        request_kind="stt",
                    ):
                        if not chunk:
                            continue
                        value = str(chunk)
                        remaining = 20000 - streamed_chars
                        if remaining <= 0:
                            break
                        value = value[:remaining]
                        if not value:
                            break
                        streamed_chars += len(value)
                        chunks.append(value)
                        yield sse_event({'type': 'delta', 'content': value})

                    optimized_text = (''.join(chunks).strip() or text)[:20000]
                    if ((optimized_text.startswith('"') and optimized_text.endswith('"')) or
                            (optimized_text.startswith('“') and optimized_text.endswith('”'))):
                        optimized_text = optimized_text[1:-1]
                    optimized_text = optimized_text[:20000]
                    yield sse_event({
                        'type': 'done',
                        'done': True,
                        'content': optimized_text,
                        'optimized_text': optimized_text,
                    })
                except Exception as stream_error:
                    yield sse_event({
                        'type': 'error',
                        'error': 'STT_OPTIMIZE_FAILED',
                        'message': '语音文本整理失败',
                    })

            return sse_response(stream_optimized_text())
        
        optimized_text = client.chat(
            messages, temperature=0.2, max_tokens=300, request_kind="stt"
        )
        if optimized_text:
            optimized_text = str(optimized_text).strip()
            # 移除可能的多余包围引号
            if optimized_text.startswith('"') and optimized_text.endswith('"'):
                optimized_text = optimized_text[1:-1]
            elif optimized_text.startswith('“') and optimized_text.endswith('”'):
                optimized_text = optimized_text[1:-1]
            return jsonify({'success': True, 'optimized_text': optimized_text[:20000]})
        else:
            return jsonify({'success': True, 'optimized_text': text})
    except Exception:
        current_app.logger.exception('STT优化失败')
        return jsonify({'success': True, 'optimized_text': text})


@thinking.route('/api/stt/transcribe', methods=['POST'])
@login_required
@student_required
def stt_transcribe():
    """接收上传的录音文件，调用大模型（Whisper 或 GLM-ASR-2512）识别为文本并自动润色纠错"""
    temp_path = None
    try:
        _, voice_error = _voice_input_guard(request.form.get('session_id'))
        if voice_error:
            return voice_error
        if 'file' not in request.files:
            return jsonify({'error': '未包含音频文件'}), 400
            
        file = request.files['file']
        if file.filename == '':
            return jsonify({'error': '文件名为空'}), 400
        
        # 确保临时上传目录存在
        upload_dir = os.path.join(current_app.root_path, 'uploads', 'audio')
        os.makedirs(upload_dir, exist_ok=True)
        
        # 保存为临时文件
        ext = os.path.splitext(file.filename)[1].lower() or '.webm'
        allowed_extensions = {
            '.webm', '.wav', '.mp3', '.m4a', '.mp4', '.ogg', '.oga',
            '.flac', '.aac', '.3gp', '.mpeg', '.mpga',
        }
        if ext not in allowed_extensions:
            return jsonify({'error': '不支持的音频格式'}), 415
        try:
            validate_upload(file, max_bytes=10 * 1024 * 1024)
        except UploadValidationError as exc:
            return jsonify({'error': str(exc)}), exc.status_code
        filename = f"{uuid.uuid4()}{ext}"
        temp_path = os.path.join(upload_dir, filename)
        file.save(temp_path)
        if os.path.getsize(temp_path) > 10 * 1024 * 1024:
            return jsonify({'error': '音频文件不能超过 10 MB'}), 413
        
        from services.llm_client import SharedLLMClient
        client = SharedLLMClient()
        if not client.is_available():
            return jsonify({'error': '大模型客户端不可用'}), 503
            
        provider = client.provider
        raw_text = ""
        
        # 1. 音频转文字 (ASR)
        with open(temp_path, 'rb') as audio_file:
            if provider == 'openai':
                response = client._client.audio.transcriptions.create(
                    model="whisper-1",
                    file=audio_file
                )
                raw_text = getattr(response, 'text', '') or getattr(response, 'transcript', '') or str(response)
            elif provider == 'zhipu':
                response = client._client.audio.transcriptions.create(
                    model="glm-asr-2512",
                    file=audio_file
                )
                raw_text = getattr(response, 'text', '') or getattr(response, 'transcript', '') or str(response)
                
        raw_text = str(raw_text or '').strip()[:20000]
        if not raw_text:
            return jsonify({'success': True, 'text': ''})
            
        # 2. 润色纠错
        system_prompt = """你是一个语音转文字（STT）优化助手。
你的任务是将一段可能有语音识别错误（如同音字错误、中英混杂标点缺失、没有断句）的粗糙口语文本，整理为通顺、排版正确、带合适中文标点的自然文本。

优化规则：
1. 【仅修正语音识别错误和错别字】：例如将 "大小安" 修正为 "大小n"，"目标之K" 修正为 "目标值k"，"在输入" 修正为 "再输入"，"最后输出目标时" 修正为 "最后输出目标值"。
2. 【补充缺失的标点】：合理添加逗号（，）、句号（。）、顿号（、）、问号（？）等中文标点。
3. 【保持原意和口语化语气】：绝对不要重写、扩写或改变用户的原意和口语叙述节奏。只做最小程度 of 纠错和标点补充。
4. 【直接输出结果】：只返回优化后的文本，不要输出任何解释或多余的文字。"""

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"请优化以下语音识别文本：\n{raw_text}"}
        ]
        
        optimized_text = client.chat(
            messages, temperature=0.2, max_tokens=300, request_kind="stt"
        )
        if optimized_text:
            optimized_text = str(optimized_text).strip()
            if optimized_text.startswith('"') and optimized_text.endswith('"'):
                optimized_text = optimized_text[1:-1]
            elif optimized_text.startswith('“') and optimized_text.endswith('”'):
                optimized_text = optimized_text[1:-1]
            return jsonify({'success': True, 'text': optimized_text[:20000]})
            
        return jsonify({'success': True, 'text': raw_text})
        
    except Exception:
        current_app.logger.exception('音频识别失败')
        return jsonify({'error': '音频识别失败，请稍后重试'}), 500
    finally:
        # 清理临时文件
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass


# ============================================================
# API: 阶段3 — 费曼教学
# ============================================================

@thinking.route('/api/stage3/chat', methods=['POST'])
@login_required
@student_required
def stage3_teacher_chat():
    """费曼阶段 — 老师Agent对话"""
    try:
        return _dispatch_stage3_chat(AgentRole.TEACHER_AGENT)
    except LearningCaptureConflict:
        return _stage3_capture_conflict()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('阶段3老师Agent对话失败')
        return jsonify({'error': '服务暂时不可用'}), 500


@thinking.route('/api/stage3/forum/message', methods=['POST'])
@login_required
@student_required
def stage3_forum_message():
    """费曼阶段 — 论坛式显式目标对话"""
    try:
        return _dispatch_stage3_chat()
    except LearningCaptureConflict:
        return _stage3_capture_conflict()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('阶段3论坛对话失败')
        return jsonify({'error': '服务暂时不可用'}), 500


@thinking.route('/api/stage3/forum/trace', methods=['POST'])
@login_required
@student_required
def stage3_forum_trace():
    """费曼阶段 — 本地开发者安全追踪"""
    if not (
        (current_app.debug or current_app.testing)
        and _request_is_local()
    ):
        return jsonify({
            'error': '非开发环境，拒绝访问该调试接口',
            'error_code': 'DEV_TRACE_DISABLED',
        }), 403

    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': '请求数据格式不正确'}), 400
    session_id = data.get('session_id')
    thinking_session = ThinkingSession.query.get(session_id)
    if not thinking_session or thinking_session.student_id != current_user.student_id:
        return _stage3_runtime_error_response('SESSION_NOT_FOUND')

    return jsonify({
        'success': True,
        'session_id': thinking_session.id,
        'trace': _stage3_trace_entries(thinking_session.id),
    })


@thinking.route('/api/stage3/teach', methods=['POST'])
@login_required
@student_required
def stage3_student_teach():
    """费曼阶段 — 教坏学生对话"""
    try:
        return _dispatch_stage3_chat(AgentRole.STUDENT_AGENT)
    except LearningCaptureConflict:
        return _stage3_capture_conflict()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('阶段3学生Agent对话失败')
        return jsonify({'error': '服务暂时不可用'}), 500


@thinking.route('/api/stage3/write_code', methods=['POST'])
@login_required
@student_required
def stage3_write_code():
    """费曼阶段 — 坏学生尝试写代码（带陷阱）"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        start_message = '小明Agent正在准备一份待检查代码...'
        ts, runtime, error_code = _stage3_runtime(data, defer_runtime=wants_sse())
        if error_code:
            return _stage3_validation_response(_stage3_runtime_error_response(error_code), start_message)
        if _uses_adaptive_32_path(ts):
            return jsonify({
                'error': '当前路线先验证思路，验证通过后将在阶段二完成程序构建',
                'error_code': 'IDEA_VALIDATION_ONLY',
            }), 409
        request_id = _request_id(data)
        turn, created = _start_guided_turn(
            ts, request_id, channel='feynman_example', question=None, stage=3,
        )
        if not created and turn.status == 'generating':
            return jsonify({'error': '请求仍在处理中，请稍后重试'}), 409
        turn_id = turn.id

        def work(ts, runtime):
            completed = _stage3_request_result(ts.id, request_id)
            if completed is not None:
                return _stage3_payload_with_goal(completed.to_public_dict(), ts, runtime)
            result = runtime.generate_buggy_attempt(request_id=request_id, enforce_ready=True)
            if result.success:
                completed = _stage3_request_result(ts.id, request_id)
                if completed is not None:
                    return _stage3_payload_with_goal(completed.to_public_dict(), ts, runtime)
            return _stage3_payload_with_goal(result.to_public_dict(), ts, runtime)

        if wants_sse():
            return _stage3_stream_response(
                lambda: _streamed_stage3_reply(turn_id, data, work),
                start_message, turn_id=turn_id,
            )
        return jsonify(_record_stage3_reply(turn_id, lambda: work(ts, runtime)))
    except LearningCaptureConflict:
        return _stage3_capture_conflict()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('阶段3代码生成失败')
        return jsonify({'error': '服务暂时不可用'}), 500


def _replay_completed_fix(ts, request_id, fixed_code):
    if not _stage3_completion_is_verified(ts) or not can_access_assignment(ts.assignment, current_user):
        return None
    passed = _stage3_completion_event(ts.id)
    if passed.get('source') != 'validated_evaluation' or passed.get('request_id') != request_id:
        return None
    prior = AIChatTurn.query.filter_by(
        student_id=ts.student_id, attempt_id=ts.attempt_id, channel='feynman_fix',
        request_id=_capture_request_id(request_id), status='completed',
    ).first()
    if not prior or not prior.code_version or prior.code_version.source_code != fixed_code:
        return None
    result = _stage3_request_result(ts.id, request_id)
    if result and result.success and result.public_content.get('correct') is True:
        return _stage3_payload_with_goal(result.to_public_dict(), ts)
    return None


@thinking.route('/api/stage3/fix_code', methods=['POST'])
@login_required
@student_required
def stage3_fix_code():
    """费曼阶段 — 学生帮坏学生修复代码"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        fixed_code = data.get('fixed_code', '')
        if not isinstance(fixed_code, str):
            return jsonify({'error': '修复后的代码格式不正确'}), 400
        if len(fixed_code) > 200000:
            return jsonify({'error': '代码不能超过 200000 个字符'}), 413
        start_message = '老师Agent正在验证你的修复...'
        ts, runtime, error_code = _stage3_runtime(data, defer_runtime=wants_sse())
        request_id = _request_id(data)
        if error_code == 'STAGE3_NOT_ACTIVE' and data.get('request_id'):
            payload = _replay_completed_fix(ts, request_id, fixed_code)
            if payload:
                return _stage3_stream_response(lambda: payload, start_message) if wants_sse() else jsonify(payload)
        if error_code:
            return _stage3_validation_response(_stage3_runtime_error_response(error_code), start_message)
        if not fixed_code.strip():
            return jsonify({'error': '请提交修复内容'}), 400
        if _uses_adaptive_32_path(ts):
            return jsonify({
                'error': '当前路线不在阶段三提交代码，请先完成思路问答',
                'error_code': 'IDEA_VALIDATION_ONLY',
            }), 409
        turn, created = _start_guided_turn(
            ts, request_id, channel='feynman_fix', question=None, stage=3, code=fixed_code,
        )
        if not created and turn.status == 'generating':
            return jsonify({'error': '请求仍在处理中，请稍后重试'}), 409
        turn_id = turn.id

        attempt_id = ts.attempt_id

        def validate_fix_owner(ts):
            # The model may have taken long enough for another tab to restart.
            # Check ownership before the runtime emits stage_pass or mutates ts.
            get_attempt(ts.student_id, ts.assignment_id, expected_attempt_id=attempt_id)
            active = lock_guided_session(ts.id)
            owner = db.session.get(AIChatTurn, turn_id, populate_existing=True, with_for_update=True)
            if (not _stage3_session_is_active(active) or active.attempt_id != attempt_id
                    or not owner or owner.status != 'generating' or owner.attempt_id != attempt_id):
                raise LearningCaptureConflict('修复请求已失效，请同步状态')

        def work(ts, runtime):
            store = getattr(getattr(runtime, 'memory', None), 'event_store', None)
            if isinstance(store, SqlAlchemyEventStore):
                store.defer_after_claim = True
                runtime.callbacks.persist_session = db.session.add
                if created:
                    runtime.callbacks.before_fix_commit = lambda: validate_fix_owner(ts)
            result = runtime.evaluate_fix(fixed_code, request_id=request_id)
            if result.success and result.public_content.get('correct') is True:
                if not created:
                    raise LearningCaptureConflict('修复请求已失效，请同步状态')
                close_guided_intervals(ts)
                _attach_review_version(ts, _review_preset(ts, ts.assignment.thinking_preset))
                if 'total_time_seconds' in data and not ts.total_time_seconds:
                    ts.total_time_seconds = min(86400, max(0, _safe_int(data['total_time_seconds'])))
                _record_demo_guided_submission(ts)
            return _stage3_payload_with_goal(result.to_public_dict(), ts, runtime)

        if wants_sse():
            return _stage3_stream_response(
                lambda: _streamed_stage3_reply(turn_id, data, work),
                start_message, turn_id=turn_id,
            )
        return jsonify(_record_stage3_reply(turn_id, lambda: work(ts, runtime)))
    except LearningCaptureConflict:
        return _stage3_capture_conflict()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('阶段3代码修复评估失败')
        return jsonify({'error': '服务暂时不可用'}), 500


@thinking.route('/api/complete_session', methods=['POST'])
@login_required
@student_required
def complete_session():
    """手动标记完成（用于阶段3判定通过后）"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        session_id = data.get('session_id')
        total_time = max(
            0,
            min(86400, _safe_int(data.get('total_time_seconds'), 0)),
        )

        ts = ThinkingSession.query.get(session_id)
        if not ts or ts.student_id != current_user.student_id:
            return jsonify({'error': '会话不存在'}), 403
        assignment = Assignment.query.get(ts.assignment_id)
        if not assignment or not can_access_assignment(assignment, current_user):
            return jsonify({'error': '无权访问该作业'}), 403
        if not _stage3_completion_is_verified(ts):
            return jsonify({
                'error': '阶段3尚未通过服务端完成校验',
                'error_code': 'STAGE3_COMPLETION_NOT_VERIFIED',
            }), 409

        if not ts.total_time_seconds and 'total_time_seconds' in data:
            ts.total_time_seconds = total_time

        _record_demo_guided_submission(ts)

        db.session.commit()

        return jsonify({'success': True, 'session_lifecycle': session_lifecycle_payload(ts)})

    except Exception:
        current_app.logger.exception('完成学习会话失败')
        return jsonify({'error': '完成学习会话失败，请稍后重试'}), 500


# ============================================================
# API: 预设生成（内部调用）
# ============================================================

@thinking.route('/api/generate_preset', methods=['POST'])
@login_required
@teacher_required
def api_generate_preset():
    """手动触发预设生成（用于测试或老师手动触发）"""
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        assignment_id = data.get('assignment_id')
        reference_code = data.get('reference_code', '')
        if not isinstance(assignment_id, int) or assignment_id <= 0:
            return jsonify({'error': '作业ID格式不正确'}), 400
        if not isinstance(reference_code, str) or len(reference_code) > 200000:
            return jsonify({'error': '参考代码格式不正确或过长'}), 400

        assignment = Assignment.query.get(assignment_id)
        if not assignment:
            return jsonify({'error': '作业不存在'}), 404
        if not can_manage_assignment(assignment, current_user):
            return jsonify({'error': '无权重新生成该作业的学习数据'}), 403
        demo_assignment = _demo_guided_assignment(assignment_id)

        # 检查是否已有预设
        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=assignment_id).first()
        if not preset:
            preset = AssignmentThinkingPreset(assignment_id=assignment_id)
            db.session.add(preset)

        if student_status(preset) != 'ready':
            preset.status = 'generating'
            preset.updated_at = dt.utcnow()
        db.session.commit()

        if wants_sse():
            def stream_preset():
                active_preset = preset
                yield sse_event({
                    'type': 'start',
                    'message': '正在生成学习预设，请稍候...'
                })
                try:
                    yield sse_event({
                        'type': 'status',
                        'message': '正在生成参考代码、关键步骤和练习题...'
                    })
                    result = generate_preset(
                        assignment.title,
                        assignment.description or ''
                    )
                    _apply_generated_preset(active_preset, result)
                    preset_status_error = None
                except Exception as gen_err:
                    print(f"预设生成失败: {gen_err}")
                    traceback.print_exc()
                    if demo_assignment:
                        active_preset = ensure_demo_guided_preset(demo_assignment)
                        preset_status_error = None
                    else:
                        generation_failed(active_preset)
                        current_app.logger.exception('预设生成失败 assignment_id=%s', assignment_id)
                        preset_status_error = active_preset.error_message
                db.session.commit()
                yield sse_event({
                    'type': 'done',
                    'done': True,
                    'success': active_preset.status == 'ready' and not preset_status_error,
                    'status': active_preset.status,
                    'error': preset_status_error,
                })

            return sse_response(stream_preset())

        try:
            result = generate_preset(
                assignment.title,
                assignment.description or ''
            )
            _apply_generated_preset(preset, result)

        except Exception as gen_err:
            print(f"预设生成失败: {gen_err}")
            traceback.print_exc()
            if demo_assignment:
                # 演示作业已有确定性的本地教学预设。真实 AI 重生成失败
                # 时恢复它，避免进入会再次投递正式任务的 failed 状态。
                preset = ensure_demo_guided_preset(demo_assignment)
                preset_status_error = None
            else:
                generation_failed(preset)
                current_app.logger.exception('预设生成失败 assignment_id=%s', assignment_id)
                preset_status_error = preset.error_message
        else:
            preset_status_error = preset.error_message

        db.session.commit()

        return jsonify({
            'success': preset.status == 'ready' and not preset_status_error,
            'status': student_status(preset),
            'error': preset_status_error
        })

    except Exception:
        current_app.logger.exception('生成预设API失败')
        db.session.rollback()
        return jsonify({'error': '预设生成失败，请稍后重试'}), 500


@thinking.route('/api/preset_status/<int:assignment_id>', methods=['GET'])
@login_required
@student_required
def preset_status(assignment_id):
    """轮询预设状态"""
    try:
        assignment = Assignment.query.get(assignment_id)
        if not assignment:
            return jsonify({'status': 'not_found'}), 404
        if not can_access_assignment(assignment, current_user):
            return jsonify({'error': '无权访问该作业'}), 403
        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=assignment_id).first()
        preset = _check_and_trigger_stale_preset(preset, assignment_id)
        if not preset:
            return jsonify({'status': 'not_found'})
            
        status = student_status(preset)
        return jsonify({
            'status': status,
            'error': '学习数据不完整或生成失败，请联系教师重新生成' if status == 'failed' else None,
        })
    except Exception as e:
        current_app.logger.exception('查询学习预设状态失败 assignment_id=%s', assignment_id)
        return jsonify({'error': '查询预设状态失败，请稍后重试'}), 500


@thinking.route('/api/retry_preset/<int:assignment_id>', methods=['POST'])
@login_required
def retry_preset(assignment_id):
    """重新尝试生成预设（异步）"""
    try:
        demo_assignment = _demo_guided_assignment(assignment_id)
        if demo_assignment:
            if (
                not current_user.is_authenticated
                or current_user.usertype != '学生'
                or not getattr(current_user, 'is_demo', False)
            ):
                return jsonify({'error': '无权重置演示预设'}), 403
            preset = ensure_demo_guided_preset(demo_assignment)
            db.session.commit()
            return jsonify({'success': True, 'status': 'ready', 'demo': True})

        assignment = Assignment.query.get(assignment_id)
        if not assignment:
            return jsonify({'error': '作业不存在'}), 404
        if not can_manage_assignment(assignment, current_user):
            return jsonify({'error': '仅作业负责教师可以重新生成学习数据'}), 403

        from utils.async_tasks import add_generate_preset_task, task_manager

        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=assignment_id).first()
        if request.form.get('from_teacher_list') == '1':
            # A manual refresh keeps the previous validated version readable
            # until the worker has validated the replacement.
            if student_status(preset) == 'generating':
                flash('学习数据正在生成，请勿重复提交。', 'info')
            elif task_manager.is_running and add_generate_preset_task(assignment_id, force=True):
                flash('已提交学习数据生成任务，稍后刷新查看结果。', 'info')
            else:
                flash('后台服务未启动或队列已满，请稍后重试。', 'warning')
            return redirect(url_for('assignments.teacher_assignments'))

        if not preset:
            preset = AssignmentThinkingPreset(assignment_id=assignment_id)
            db.session.add(preset)
            
        preset.status = 'generating'
        preset.updated_at = dt.utcnow()
        preset.error_message = None
        db.session.commit()
        
        if add_generate_preset_task(assignment_id) is None:
            generation_failed(preset)
            db.session.commit()
            return jsonify({'error': '后台任务队列已满，请稍后重试', 'status': preset.status}), 503
        
        return jsonify({'success': True})
    except Exception:
        current_app.logger.exception('重试学习预设失败 assignment_id=%s', assignment_id)
        db.session.rollback()
        return jsonify({'error': '重试预设失败，请稍后重试'}), 500


# ============================================================
# API: 老师查看学习日志
# ============================================================

@thinking.route('/api/session/<int:session_id>/status')
@login_required
def get_session_status(session_id):
    """Return a safe lifecycle projection for the student or an authorized teacher."""
    thinking_session = db.session.get(ThinkingSession, session_id)
    if not thinking_session or not can_view_session(current_user, thinking_session):
        # Keep missing and unauthorized sessions on the same response path so
        # this new endpoint does not reveal that a session id exists.
        return jsonify({'error': '会话不存在或无权访问'}), 403

    lifecycle = session_lifecycle_payload(thinking_session)
    return jsonify({'success': True, 'session': lifecycle})

@thinking.route('/api/session/<int:session_id>/log')
@login_required
def get_session_log(session_id):
    """获取学习会话日志（老师/管理员用）"""
    try:
        ts = db.session.get(ThinkingSession, session_id)
        if ts is None:
            return jsonify({'error': '学习会话不存在'}), 404
        if not can_access_thinking_session(ts, current_user):
            return jsonify({'error': '无权查看'}), 403

        logs = ThinkingStageLog.query.filter_by(session_id=session_id)\
            .order_by(
                ThinkingStageLog.created_at.asc(), ThinkingStageLog.id.asc()
            ).all()
        logs = _stable_event_order(logs)
        companion_contents = _companion_log_contents(logs, ts.student_id)

        return jsonify({
            'success': True,
            'session': ts.to_summary_dict(),
            'logs': [{
                'id': log.id,
                'stage': log.stage,
                'event_type': log.event_type,
                'role': log.role,
                'content': companion_contents.get(log.id, log.content),
                'metadata': {key: value for key, value in log.get_metadata().items()
                             if key != 'review_preset'},
                'created_at': log.created_at.strftime('%Y-%m-%d %H:%M:%S')
            } for log in logs]
        })

    except Exception:
        current_app.logger.exception('读取学习会话日志失败 session_id=%s', session_id)
        return jsonify({'error': '读取学习日志失败，请稍后重试'}), 500


@thinking.route('/api/assignment/<int:assignment_id>/sessions')
@login_required
def get_assignment_sessions(assignment_id):
    """获取某作业的所有学习会话（老师用）"""
    assignment = Assignment.query.get_or_404(assignment_id)
    if not current_user.is_admin and not current_user.is_teacher:
        return jsonify({'error': '无权查看'}), 403
    if not can_access_assignment(assignment, current_user):
        return jsonify({'error': '无权查看'}), 403

    sessions = ThinkingSession.query.filter_by(assignment_id=assignment_id)\
        .order_by(ThinkingSession.started_at.desc()).all()
    activity_by_session = latest_session_activity([item.id for item in sessions])
    lifecycle_filter = str(request.args.get('lifecycle_status') or '').strip().lower()
    if lifecycle_filter not in LIFECYCLE_STATUSES:
        lifecycle_filter = None

    summaries = []
    for item in sessions:
        lifecycle = session_lifecycle_payload(
            item,
            last_activity_at=activity_by_session.get(item.id),
        )
        if lifecycle_filter and lifecycle['status'] != lifecycle_filter:
            continue
        summary = item.to_summary_dict()
        summary.update({
            'lifecycle_status': lifecycle['status'],
            'progress_percent': lifecycle['progress_percent'],
            'stage_label': lifecycle['stage_label'],
            'next_action': lifecycle['next_action'],
            'last_activity_at': lifecycle['last_activity_at'],
            'elapsed_seconds': lifecycle['elapsed_seconds'],
            'elapsed_source': lifecycle['elapsed_source'],
            'lifecycle': lifecycle,
        })
        summaries.append(summary)

    return jsonify({
        'success': True,
        'sessions': summaries,
    })


@thinking.route('/assignment/<int:assignment_id>/sessions/view')
@login_required
def assignment_sessions_view(assignment_id):
    """Read-only teacher view of the session lifecycle projection."""
    if not (current_user.is_admin or current_user.is_teacher):
        flash_message = '您没有权限访问此页面'
        # Keep this page consistent with the other teacher-only dashboard
        # pages without changing the existing JSON endpoint's behavior.
        from flask import redirect, url_for, flash
        flash(flash_message, 'danger')
        return redirect(url_for('main.home'))

    assignment = Assignment.query.get_or_404(assignment_id)
    if not can_view_assignment(current_user, assignment):
        abort(403)
    sessions = ThinkingSession.query.filter_by(assignment_id=assignment_id).options(
        joinedload(ThinkingSession.student),
        joinedload(ThinkingSession.assignment),
    ).order_by(ThinkingSession.started_at.desc()).all()
    activity_by_session = latest_session_activity([item.id for item in sessions])
    lifecycle_filter = str(request.args.get('lifecycle_status') or '').strip().lower()
    if lifecycle_filter not in LIFECYCLE_STATUSES:
        lifecycle_filter = None

    rows = []
    for item in sessions:
        if not can_view_session(current_user, item):
            continue
        lifecycle = session_lifecycle_payload(
            item,
            last_activity_at=activity_by_session.get(item.id),
        )
        if lifecycle_filter and lifecycle['status'] != lifecycle_filter:
            continue
        student = item.student
        rows.append({
            'student_name': (
                getattr(student, 'full_name', None)
                or getattr(student, 'username', None)
                or item.student_id
            ),
            'student_id': item.student_id,
            'lifecycle': lifecycle,
        })

    return render_template(
        'thinking/session_overview.html',
        assignment=assignment,
        sessions=rows,
        lifecycle_filter=lifecycle_filter,
        lifecycle_statuses=LIFECYCLE_STATUSES,
    )


# ============================================================
# 辅助函数
# ============================================================

def _log_event(session_id: int, stage: int, event_type: str,
               role: str, content: str, metadata: dict = None):
    """记录交互日志"""
    log = ThinkingStageLog(
        session_id=session_id,
        stage=stage,
        event_type=event_type,
        role=role,
        content=content,
        metadata_json=json.dumps(metadata, ensure_ascii=False) if metadata else None
    )
    db.session.add(log)
    return log


def _serialize_preset(preset: AssignmentThinkingPreset) -> dict:
    """序列化学生可见的预设数据，不把判题答案下发到浏览器。"""
    if not preset:
        return {}

    # 只读取已有的算法简述。学生加载页面不能借此创建线程、写数据库或
    # 触发隐藏的 AI 请求；教师的明确生成入口负责维护旧预设。
    algorithm_summary = preset.get_algorithm_summary()

    difficulty = preset.get_difficulty_config() or {}
    guided_questions = _stage1_questions(preset)

    public_difficulty = {
        'feynman_rounds': _safe_int(difficulty.get('feynman_rounds'), 3),
        'student_persona': str(difficulty.get('student_persona') or 'curious')[:40],
        'code_complexity': _safe_int(difficulty.get('code_complexity'), 0),
        'guided_questions': guided_questions,
    }

    # 正确答案、答案解释和完整正确代码行只留在服务端用于判题。
    # 之前直接返回 get_quiz_steps()，学生可在 DevTools 中读取答案并秒过。
    quiz_steps = []
    for raw_step in available_quiz(preset):
        if not isinstance(raw_step, dict):
            continue
        step_type = str(raw_step.get('type') or '').strip()
        if step_type not in {'choice', 'fill', 'fill_blank'}:
            continue
        step_id = raw_step.get('step_id')
        if step_id is None:
            continue
        public_step = {
            'step_id': str(step_id),
            'type': step_type,
            'question': str(raw_step.get('question') or '')[:1000],
            'part_name': str(raw_step.get('part_name') or '核心程序')[:100],
            'indent': max(0, min(3, _safe_int(raw_step.get('indent'), 0))),
        }
        if step_type == 'choice':
            public_step['preview_as_note'] = raw_step.get('preview_as_note') is True
            public_step['options'] = [
                str(option)[:500]
                for option in (raw_step.get('options') or [])
                if isinstance(option, str)
            ][:8]
        else:
            for field in ('context_before', 'context_after', 'blank_hint'):
                public_step[field] = str(raw_step.get(field) or '')[:1000]
        for field in ('part_header', 'part_footer'):
            public_step[field] = str(raw_step.get(field) or '')[:2000]
        quiz_steps.append(public_step)

    return {
        'key_steps': preset.get_key_steps(),
        'quiz_steps': quiz_steps,
        'quiz_version': _quiz_version(preset),
        'difficulty': public_difficulty,
        'algorithm_summary': algorithm_summary,
        'guided_questions': guided_questions,
        'status': student_status(preset)
    }


def _lazy_backfill_summary(preset: AssignmentThinkingPreset):
    """为缺少 algorithm_summary 的旧预设惰性生成算法简述"""
    from utils.thinking_ai import SharedLLMClient
    client = SharedLLMClient()
    if not client.is_available():
        return

    assignment = preset.assignment
    if not assignment:
        return

    prompt = f"""你是一位数据结构与算法课程的教师。请根据以下编程题目和标准答案代码，
用简洁的自然语言为学生编写一段"算法简述"。

要求：用2~4个编号步骤描述核心流程，使用自然语言，不要包含代码，100~250字。
直接输出"算法流程："开头的内容。

题目：{assignment.title}
描述：{(assignment.description or '')[:500]}

标准答案代码：
{preset.reference_code[:1500]}"""

    response = client.chat(
        [{"role": "system", "content": "你是数据结构课程教师，善于用简洁的自然语言总结算法流程。"},
         {"role": "user", "content": prompt}],
        temperature=0.3, max_tokens=600, request_kind="background"
    )
    if response and response.strip():
        preset.algorithm_summary = response.strip()
        db.session.commit()
        current_app.logger.info(f"已为作业 {preset.assignment_id} 惰性回填算法简述")


@thinking.route('/api/debug/jump_stage', methods=['POST'])
@login_required
@student_required
def debug_jump_stage():
    """Local development-only stage shortcut."""
    try:
        if not (
            (current_app.debug or current_app.testing)
            and _request_is_local()
        ):
            return jsonify({'error': '非本机调试环境，拒绝访问该接口'}), 403

        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        session_id = data.get('session_id')
        target_stage = data.get('stage')

        ts = ThinkingSession.query.get(session_id)
        if not ts or ts.student_id != current_user.student_id:
            return jsonify({'error': '会话不存在'}), 403

        if target_stage == 1:
            ts.current_stage = 1
            ts.stage1_score = None
            ts.stage1_description = None
            ts.stage2_block_order = None
            ts.stage2_completed = False
            ts.stage3_completed = False
            ts.status = 'in_progress'
        elif target_stage == 2:
            ts.current_stage = 2
            ts.stage1_score = 100
            ts.stage1_description = "【开发者调试跳过阶段一】"
            ts.stage2_block_order = None
            ts.stage2_completed = False
            ts.stage3_completed = False
            ts.status = 'in_progress'
        elif target_stage == 3:
            ts.current_stage = 3
            ts.stage1_score = 100
            ts.stage1_description = "【开发者调试跳过阶段一】"
            ts.stage2_completed = True
            ts.stage3_completed = False
            ts.status = 'in_progress'
        elif target_stage == 4:  # Completed
            ts.current_stage = 3
            ts.stage1_score = 100
            ts.stage1_description = "【开发者调试跳过阶段一】"
            ts.stage2_completed = True
            ts.stage3_completed = True
            ts.status = 'completed'
            ts.completed_at = dt.utcnow()
            _record_demo_guided_submission(ts)

        if target_stage == 3:
            assignment = Assignment.query.get(ts.assignment_id)
            preset = AssignmentThinkingPreset.query.filter_by(
                assignment_id=ts.assignment_id,
            ).first()
            _ensure_stage3_initial_prompts(ts, assignment, preset)

        db.session.commit()
        return jsonify({'success': True, 'current_stage': ts.current_stage, 'status': ts.status})
    except Exception:
        db.session.rollback()
        current_app.logger.exception('调试阶段跳转失败')
        return jsonify({'error': '调试操作失败，请稍后重试'}), 500


@thinking.route('/api/demo/jump-stage', methods=['POST'])
@login_required
@student_required
def demo_jump_stage():
    """Let an isolated public-demo student preview stages 1–3."""
    try:
        run_id = current_demo_run_id()
        if (
            not run_id
            or not getattr(current_user, 'is_demo', False)
            or getattr(current_user, 'run_id', None) != run_id
            or current_user.student_id != DEMO_STUDENT_ID
            or not is_active_demo_run(run_id)
        ):
            return jsonify({'error': '仅临时学生体验账号可使用阶段预览'}), 403

        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': '请求数据格式不正确'}), 400
        session_id = _safe_int(data.get('session_id'))
        target_stage = _safe_int(data.get('stage'))
        if not session_id or target_stage not in {1, 2, 3}:
            return jsonify({'error': '体验端只允许预览阶段一、二或三'}), 400

        thinking_session = ThinkingSession.query.filter_by(
            id=session_id,
            student_id=current_user.student_id,
        ).with_for_update().first()
        if not thinking_session:
            return jsonify({'error': '体验会话不存在'}), 403

        assignment = Assignment.query.get(thinking_session.assignment_id)
        if not is_demo_guided_assignment(assignment):
            return jsonify({'error': '该作业不支持体验阶段预览'}), 403

        thinking_session.completed_at = None
        thinking_session.status = 'in_progress'
        thinking_session.stage3_progress_high_water = 0
        thinking_session.proposed_approach = None

        if target_stage == 1:
            thinking_session.current_stage = 1
            thinking_session.learning_path = LEARNING_PATH_UNDECIDED
            thinking_session.stage1_score = None
            thinking_session.stage1_description = None
            thinking_session.stage2_block_order = None
            thinking_session.stage2_completed = False
            thinking_session.stage3_completed = False
        elif target_stage == 2:
            thinking_session.current_stage = 2
            thinking_session.learning_path = LEARNING_PATH_GUIDED
            thinking_session.stage1_score = 100
            thinking_session.stage1_description = '【体验快捷跳转：已完成阶段一】'
            thinking_session.stage2_block_order = None
            thinking_session.stage2_completed = False
            thinking_session.stage3_completed = False
        else:
            thinking_session.current_stage = 3
            thinking_session.learning_path = LEARNING_PATH_GUIDED
            thinking_session.stage1_score = 100
            thinking_session.stage1_description = '【体验快捷跳转：已完成阶段一】'
            thinking_session.stage2_completed = True
            thinking_session.stage3_completed = False
            preset = AssignmentThinkingPreset.query.filter_by(
                assignment_id=thinking_session.assignment_id,
            ).first()
            _ensure_stage3_initial_prompts(thinking_session, assignment, preset)

        db.session.commit()
        return jsonify({
            'success': True,
            'current_stage': thinking_session.current_stage,
            'status': thinking_session.status,
            'session_lifecycle': session_lifecycle_payload(thinking_session),
            **_learning_path_payload(thinking_session),
        })
    except Exception:
        db.session.rollback()
        current_app.logger.exception('体验阶段预览失败')
        return jsonify({'error': '体验阶段预览失败，请稍后重试'}), 500
