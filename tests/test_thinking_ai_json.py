from unittest.mock import Mock

from utils.thinking_ai import (
    _generated_quiz_items, _parse_json_array, _parse_json_object, generate_preset, student_agent_write_code,
)


def test_model_json_requires_the_expected_root_type():
    assert _parse_json_object('```json\r\n{"score": 50}\r\n```') == {"score": 50}
    assert _parse_json_object('[{"score": 50}]') == {}
    assert _parse_json_object('null') == {}
    assert _parse_json_array('{"steps": []}') == []


def test_malformed_stage_three_reply_uses_local_buggy_attempt(monkeypatch):
    client = Mock()
    client.chat.return_value = '{"buggy_code": 123, "bugs": "not a list", "message": null}'
    monkeypatch.setattr('utils.thinking_ai.SharedLLMClient', lambda: client)
    reference = 'int main() { return 0; }'
    result = student_agent_write_code('返回值', [], reference, [])
    assert result['buggy_code'] and result['buggy_code'] != reference
    assert isinstance(result['bugs'][0]['description'], str)


def test_preset_generation_retries_invalid_quiz_once(monkeypatch):
    client = Mock()
    client.chat.side_effect = [
        'int main() { return 0; }',
        '{"algorithm_summary":null,"guided_questions":["程序返回什么？"]}',
        '[{"step_id":1,"type":"fill_blank","question":"填写返回值","correct_answer":"return 1;",'
        '"context_before":"int n = ","context_after":";","code_line":"return 0;"}]',
        '[{"step_id":1,"type":"fill_blank","question":"填写返回值","correct_answer":"0",'
        '"context_before":"return ","context_after":";","code_line":"return 0;"}]',
    ]
    monkeypatch.setattr('utils.thinking_ai.SharedLLMClient', lambda: client)
    result = generate_preset('返回值', '输出例题')
    assert result['quiz_steps'][0]['correct_answer'] == '0'
    assert result['algorithm_summary'].startswith('算法流程：')
    assert client.chat.call_count == 4


def test_generated_fill_uses_exact_reference_fragment_and_preserves_context():
    response = (
        '[{"step_id":1,"type":"fill_blank","question":"填写返回值","correct_answer":"return 1;",'
        '"context_before":"return ","context_after":";","code_line":"return 0;"}]'
    )
    step = _generated_quiz_items(response, 'int main() { return 0; }')[0]
    assert step['correct_answer'] == '0'
    assert step['context_before'] == 'return '
    assert step['context_after'] == ';'


def test_numbered_quiz_derives_answer_from_source():
    steps = _generated_quiz_items(
        '[{"step_id":1,"line":2,"question":"填写返回语句","explanation":"结束程序"}]',
        'int main() {\n    return 0;\n}',
    )
    assert steps[0]['correct_answer'] == steps[0]['code_line'] == 'return 0;'
    assert steps[0]['indent'] == 1
