"""Deterministic, learner-aware phrasing for the Stage 3 dual-agent forum.

The helpers in this module vary only the public wording.  They deliberately do
not decide who speaks, advance coverage, or alter any Stage 3 completion gate.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping, Sequence


def _compact(value: Any, *, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


def _choose(seed: Any, label: str, options: Sequence[str]) -> str:
    if not options:
        return ""
    digest = hashlib.sha256(f"{seed}|{label}".encode("utf-8")).digest()
    index = int.from_bytes(digest[:4], "big") % len(options)
    return options[index]


def dialogue_style_profile(seed: Any) -> dict[str, str]:
    """Return a safe style hint for the model without exposing identifiers."""
    return {
        "tone": _choose(seed, "tone", (
            "像耐心同学一样自然交流",
            "简洁直接，但保留同伴感",
            "先接住学生的具体说法，再温和推进",
            "用具体场景带动对话，避免空泛套话",
        )),
        "opening_shape": _choose(seed, "opening-shape", (
            "从学生刚提到的关键词切入",
            "从一个具体输入或场景切入",
            "先指出自己具体没听懂的连接点",
            "先概括已听懂的一点，再问尚未讲清的一点",
        )),
        "variation_rule": "不要复用最近三条消息的首句或问题句式；每轮只问一个问题。",
    }


def build_teacher_welcome(
    *,
    learner_name: Any,
    assignment_title: Any,
    concept: Any,
    seed: Any,
) -> str:
    name = _compact(learner_name, limit=50) or "同学"
    title = _compact(assignment_title, limit=120) or "这道题"
    topic = _compact(concept, limit=80) or "关键步骤"
    templates = (
        "{name}，这一轮你来带着小明理解《{title}》。讲到“{topic}”卡住时直接告诉我，我只补你缺的那一块。",
        "先按你的理解往下讲，{name}。关于《{title}》，如果“{topic}”哪里拿不准，随时来问我，我会结合具体例子说明。",
        "{name}，你可以先自己教小明《{title}》。遇到“{topic}”说不清或判断不准时，我会从老师的角度帮你理顺。",
        "这一阶段由你来讲《{title}》，{name}。如果在“{topic}”上碰到卡点，把具体困惑发给我，我会直接解释原因和判断方法。",
        "{name}，先大胆把《{title}》讲给小明听。需要核对“{topic}”或某个边界时，我在这里给你补充线索和例子。",
        "接下来你是讲解者，{name}。教《{title}》时若对“{topic}”没有把握，告诉我卡在哪里，我会帮你把这一点讲透。",
    )
    return _choose(seed, "teacher-welcome", templates).format(
        name=name,
        title=title,
        topic=topic,
    )


def build_student_initial_question(
    *,
    learner_name: Any,
    assignment_title: Any,
    concept: Any,
    approach: Any,
    validation_only: bool,
    seed: Any,
) -> str:
    """Create Xiaoming's first message with exactly one focused question."""
    name = _compact(learner_name, limit=50) or "同学"
    title = _compact(assignment_title, limit=120) or "这道题"
    topic = _compact(concept, limit=80) or "题目的核心处理"
    idea = _compact(approach, limit=420)

    if validation_only and idea:
        templates = (
            "{name}，我看到了你为《{title}》选的思路：“{idea}”。我想先弄清它最关键的第一步，你会怎么讲给我听？",
            "{name}，我们就按你给《{title}》写的这条思路来验证：“{idea}”。它从输入到结果的核心连接是什么？",
            "{name}，你打算用这条思路完成《{title}》：“{idea}”。如果先只讲“{topic}”，你会怎样说明它为什么可行？",
            "{name}，我先不换别的解法，就跟着你对《{title}》的想法走：“{idea}”。你会先用哪个具体例子让我理解它？",
            "{name}，你对《{title}》的方案是：“{idea}”。为了确认它能写成程序，我们先检查哪一个核心步骤？",
            "{name}，我想认真听懂你为《{title}》提出的办法：“{idea}”。你能先把最容易出错的那一步讲清楚吗？",
        )
        label = "student-initial-validation"
    else:
        templates = (
            "{name}，我看到《{title}》里有“{topic}”，但还没弄清它和最终结果怎么连起来。你会从哪里开始给我讲？",
            "{name}，如果先不看代码，我想知道《{title}》拿到输入后究竟要完成什么。你能用一个简单例子带我理解吗？",
            "{name}，我准备跟着你学《{title}》，目前最困惑的是“{topic}”在整道题里起什么作用。你会怎么解释？",
            "{name}，读完《{title}》后，我还没把题目的要求串起来。你能先告诉我输入经过处理后应该得到什么吗？",
            "{name}，我想从一个最小的例子理解《{title}》。你会选什么输入来说明题目到底要做什么？",
            "{name}，关于《{title}》，我能认出“{topic}”这个关键词，却不知道程序要怎样围绕它展开。你会先讲哪一步？",
        )
        label = "student-initial-guided"
    return _choose(seed, label, templates).format(
        name=name,
        title=title,
        topic=topic,
        idea=idea,
    )


def build_student_probe_opening(
    target: Mapping[str, str],
    learner_name: Any,
    *,
    seed: Any,
) -> str:
    """Create a natural first question for a server-authorized probe."""
    name = _compact(learner_name, limit=50) or "同学"
    concept = _compact(target.get("concept"), limit=100) or "这道题"
    options = (
        "{name}，我对“{concept}”和整道题的联系还没理顺。你会先从哪一步讲起？",
        "{name}，看到“{concept}”时我有点不知道程序该怎么用它。你能用简单的话带我过一遍吗？",
        "{name}，如果让我复述“{concept}”，我现在还说不完整。你会用什么例子帮我理解？",
        "{name}，我想跟上你关于“{concept}”的思路，但中间的处理过程还不清楚。你能先讲最关键的一步吗？",
        "{name}，对“{concept}”我只记住了名字，还不知道它具体解决什么。你会怎么解释？",
    )
    return _choose(seed, f"student-probe-opening:{concept}", options).format(
        name=name,
        concept=concept,
    )


def build_student_probe_followup(
    target: Mapping[str, str],
    learner_name: Any,
    *,
    seed: Any,
) -> str:
    """Create one varied deterministic fallback question for the target."""
    name = _compact(learner_name, limit=50) or "同学"
    concept = _compact(target.get("concept"), limit=100) or "这个概念"
    dimension = _compact(target.get("dimension"), limit=40)
    variants = {
        "core": (
            "{name}，你刚才提到了“{concept}”，它在这道题里具体负责哪一步？",
            "{name}，我想确认自己没听偏：“{concept}”为什么是这里必需的？",
            "{name}，如果少了“{concept}”，处理过程会在哪一步出问题？",
        ),
        "edge_case": (
            "{name}，换到一个边界输入时，“{concept}”会怎样处理？",
            "{name}，我担心最小或空输入会让“{concept}”失效，这种情况该怎么判断？",
            "{name}，你能选一个容易出错的边界，带我看看“{concept}”会发生什么吗？",
        ),
        "application": (
            "{name}，你能给一个具体输入，演示“{concept}”怎样一步步起作用吗？",
            "{name}，如果把“{concept}”放进实际程序，你会在哪个位置使用它？",
            "{name}，我想把“{concept}”和输出对应起来，你会用什么例子说明？",
        ),
    }
    options = variants.get(dimension, (
        "{name}，我们换一个具体例子时，“{concept}”会怎样应用？",
        "{name}，你能从另一个角度说明“{concept}”怎样影响结果吗？",
        "{name}，如果输入发生变化，“{concept}”的处理也要跟着变吗？",
    ))
    return _choose(seed, f"student-probe-followup:{concept}:{dimension}", options).format(
        name=name,
        concept=concept,
    )
