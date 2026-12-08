from utils.agents.dialogue_style import (
    build_student_initial_question,
    build_student_probe_followup,
    build_student_probe_opening,
    build_teacher_welcome,
    dialogue_style_profile,
)


def _student_opening(seed, *, approach="", validation_only=False):
    return build_student_initial_question(
        learner_name="赵一",
        assignment_title="循环与斐波那契数列",
        concept="循环边界",
        approach=approach,
        validation_only=validation_only,
        seed=seed,
    )


def test_openings_are_stable_per_session_but_vary_across_sessions():
    first = _student_opening("session-1")
    assert first == _student_opening("session-1")

    variants = {_student_opening(f"session-{index}") for index in range(1, 13)}
    assert len(variants) >= 3
    assert all(message.startswith("赵一，") for message in variants)
    assert all(message.count("？") == 1 for message in variants)
    assert all("我还不太会" not in message for message in variants)


def test_teacher_and_student_openings_use_current_assignment_context():
    teacher = build_teacher_welcome(
        learner_name="钱二",
        assignment_title="数组去重",
        concept="下标边界",
        seed="session-2",
    )
    student = build_student_initial_question(
        learner_name="钱二",
        assignment_title="数组去重",
        concept="下标边界",
        approach="先排序，再用双指针保留不同元素",
        validation_only=True,
        seed="session-2",
    )

    assert "钱二" in teacher and "数组去重" in teacher and "下标边界" in teacher
    assert "钱二" in student and "数组去重" in student
    assert "先排序，再用双指针保留不同元素" in student
    assert student.count("？") == 1


def test_probe_wording_varies_without_changing_the_probe_target():
    target = {"concept": "循环边界", "dimension": "edge_case"}
    openings = {
        build_student_probe_opening(target, "赵一", seed=f"session-{index}")
        for index in range(1, 10)
    }
    followups = {
        build_student_probe_followup(target, "赵一", seed=f"session-{index}")
        for index in range(1, 10)
    }

    assert len(openings) >= 3
    assert len(followups) >= 2
    assert all("循环边界" in message for message in openings | followups)
    assert all(message.count("？") == 1 for message in openings | followups)


def test_style_profile_contains_only_expression_guidance():
    profile = dialogue_style_profile("session-1")

    assert set(profile) == {"tone", "opening_shape", "variation_rule"}
    assert "每轮只问一个问题" in profile["variation_rule"]
    assert "session-1" not in str(profile)
