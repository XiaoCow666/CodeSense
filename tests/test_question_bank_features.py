import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import call, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from app import create_app
from models import Assignment, AssignmentThinkingPreset, Class, Submission, User, db
from services.thinking_preset import apply_generated_preset
from utils.async_tasks import AsyncTaskManager


class QuestionBankFeaturesTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp()
        self.app = create_app('testing')
        self.app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{self.db_path}'
        self.app.config['TESTING'] = True
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()

        with self.app.app_context():
            db.create_all()

            teacher = User(
                student_id='teacher_001',
                username='teacher',
                usertype='教师',
                full_name='王老师',
            )
            teacher.password = 'password123'
            other_teacher = User(
                student_id='teacher_002',
                username='other_teacher',
                usertype='教师',
                full_name='李老师',
            )
            other_teacher.password = 'password123'
            class_a = Class(name='软件工程24-1班', teacher_id='teacher_001')
            class_b = Class(name='软件工程24-2班', teacher_id='teacher_001')
            db.session.add_all([teacher, other_teacher, class_a, class_b])
            db.session.flush()

            students = [
                User(
                    student_id='student_a1',
                    username='student_a1',
                    usertype='学生',
                    full_name='学生甲一',
                    class_id=class_a.id,
                    class_name=class_a.name,
                ),
                User(
                    student_id='student_a2',
                    username='student_a2',
                    usertype='学生',
                    full_name='学生甲二',
                    class_id=class_a.id,
                    class_name=class_a.name,
                ),
                User(
                    student_id='student_b1',
                    username='student_b1',
                    usertype='学生',
                    full_name='学生乙一',
                    class_id=class_b.id,
                    class_name=class_b.name,
                ),
            ]
            for student in students:
                student.password = 'password123'

            assignment_one = Assignment(
                id=1001,
                title='循环结构练习',
                description='题目一',
                creator_id=teacher.student_id,
                target_classes=f'{class_a.name},{class_b.name}',
            )
            assignment_two = Assignment(
                id=1002,
                title='数组基础',
                description='题目二',
                creator_id=teacher.student_id,
            )
            outsider_assignment = Assignment(
                id=1003,
                title='其他教师题目',
                description='不应被教师导出或修改',
                creator_id=other_teacher.student_id,
            )
            db.session.add_all(students + [assignment_one, assignment_two, outsider_assignment])
            db.session.flush()

            # 学生甲一重复提交两次，完成统计应仍然只算 1 人。
            db.session.add_all([
                Submission(
                    student_id='student_a1',
                    assignment_id=assignment_one.id,
                    code='print(1)',
                    score=80,
                    status='evaluated',
                ),
                Submission(
                    student_id='student_a1',
                    assignment_id=assignment_one.id,
                    code='print(2)',
                    score=90,
                    status='evaluated',
                ),
                Submission(
                    student_id='student_b1',
                    assignment_id=assignment_one.id,
                    code='print(3)',
                    score=70,
                    status='evaluated',
                ),
            ])
            db.session.commit()

            self.assignment_one_id = assignment_one.id
            self.assignment_two_id = assignment_two.id
            self.outsider_assignment_id = outsider_assignment.id

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.drop_all()
        os.close(self.db_fd)
        os.unlink(self.db_path)

    def login_teacher(self):
        return self.client.post('/login', data={
            'username': 'teacher',
            'password': 'password123',
        })

    def test_teacher_can_bulk_update_owned_question_deadlines_only(self):
        self.login_teacher()

        response = self.client.post('/teacher/bulk-due-date', data={
            'assignment_ids': [
                str(self.assignment_one_id),
                str(self.assignment_two_id),
                str(self.outsider_assignment_id),
            ],
            'due_date': '2026-10-01T18:00',
        })

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                Assignment.query.get(self.assignment_one_id).due_date.strftime('%Y-%m-%d %H:%M'),
                '2026-10-01 18:00',
            )
            self.assertEqual(
                Assignment.query.get(self.assignment_two_id).due_date.strftime('%Y-%m-%d %H:%M'),
                '2026-10-01 18:00',
            )
            self.assertIsNone(Assignment.query.get(self.outsider_assignment_id).due_date)

    def test_teacher_question_bank_exposes_bulk_edit_controls(self):
        self.login_teacher()

        response = self.client.get('/teacher')

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('批量修改截止时间', body)
        self.assertIn('批量设置班级', body)
        self.assertIn('导出题库', body)
        self.assertIn('bulk-due-date-form', body)
        self.assertIn('bulk-class-form', body)
        self.assertIn('批量修复学习数据', body)
        self.assertIn('formaction="/teacher/bulk-repair-presets"', body)
        self.assertIn('重新生成学习数据', body)

    def test_bulk_repair_targets_only_owned_broken_or_missing_presets(self):
        self.login_teacher()
        with self.app.app_context():
            for aid, status in [(1004, 'failed'), (1005, 'generating'), (1006, 'generating'),
                                (1007, 'ready'), (1008, 'failed')]:
                row = Assignment(id=aid, title=str(aid), description='题目', creator_id='teacher_001')
                preset = AssignmentThinkingPreset(assignment=row, status=status)
                if aid == 1006:
                    preset.updated_at = datetime.utcnow() - timedelta(minutes=15)
                if aid == 1007:
                    apply_generated_preset(preset, dict(
                        reference_code='int main(){return 0;}', key_steps=['返回值'],
                        quiz_steps=[dict(step_id=1, type='fill', question='返回值是什么？',
                                         correct_answer='0', context_before='return ', context_after=';')],
                    ))
                db.session.add(preset)
            # Legacy data may be marked ready even though it fails current validation.
            db.session.add(AssignmentThinkingPreset(assignment_id=1002, status='ready', quiz_steps='[]'))
            db.session.commit()

        with patch('utils.async_tasks.task_manager.is_running', True), patch(
            'utils.async_tasks.add_generate_preset_task', side_effect=['a', 'b', 'c', None],
        ) as enqueue:
            response = self.client.post('/teacher/bulk-repair-presets', data={
                'assignment_ids': ['1001', '1002', '1003', '1004', '1005', '1006', '1007', '1001', 'bad'],
                'due_date': '2028-06-02T12:00',
            }, follow_redirects=True)
            self.assertEqual(enqueue.call_args_list, [call(1001), call(1002), call(1004), call(1006)])
        body = response.get_data(as_text=True)
        self.assertIn('已提交 3 道题', body)
        self.assertIn('跳过 2 道', body)
        self.assertIn('1 道题未能加入后台队列', body)
        with self.app.app_context():
            self.assertIsNone(db.session.get(Assignment, 1001).due_date)
            self.assertEqual(Submission.query.count(), 3)
            self.assertEqual(AssignmentThinkingPreset.query.filter_by(assignment_id=1007).one().status, 'ready')

    def test_single_regeneration_can_refresh_ready_data_with_teacher_confirmation(self):
        self.login_teacher()
        with self.app.app_context():
            preset = AssignmentThinkingPreset(assignment_id=1001)
            apply_generated_preset(preset, dict(
                reference_code='int main(){return 0;}', key_steps=['返回值'],
                quiz_steps=[dict(step_id=1, type='fill', question='返回值是什么？',
                                 correct_answer='0', context_before='return ', context_after=';')],
            ))
            db.session.add(preset)
            db.session.commit()
        path = '/thinking/api/retry_preset/1001'
        self.assertIn(f'action="{path}"', self.client.get('/teacher').get_data(as_text=True))
        worker = AsyncTaskManager()
        worker.app = self.app
        worker.is_running = True
        with patch('utils.async_tasks.task_manager', worker):
            response = self.client.post(path, data={'from_teacher_list': '1'})
            self.assertTrue(response.location.endswith('/teacher'))
            self.assertEqual(self.client.post('/thinking/api/retry_preset/1003').status_code, 403)
        self.assertEqual(worker.task_queue.qsize(), 1)
        task = worker.task_queue.get_nowait()
        self.assertEqual(task['data'], {'assignment_id': 1001, 'force': True})
        with patch('utils.thinking_ai.generate_preset', return_value={}) as generate:
            with self.assertRaises(ValueError):
                worker._handle_generate_preset(task)
            generate.assert_called_once()
        with self.app.app_context():
            original = AssignmentThinkingPreset.query.one()
            self.assertEqual(original.status, 'ready')
            self.assertEqual(original.reference_code, 'int main(){return 0;}')

    def test_bulk_repair_rejects_empty_selection_students_and_stopped_worker(self):
        with patch('utils.async_tasks.add_generate_preset_task') as enqueue:
            path = '/teacher/bulk-repair-presets'
            self.client.post('/login', data={'username': 'student_a1', 'password': 'password123'})
            with patch('utils.async_tasks.task_manager.is_running', True):
                self.client.post(path, data={'assignment_ids': '1001'})
                self.client = self.app.test_client()
                self.login_teacher()
                self.client.post(path)
                self.client.post(path, data={'assignment_ids': '1003'})
            with patch('utils.async_tasks.task_manager.is_running', False):
                response = self.client.post(path, data={'assignment_ids': '1001'}, follow_redirects=True)
                self.assertIn('未能加入后台队列', response.get_data(as_text=True))
            enqueue.assert_not_called()

    def test_teacher_can_bulk_assign_classes_to_owned_questions_only(self):
        with self.app.app_context():
            foreign_class = Class(name='软件工程24-3班', teacher_id='teacher_002')
            db.session.add(foreign_class)
            db.session.flush()
            assignment = Assignment.query.get(self.assignment_one_id)
            assignment.set_target_classes([
                '软件工程24-1班',
                '软件工程24-3班',
            ])
            db.session.commit()

        self.login_teacher()

        response = self.client.post('/teacher/bulk-classes', data={
            'assignment_ids': [
                str(self.assignment_one_id),
                str(self.assignment_two_id),
                str(self.outsider_assignment_id),
            ],
            'class_names': ['软件工程24-1班', '软件工程24-2班'],
        })

        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            self.assertEqual(
                set(Assignment.query.get(self.assignment_one_id).get_target_class_list()),
                {'软件工程24-1班', '软件工程24-2班', '软件工程24-3班'},
            )
            self.assertEqual(
                set(Assignment.query.get(self.assignment_two_id).get_target_class_list()),
                {'软件工程24-1班', '软件工程24-2班'},
            )
            self.assertEqual(
                Assignment.query.get(self.outsider_assignment_id).get_target_class_list(),
                [],
            )

    def test_teacher_can_export_own_question_bank_as_csv(self):
        self.login_teacher()

        response = self.client.get('/question-bank/export?format=csv')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'text/csv')
        self.assertIn('.csv', response.headers['Content-Disposition'])
        body = response.get_data(as_text=True)
        self.assertIn('循环结构练习', body)
        self.assertIn('数组基础', body)
        self.assertNotIn('其他教师题目', body)

        excel_response = self.client.get('/question-bank/export?format=xlsx')
        self.assertEqual(excel_response.status_code, 200)
        self.assertEqual(
            excel_response.mimetype,
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        self.assertTrue(excel_response.data.startswith(b'PK'))

    def test_assignment_detail_shows_completion_by_class_and_deduplicates_submissions(self):
        self.login_teacher()

        response = self.client.get(f'/view_assignment/{self.assignment_one_id}')

        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertIn('按班级查看完成情况', body)
        self.assertIn('软件工程24-1班', body)
        self.assertIn('软件工程24-2班', body)
        self.assertIn('1/2 人', body)
        self.assertIn('1/1 人', body)


if __name__ == '__main__':
    unittest.main()
