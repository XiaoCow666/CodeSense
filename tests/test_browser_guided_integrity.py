"""Run with RUN_GUIDED_BROWSER=1, Playwright and Chrome installed. Uses no live AI."""
import os
from threading import Thread

import pytest
from werkzeug.serving import make_server

from models import AIChatTurn, AssignmentThinkingPreset, ThinkingSession, db
from services.thinking_preset import apply_generated_preset
from tests.test_guided_presets import LOGIN, REFERENCE, guided

pytestmark = pytest.mark.skipif(os.getenv("RUN_GUIDED_BROWSER") != "1", reason="optional Chrome tests")
EXPLANATION = "因为循环边界是 3，所以 i 从 1 循环到 3，包含最后一项才能得到正确的和。"


@pytest.fixture
def browser(guided):
    from playwright.sync_api import sync_playwright

    app, aid = guided
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    errors = []
    try:
        with sync_playwright() as pw:
            chrome = pw.chromium.launch(channel="chrome")
            page = chrome.new_page()
            page.set_default_timeout(15000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base + "/") else r.abort())
            page.request.post(base + "/login", form=LOGIN)
            yield app, page, f"{base}/thinking/{aid}"
            chrome.close()
            assert not errors
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def replace_quiz(app, code, step):
    with app.app_context():
        apply_generated_preset(AssignmentThinkingPreset.query.one(), dict(
            reference_code=code, key_steps=["循环边界"], quiz_steps=[dict(step_id=1, **step)],
            difficulty_config={"guided_questions": ["循环什么时候停止？"]},
        ))
        db.session.commit()


def test_description_survives_unavailable_evaluator(browser):
    app, page, url = browser
    page.goto(url)
    page.locator("#learning-path-guided").click()
    answer = page.locator("#stage-1.active .qa-answer-textarea").first
    text = "请给我一些时间，我想再研究一下。"
    answer.fill(text)
    with page.expect_response("**/thinking/api/stage1/submit") as response:
        page.locator("#stage1-submit").click()
    assert "EVALUATION_UNAVAILABLE" in response.value.text()
    page.wait_for_function("() => !document.querySelector('#stage1-submit').disabled")
    page.reload()
    assert answer.input_value() == text
    with app.app_context():
        assert ThinkingSession.query.one().current_stage == 1


def test_lost_incorrect_quiz_response(browser):
    app, page, url = browser
    replace_quiz(app, REFERENCE, dict(type="choice", question="选出包含3的循环条件",
                                      options=["i<3", "i<=3"], correct_answer="i<=3"))
    page.goto(url)
    page.locator("#learning-path-guided").click()
    page.locator("#stage-1.active .qa-answer-textarea").first.fill(EXPLANATION)
    page.locator("#stage1-submit").click()
    page.locator("#stage-2.active input[type=radio]").first.check(force=True)
    button = page.locator("#stage-2 .arena-btn-success")
    endpoint = "**/thinking/api/stage2/verify"
    sent = []

    def lose_response(route):
        sent.append(route.request.post_data_json["request_id"])
        assert route.fetch().ok
        route.abort()

    page.route(endpoint, lose_response, times=1)
    button.click()
    page.wait_for_function("() => !document.querySelector('#stage-2 .arena-btn-success').disabled")
    with page.expect_response(endpoint) as retry:
        button.click()
    assert retry.value.ok and retry.value.body()
    assert sent == [retry.value.request.post_data_json["request_id"]]
    with app.app_context():
        session = ThinkingSession.query.one()
        assert session.current_stage == 2
        assert session.logs.filter_by(event_type="verify_fail").count() == 1


def ask_about_loop(app, page):
    for question in ("输入 n 为零时循环边界应该怎么写？", "循环变量 i 为什么需要每轮递增一？",
                     "如果求和的上限变成了六，循环条件应该如何修改？",
                     "循环边界把小于等于改成小于之后，为什么最后一项会被漏掉？",
                     "如何验证循环边界是否包含最后一个数字？"):
        page.locator("#forum-input-teacher").fill(question)
        with page.expect_response("**/thinking/api/stage3/forum/message") as reply:
            page.locator("#forum-send-teacher").click()
        assert reply.value.ok and reply.value.body()
        with app.app_context():
            if ThinkingSession.query.one().stage3_completed:
                break


@pytest.mark.parametrize("reference", [False, True])
@pytest.mark.parametrize("lost", [False, True])
def test_completion_and_reload(browser, reference, lost):
    app, page, url = browser
    if lost:
        page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url)
    quiz = page.locator("#stage-2.active .quiz-fill-input")
    verify = page.locator("#stage-2 .arena-btn-success")
    if reference:
        page.locator("#learning-path-reference-button").click()
        ask_about_loop(app, page)
        quiz.wait_for()
        replace_quiz(app, "int main(){int sum=6;return 0;}", dict(
            type="fill", question="初值", correct_answer="6", context_before="int sum=", context_after=";",
        ))
        page.reload()
        quiz.fill("i<=3")
        endpoint, submit = "stage2/verify", verify
    else:
        page.locator("#learning-path-guided").click()
        page.locator("#stage-1.active .qa-answer-textarea").first.fill(EXPLANATION)
        page.locator("#stage1-submit").click()
        quiz.fill("i<=3")
        page.reload()
        assert quiz.input_value() == "i<=3"
        verify.click()
        page.locator("#stage-3.active").wait_for()
        if lost:
            page.locator("#mobile-tab-right-btn").click()
        for message in ("请小明先问我。", EXPLANATION):
            page.locator("#forum-input-student").fill(message)
            with page.expect_response("**/thinking/api/stage3/forum/message") as reply:
                page.locator("#forum-send-student").click()
            assert reply.value.ok and reply.value.body()
        fix = page.locator("#code-fix-input")
        fix.fill(REFERENCE)
        page.reload()
        fix.wait_for()
        assert fix.input_value() == REFERENCE
        endpoint, submit = "stage3/fix_code", page.locator("#code-review-section button")

    submissions = []

    def deliver(route):
        response = route.fetch()
        submissions.append(response.status)
        if lost:
            route.abort()
        else:
            route.fulfill(response=response)

    page.route("**/thinking/api/" + endpoint, deliver)
    submit.dblclick()
    page.locator("#stage-4.active").wait_for()
    page.reload()
    page.locator("#stage-4.active").wait_for()
    assert page.locator("#session-lifecycle-progress").get_attribute("aria-valuenow") == "100"
    assert submissions == [200]
    with app.app_context():
        session = ThinkingSession.query.one()
        assert session.status == "completed" and session.completed_at
        assert session.stage2_completed and session.stage3_completed
        assert AIChatTurn.query.filter_by(channel="feynman_fix", status="completed").count() == (0 if reference else 1)


@pytest.mark.parametrize("review", ["questions", "lost_code"])
def test_every_answer_required_but_one_sound_idea_can_pass_and_finish(browser, review):
    app, page, url = browser
    with app.app_context():
        preset = AssignmentThinkingPreset.query.one()
        apply_generated_preset(preset, dict(
            reference_code=REFERENCE,
            key_steps=["循环边界"] if review == "lost_code" else ["初始化变量", "循环累加", "输出结果"],
            difficulty_config={"guided_questions": ["循环从哪里开始？", "怎么求和？", "怎样避免漏掉末项？"]},
            quiz_steps=preset.get_quiz_steps(),
        ))
        db.session.commit()
    page.goto(url)
    page.locator("#learning-path-guided").click()
    page.locator("#qa-answer-1").fill("我想把这些数一个个加起来，其他还没想好。")
    page.locator("#stage1-submit").click()
    assert page.locator("#qa-answer-0:focus").count() == 1
    page.locator("#qa-answer-0").fill("1")
    page.locator("#qa-answer-2").fill("   ")
    page.locator("#stage1-submit").click()
    assert page.locator("#qa-answer-2:focus").count() == 1
    with app.app_context():
        assert ThinkingSession.query.one().stage1_score is None
    page.reload()
    assert page.locator("#qa-answer-1").input_value().startswith("我想把这些数")
    page.locator("#qa-answer-2").fill("暂时不确定。")
    page.locator("#stage1-submit").click()
    page.locator("#stage-2.active .quiz-fill-input").fill("i<=3")
    with app.app_context():
        session = ThinkingSession.query.one()
        assert session.stage1_score >= 50
        assert "【问题 2】" in session.stage1_description
        assert session.stage1_description.count("【回答】") == 3
    page.locator("#stage-2 .arena-btn-success").click()
    page.locator("#stage-3.active").wait_for()
    if review == "questions":
        ask_about_loop(app, page)
        page.locator("#stage-4.active").wait_for()
        with app.app_context():
            assert ThinkingSession.query.one().status == "completed"
        return
    chat = page.locator("#forum-input-student")
    button = page.locator("#forum-send-student")
    endpoint = "**/thinking/api/stage3/forum/message"
    chat.fill("请小明先问我。")
    with page.expect_response(endpoint) as reply:
        button.click()
    assert reply.value.ok and reply.value.body()
    chat.fill(EXPLANATION)

    def lose_result(route):
        response = route.fetch()
        route.abort()
        assert response.ok and "buggy_code" in response.text()

    page.route(endpoint, lose_result, times=1)
    button.click()
    panel = page.locator("#code-fix-input")
    panel.wait_for()
    panel.fill(REFERENCE)
    sync = page.locator("#session-status-refresh")
    with page.expect_response("**/thinking/api/session/*/status") as status:
        sync.click()
    assert status.value.ok
    page.wait_for_function("()=>!document.querySelector('#session-status-refresh').disabled")
    assert panel.input_value() == REFERENCE
    page.locator("#code-review-section button").click()
    page.locator("#stage-4.active").wait_for()
    with app.app_context():
        assert ThinkingSession.query.one().status == "completed"


def test_multiple_lost_description_responses_and_new_submission(browser):
    app, page, url = browser
    page.goto(url)
    page.locator("#learning-path-guided").click()
    answer = page.locator("#stage-1.active .qa-answer-textarea").first
    answer.fill("我不知道怎么判断循环边界。")
    button = page.locator("#stage1-submit")
    ids = []

    def deliver(route):
        ids.append(route.request.post_data_json["request_id"])
        result = route.fetch()
        assert result.ok
        if len(ids) <= 2:
            route.abort()
        else:
            route.fulfill(response=result)

    page.route("**/thinking/api/stage1/submit", deliver)
    for i in range(4):
        with page.expect_request("**/thinking/api/stage1/submit"):
            button.click()
        page.wait_for_function("()=>!document.querySelector('#stage1-submit').disabled")
        if i == 0:
            page.reload()
            answer.wait_for()
    assert len(ids) == 4 and ids[0] == ids[1] == ids[2] != ids[3]
    with app.app_context():
        assert ThinkingSession.query.one().logs.filter_by(event_type="description_submit").count() == 2
