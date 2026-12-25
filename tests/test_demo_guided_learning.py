import json
import unittest
from pathlib import Path
from unittest.mock import patch

from models import (
    Assignment,
    AssignmentThinkingPreset,
    Submission,
    ThinkingSession,
    ThinkingStageLog,
    User,
    db,
)
from services.demo_database import activate_demo_run
from services.demo_experience import DEMO_FIBONACCI_DESCRIPTION, get_demo_assignment_id
from tests.demo_test_utils import create_test_app, destroy_test_app


class DemoGuidedLearningTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_test_app()
        self.client = self.app.test_client()
        with self.app.app_context():
            teacher = User(
                student_id='regular_teacher',
                username='regular_teacher',
                usertype='教师',
                full_name='普通教师',
            )
            teacher.password = 'password'
            student = User(
                student_id='regular_student',
                username='regular_student',
                usertype='学生',
                full_name='普通学生',
                class_name='普通班级',
            )
            student.password = 'password'
            regular_assignment = Assignment(
                title='普通作业',
                description='普通作业描述',
                creator_id='regular_teacher',
                target_classes='普通班级',
            )
            db.session.add_all([teacher, student, regular_assignment])
            db.session.flush()
            db.session.add(AssignmentThinkingPreset(
                assignment_id=regular_assignment.id,
                reference_code='int main() { return 0; }',
                key_steps=json.dumps(['完成输入、处理和输出'], ensure_ascii=False),
                code_blocks=json.dumps([{'id': 'regular-1', 'code': 'return 0;'}]),
                noise_blocks='[]',
                quiz_steps=json.dumps([{
                    'step_id': 1,
                    'type': 'fill',
                    'question': '填写返回值',
                    'context_before': 'return ',
                    'context_after': ';',
                    'correct_answer': '0',
                }]),
                difficulty_config=json.dumps({'feynman_rounds': 2}),
                status='ready',
            ))
            db.session.commit()
            self.regular_assignment_id = regular_assignment.id

    def _login_demo(self):
        response = self.client.get('/demo-login/student')
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as client_session:
            return client_session['demo_run_id']

    def _demo_assignment_id(self, run_id, key='guided_fibonacci'):
        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            return get_demo_assignment_id(run_id, key)

    def tearDown(self):
        destroy_test_app(self.app)

    def test_demo_student_arena_has_demo_marker(self):
        login_response = self.client.get('/demo-login/student')
        arena_response = self.client.get(login_response.headers['Location'])

        self.assertEqual(arena_response.status_code, 200)
        self.assertIn('data-demo-experience="1"'.encode('utf-8'), arena_response.data)
        self.assertIn('演示作业一：循环与斐波那契数列'.encode('utf-8'), arena_response.data)

    def test_demo_fibonacci_assignment_explains_the_complete_io_contract(self):
        run_id = self._login_demo()
        assignment_id = self._demo_assignment_id(run_id)

        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            assignment = db.session.get(Assignment, assignment_id)
            self.assertEqual(assignment.description, DEMO_FIBONACCI_DESCRIPTION)
            self.assertIn('F(0) = 0', assignment.description)
            self.assertIn('0 ≤ N ≤ 93', assignment.description)
            self.assertIn('当 `N = 0` 时，不输出任何数字', assignment.description)
            self.assertIn('相邻数字之间用一个空格分隔', assignment.description)
            self.assertIn('0 1 1 2 3', assignment.description)

    def test_demo_start_session_returns_all_three_stage_preset_data(self):
        run_id = self._login_demo()
        assignment_id = self._demo_assignment_id(run_id)
        response = self.client.post('/thinking/api/start_session', json={
            'assignment_id': assignment_id,
        })

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['preset']['status'], 'ready')
        self.assertGreaterEqual(len(payload['preset']['key_steps']), 3)
        self.assertNotIn('blocks', payload['preset'])
        self.assertNotIn('reference_code', payload['preset'])
        self.assertGreaterEqual(len(payload['preset']['quiz_steps']), 3)
        self.assertTrue(payload['preset']['algorithm_summary'])
        self.assertEqual(payload['preset']['difficulty']['feynman_rounds'], 2)

    def test_streamed_guidance_stays_in_demo_database(self):
        from routes.thinking import _stage1_questions

        run_id = self._login_demo()
        aid = self._demo_assignment_id(run_id)
        sid = self.client.post('/thinking/api/start_session', json={'assignment_id': aid}).json['session_id']
        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            preset = AssignmentThinkingPreset.query.filter_by(assignment_id=aid).one()
            answers = '\n'.join(
                f'【问题 {i}】：{question}\n【回答】：answer {i}'
                for i, question in enumerate(_stage1_questions(preset), 1)
            )
        with patch('routes.thinking.evaluate_description', return_value=(80, 'ok')):
            response = self.client.post('/thinking/api/stage1/submit', buffered=True,
                                        headers={'Accept': 'text/event-stream'},
                                        json={'session_id': sid, 'description': answers, 'request_id': 'demo'})
        self.assertIn(b'"passed":true', response.data)
        with self.app.app_context():
            self.assertEqual(ThinkingStageLog.query.count(), 0)
            self.assertTrue(activate_demo_run(run_id))
            self.assertEqual(db.session.get(ThinkingSession, sid).current_stage, 2)

    def test_regular_student_arena_has_adaptive_paths_without_demo_shortcuts(self):
        self.client.post('/login', data={
            'username': 'regular_student',
            'password': 'password',
        })
        response = self.client.get(f'/thinking/{self.regular_assignment_id}')

        self.assertEqual(response.status_code, 200)
        self.assertIn('data-demo-experience="0"'.encode('utf-8'), response.data)
        self.assertIn('id="learning-path-guided"'.encode('utf-8'), response.data)
        self.assertIn('id="learning-path-reference-button"'.encode('utf-8'), response.data)
        self.assertIn('id="learning-path-custom-button"'.encode('utf-8'), response.data)
        self.assertNotIn('id="demo-stage-shortcuts"'.encode('utf-8'), response.data)

    def test_frontend_exposes_demo_stage_preview_without_dev_shortcuts(self):
        source = Path('static/js/thinking.js').read_text(encoding='utf-8')

        self.assertIn("dataset.debugToolsEnabled === '1'", source)
        self.assertIn('体验进度快捷入口', source)
        self.assertIn("dataset.demoExperience === '1'", source)
        self.assertIn("fetchJSON('/thinking/api/demo/jump-stage'", source)
        self.assertNotIn('data-demo-stage="4"', source)
        for stage in (1, 2, 3, 4):
            self.assertIn(f'window.ThinkingArena.debugJumpStage({stage})', source)

    def test_public_demo_cannot_use_stage_shortcuts(self):
        base_url = 'https://experience.codesense.test'
        self.client.get('/demo-login/student', base_url=base_url)
        with self.client.session_transaction(base_url=base_url) as client_session:
            run_id = client_session['demo_run_id']
        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            demo_assignment_id = get_demo_assignment_id(run_id)
            shared_session = ThinkingSession(
                student_id='demo_s_001',
                assignment_id=demo_assignment_id,
            )
            db.session.add(shared_session)
            db.session.commit()
            session_id = shared_session.id

        self.app.config.update(TESTING=False, DEBUG=False)
        response = self.client.post(
            '/thinking/api/debug/jump_stage',
            base_url=base_url,
            json={'session_id': session_id, 'stage': 4},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn('非本机调试环境', response.get_json()['error'])

    def test_public_demo_can_preview_stage_three_but_not_complete(self):
        base_url = 'https://experience.codesense.test'
        self.client.get('/demo-login/student', base_url=base_url)
        with self.client.session_transaction(base_url=base_url) as client_session:
            run_id = client_session['demo_run_id']
        assignment_id = self._demo_assignment_id(run_id)
        start_response = self.client.post(
            '/thinking/api/start_session',
            base_url=base_url,
            json={'assignment_id': assignment_id},
        )
        self.assertEqual(start_response.status_code, 200)
        session_id = start_response.get_json()['session_id']

        self.app.config.update(TESTING=False, DEBUG=False)
        response = self.client.post(
            '/thinking/api/demo/jump-stage',
            base_url=base_url,
            json={'session_id': session_id, 'stage': 3},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['current_stage'], 3)
        self.assertEqual(payload['learning_path'], 'guided_123')

        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            thinking_session = db.session.get(ThinkingSession, session_id)
            self.assertTrue(thinking_session.stage2_completed)
            self.assertFalse(thinking_session.stage3_completed)
            self.assertEqual(thinking_session.status, 'in_progress')
            initial_prompts = ThinkingStageLog.query.filter_by(
                session_id=session_id,
                stage=3,
                event_type='agent_message',
            ).all()
            self.assertGreaterEqual(len(initial_prompts), 2)

        complete_response = self.client.post(
            '/thinking/api/demo/jump-stage',
            base_url=base_url,
            json={'session_id': session_id, 'stage': 4},
        )
        self.assertEqual(complete_response.status_code, 400)

    def test_public_demo_preview_rejects_regular_student_and_anonymous(self):
        base_url = 'https://experience.codesense.test'
        with self.app.app_context():
            regular_session = ThinkingSession(
                student_id='regular_student',
                assignment_id=self.regular_assignment_id,
            )
            db.session.add(regular_session)
            db.session.commit()
            regular_session_id = regular_session.id

        self.client.post('/login', base_url=base_url, data={
            'username': 'regular_student',
            'password': 'password',
        })
        self.app.config.update(TESTING=False, DEBUG=False)
        regular_response = self.client.post(
            '/thinking/api/demo/jump-stage',
            base_url=base_url,
            json={'session_id': regular_session_id, 'stage': 2},
        )
        self.assertEqual(regular_response.status_code, 403)

        self.client.get('/logout', base_url=base_url)
        anonymous_response = self.client.post(
            '/thinking/api/demo/jump-stage',
            base_url=base_url,
            json={'session_id': regular_session_id, 'stage': 2},
        )
        self.assertIn(anonymous_response.status_code, {302, 401, 403})

    def test_demo_tree_preset_recovers_without_queueing_formal_ai_task(self):
        run_id = self._login_demo()
        assignment_id = self._demo_assignment_id(run_id, 'guided_tree')

        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            preset = AssignmentThinkingPreset.query.filter_by(
                assignment_id=assignment_id,
            ).one()
            preset.quiz_steps = '[{"step": "递归终止条件"}]'
            db.session.commit()

        with patch('utils.async_tasks.add_generate_preset_task') as queue_task:
            arena_response = self.client.get(f'/thinking/{assignment_id}')
            self.assertEqual(arena_response.status_code, 200)
            queue_task.assert_not_called()

        start_response = self.client.post('/thinking/api/start_session', json={
            'assignment_id': assignment_id,
        })
        self.assertEqual(start_response.status_code, 200)
        self.assertEqual(start_response.get_json()['preset']['status'], 'ready')
        question = start_response.get_json()['preset']['quiz_steps'][1]
        self.assertEqual(question['context_before'], 'if (')
        self.assertEqual(question['context_after'], ') return;')

    def test_demo_tree_assignment_supports_quick_jump(self):
        run_id = self._login_demo()
        assignment_id = self._demo_assignment_id(run_id, 'guided_tree')
        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            thinking_session = ThinkingSession(
                student_id='demo_s_001',
                assignment_id=assignment_id,
            )
            db.session.add(thinking_session)
            db.session.commit()
            session_id = thinking_session.id

        self.app.config.update(TESTING=False, DEBUG=False)
        response = self.client.post('/thinking/api/demo/jump-stage', json={
            'session_id': session_id,
            'stage': 3,
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()['success'])

    def test_demo_guided_completion_creates_temporary_percent_submission(self):
        run_id = self._login_demo()
        assignment_id = self._demo_assignment_id(run_id)
        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            thinking_session = ThinkingSession(
                student_id='demo_s_001',
                assignment_id=assignment_id,
            )
            db.session.add(thinking_session)
            db.session.commit()
            session_id = thinking_session.id

        with patch('tasks.ability_analysis.trigger_analysis_if_needed', return_value=False):
            response = self.client.post('/thinking/api/debug/jump_stage', json={
                'session_id': session_id,
                'stage': 4,
            })
        self.assertEqual(response.status_code, 200)

        with self.app.app_context():
            self.assertTrue(activate_demo_run(run_id))
            submission = Submission.query.filter_by(
                student_id='demo_s_001',
                assignment_id=assignment_id,
            ).filter(Submission.code.like('/* codesense-demo-guided-session:%')).one()
            self.assertEqual(submission.status, 'evaluated')
            self.assertGreaterEqual(submission.score, 0)
            self.assertLessEqual(submission.score, 100)

        with self.app.app_context():
            self.assertEqual(Submission.query.count(), 0)


if __name__ == '__main__':
    unittest.main()
