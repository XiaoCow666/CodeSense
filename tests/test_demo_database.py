import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import services.demo_database as demo_database
from services.demo_database import (
    DEMO_IDLE_TIMEOUT,
    DEMO_MAX_LIFETIME,
    cleanup_expired_demo_runs,
    create_demo_run,
    destroy_demo_run,
    is_demo_login_id,
)
from tests.demo_test_utils import create_test_app, destroy_test_app


class DemoDatabaseLifecycleTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_test_app()

    def tearDown(self):
        destroy_test_app(self.app)

    def test_create_demo_run_creates_isolated_schema_without_formal_rows(self):
        with self.app.app_context():
            from models import User

            formal_users_before = User.query.count()

            run = create_demo_run('student')

            self.assertTrue(run.run_id)
            self.assertEqual(run.role, 'student')
            self.assertTrue(os.path.isfile(run.db_path))
            self.assertTrue(is_demo_login_id(f'demo:{run.run_id}'))

            connection = sqlite3.connect(run.db_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
            finally:
                connection.close()

            self.assertIn('users', tables)
            self.assertIn('assignments', tables)
            self.assertIn('submissions', tables)
            self.assertIn('ability_trends', tables)

            self.assertEqual(User.query.count(), formal_users_before)
            destroy_demo_run(run.run_id)

    def test_default_demo_root_is_local_to_the_current_checkout(self):
        expected_root = (
            Path(demo_database.__file__).resolve().parents[1]
            / 'instance'
            / 'demo-runs'
        ).resolve()

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('CODESENSE_DEMO_RUN_ROOT', None)
            self.assertEqual(demo_database._demo_root(), expected_root)

    def test_destroying_one_run_does_not_remove_another_run(self):
        with self.app.app_context():
            first = create_demo_run('student')
            second = create_demo_run('teacher')
            first_path = first.db_path
            second_path = second.db_path

            self.assertNotEqual(first.run_id, second.run_id)
            self.assertNotEqual(first_path, second_path)
            self.assertTrue(os.path.exists(first_path))
            self.assertTrue(os.path.exists(second_path))

            self.assertTrue(destroy_demo_run(first.run_id))

            self.assertFalse(os.path.exists(first_path))
            self.assertTrue(os.path.exists(second_path))
            self.assertFalse(destroy_demo_run(first.run_id))

            destroy_demo_run(second.run_id)

    def test_cleanup_removes_idle_run_and_its_metadata(self):
        with self.app.app_context():
            run = create_demo_run('student')
            stale_at = datetime.utcnow() - DEMO_IDLE_TIMEOUT - timedelta(seconds=1)
            with demo_database._LOCK:
                demo_database._RUN_LAST_ACCESS[run.run_id] = stale_at

            self.assertEqual(cleanup_expired_demo_runs(datetime.utcnow()), 1)
            self.assertFalse(os.path.exists(run.db_path))
            self.assertFalse(os.path.exists(f'{run.db_path}.meta'))

    def test_cleanup_skips_locked_run_and_continues_with_other_runs(self):
        locked_id = 'a' * 48
        removable_id = 'b' * 48
        stale_value = (
            datetime.utcnow() - DEMO_MAX_LIFETIME - timedelta(seconds=1)
        ).isoformat()

        with tempfile.TemporaryDirectory() as root_name:
            root = Path(root_name)
            for run_id in (locked_id, removable_id):
                (root / f'{run_id}.sqlite3').touch()
                (root / f'{run_id}.sqlite3.meta').write_text(
                    stale_value,
                    encoding='ascii',
                )

            def destroy(run_id):
                if run_id == locked_id:
                    raise PermissionError('demo database is still in use')
                for suffix in ('.sqlite3', '.sqlite3.meta'):
                    (root / f'{run_id}{suffix}').unlink()
                return True

            with patch.object(demo_database, '_demo_root', return_value=root):
                with patch.object(
                    demo_database,
                    'destroy_demo_run',
                    side_effect=destroy,
                ):
                    removed = demo_database.cleanup_expired_demo_runs()

            self.assertEqual(removed, 1)
            self.assertTrue((root / f'{locked_id}.sqlite3').exists())
            self.assertFalse((root / f'{removable_id}.sqlite3').exists())

    def test_destroy_all_skips_locked_run_and_continues_with_other_runs(self):
        locked_id = 'c' * 48
        removable_id = 'd' * 48

        with tempfile.TemporaryDirectory() as root_name:
            root = Path(root_name)
            for run_id in (locked_id, removable_id):
                (root / f'{run_id}.sqlite3').touch()

            def destroy(run_id):
                if run_id == locked_id:
                    raise PermissionError('demo database is still in use')
                (root / f'{run_id}.sqlite3').unlink()
                return True

            with patch.object(demo_database, '_demo_root', return_value=root):
                with patch.object(
                    demo_database,
                    '_ENGINES',
                    {locked_id: object(), removable_id: object()},
                ):
                    with patch.object(
                        demo_database,
                        'destroy_demo_run',
                        side_effect=destroy,
                    ):
                        removed = demo_database.destroy_all_demo_runs()

            self.assertEqual(removed, 1)
            self.assertTrue((root / f'{locked_id}.sqlite3').exists())
            self.assertFalse((root / f'{removable_id}.sqlite3').exists())


if __name__ == '__main__':
    unittest.main()
