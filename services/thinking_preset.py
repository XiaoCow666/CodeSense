"""Validation shared by the teacher, background worker and student routes."""
import hashlib
import json
import re
from datetime import datetime, timedelta

from utils.guided_cpp import comparison_key, matches_reference


def checkpoints(values):
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(s.strip() for s in values if isinstance(s, str) and s.strip()))


def quiz_items(steps, reference_code=None):
    """Validate the entire set. Never silently omit a question from either side."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
        raise ValueError("缺少有效的阶段二题目")
    result = []
    seen = set()
    for raw in steps:
        if not isinstance(raw, dict):
            raise ValueError("题目格式不正确")
        item = dict(raw)
        key = str(item.get("step_id", ""))
        if not re.fullmatch(r"[1-9][0-9]{0,8}", key) or key in seen:
            raise ValueError("题号无效或重复")
        seen.add(key)
        item["step_id"] = int(key)
        for field, limit in (("question", 1000), ("correct_answer", 2000)):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError("题干或答案不完整")
        answer = item["correct_answer"].strip()
        if item.get("type") == "choice":
            options = item.get("options")
            if (not isinstance(options, list) or not 2 <= len(options) <= 8
                    or any(not isinstance(v, str) or not v.strip() or len(v) > 500 for v in options)):
                raise ValueError("选项不完整")
            options = [v.strip() for v in options]
            if len(set(options)) != len(options) or answer not in options:
                raise ValueError("选项重复或不含标准答案")
            item["options"] = options
        elif item.get("type") in ("fill", "fill_blank"):
            before, after = (item.get(k) or "" for k in ("context_before", "context_after"))
            if any(not isinstance(v, str) or len(v) > 1000 for v in (before, after)):
                raise ValueError("填空上下文无效")
            # Older prompts used the full statement as the answer even for a subexpression.
            if ((before or after) and answer == str(item.get("code_line") or "").strip()
                    and answer.startswith(before) and answer.endswith(after)):
                answer = answer[len(before):len(answer)-len(after)].strip()
                if not answer:
                    raise ValueError("填空内容为空")
        else:
            raise ValueError("未知阶段二题型")
        item["correct_answer"] = answer
        if reference_code is not None:
            _check_reference(item, reference_code)
        result.append(item)
    return result


def _check_reference(item, reference):
    line = item.get("code_line") or ""
    if not isinstance(line, str):
        raise ValueError("完整代码行格式无效")
    answer = item["correct_answer"]
    if item["type"] == "choice":
        if item.get("preview_as_note") is True and not line:
            return
        fragment = answer
    else:
        fragment = (item.get("context_before") or "") + answer + (item.get("context_after") or "")
    if line and comparison_key(fragment) != comparison_key(line):
        raise ValueError("题目答案与完整代码行不一致，请复核")
    if not matches_reference(line or fragment, reference):
        raise ValueError("题目答案与参考代码不一致，请复核")


def preset_snapshot(preset):
    """Server-only inputs. Use the evaluated values, including legacy question fallbacks."""
    return {
        "reference_code": preset.reference_code,
        "key_steps": preset.get_key_steps(),
        "quiz_steps": preset.get_quiz_steps(),
        "difficulty_config": preset.get_difficulty_config(),
        "algorithm_summary": preset.get_algorithm_summary(),
    }


def content_version(data):
    value = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def usable(preset, *, review_only=False):
    if not preset or not (preset.reference_code or "").strip():
        return False
    if not checkpoints(preset.get_key_steps()) and not checkpoints(preset.get_difficulty_config().get("guided_questions")):
        return False
    if not review_only:
        try:
            quiz_items(preset.get_quiz_steps(), preset.reference_code)
        except ValueError:
            return False
    return True


def student_status(preset, session=None):
    if session and session.status == "completed":
        return "ready"
    if not preset:
        return "not_found"
    if (preset.status == "generating" and preset.updated_at
            and datetime.utcnow() - preset.updated_at > timedelta(minutes=10)):
        # A disconnected synchronous request may never run its stream finalizer.
        return "failed"
    if preset.status != "ready":
        return preset.status
    review = bool(session and session.current_stage == 3 and session.stage2_completed)
    return "ready" if usable(preset, review_only=review) else "failed"


def apply_generated_preset(preset, result):
    """Prepare all columns before mutating the row, so failed refreshes preserve content."""
    code = result.get("reference_code")
    concepts = checkpoints(result.get("key_steps"))
    if not isinstance(code, str) or not code.strip() or not concepts or any(len(c) > 200 for c in concepts):
        raise ValueError("参考代码或关键知识点缺失")
    fields = {
        "key_steps": concepts,
        "quiz_steps": quiz_items(result.get("quiz_steps"), code),
        "code_blocks": result.get("code_blocks", []),
        "noise_blocks": result.get("noise_blocks", []),
        "difficulty_config": result.get("difficulty_config", {}),
    }
    fields = {key: json.dumps(value, ensure_ascii=False) for key, value in fields.items()}
    preset.reference_code = code
    for name, value in fields.items():
        setattr(preset, name, value)
    preset.algorithm_summary = result.get("algorithm_summary", "")
    preset.status = "ready"
    preset.error_message = None


def generation_failed(preset):
    preserved = usable(preset)
    preset.status = "ready" if preserved else "failed"
    preset.error_message = "生成失败，已保留原有学习数据" if preserved else "学习数据不完整或生成失败，请重新生成"


def available_quiz(preset):
    if not preset or preset.status != "ready":
        return []
    try:
        return quiz_items(preset.get_quiz_steps(), preset.reference_code)
    except ValueError:
        return []
