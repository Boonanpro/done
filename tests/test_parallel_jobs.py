import asyncio
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from app.services import command_job_state as state
from app.services import parallel_job_runner as runner
from app.services import work_locks


class _TempRoots(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [patch.object(state, 'ROOT', root), patch.object(work_locks, 'ROOT', root),
                        patch.object(work_locks, 'LOCKS', root / 'locks')]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def job(self, **fields):
        job_id = str(uuid.uuid4())
        state.create(job_id, user_id='U', room_id='R', origin_room_id='R', task='調査して', engine='parallel',
                     model='opus', title='調査', **fields)
        return job_id


class WorkLockTests(_TempRoots):
    def test_one_file_one_holder_until_released(self):
        key = work_locks.file_key(r'D:\dan-workspace\site\index.html')
        self.assertTrue(key.startswith('file:'))
        self.assertIsNone(work_locks.try_acquire(key, 'room:A', 'A'))
        self.assertIsNone(work_locks.try_acquire(key, 'room:A', 'A'))   # already ours
        self.assertEqual(work_locks.try_acquire(key, 'room:B', 'B')['owner'], 'room:A')
        work_locks.release_owner('room:A')
        self.assertIsNone(work_locks.try_acquire(key, 'room:B', 'B'))

    def test_temp_and_own_folder_are_never_held(self):
        self.assertEqual(work_locks.file_key(r'C:\Users\Owner\AppData\Local\Temp\x.txt'), '')
        self.assertEqual(work_locks.file_key('D:/dan-workspace/jobs/abcd1234/out.mp4', 'D:/dan-workspace/jobs/abcd1234'), '')
        self.assertEqual(work_locks.tool_key('browser', {'action': 'open'}), '')
        self.assertEqual(work_locks.tool_key('phone', {}), 'device:phone')

    def test_finished_job_and_idle_room_no_longer_hold(self):
        job_id = self.job()
        key = 'device:desktop'
        self.assertIsNone(work_locks.try_acquire(key, 'job:' + job_id, '調査'))
        self.assertIsNotNone(work_locks.try_acquire(key, 'room:B'))
        state.change(job_id, lambda s: s.update(state='completed'))
        self.assertIsNone(work_locks.try_acquire(key, 'room:B'))
        record = json.loads(work_locks._path(key).read_text(encoding='utf-8'))
        record['touched'] = time.time() - work_locks.ROOM_TTL - 1
        work_locks._path(key).write_text(json.dumps(record), encoding='utf-8')
        self.assertIsNone(work_locks.try_acquire(key, 'job:' + self.job()))

    def test_waiting_gives_up_and_names_the_holder(self):
        key = work_locks.file_key(r'D:\dan-workspace\a.txt')
        work_locks.try_acquire(key, 'room:A', 'LPの修正')
        seen = []
        other = work_locks.acquire(key, 'room:B', 'B', on_wait=seen.append, limit=0)
        self.assertEqual(other['owner'], 'room:A')
        self.assertEqual(len(seen), 1)
        self.assertIn('「LPの修正」の完了待ち（a.txt）', work_locks.waiting_text(other))
        self.assertEqual(work_locks.wait_limit('room:x'), 60)

    def test_job_shows_what_it_waits_for(self):
        job_id = self.job()
        work_locks.note_waiting('job:' + job_id, {'owner': 'room:A', 'title': 'LPの修正', 'key': 'device:phone'})
        self.assertEqual(runner.public(state.read(job_id))['state'], 'waiting')
        work_locks.clear_waiting('job:' + job_id)
        self.assertEqual(runner.public(state.read(job_id))['state'], 'queued')


class ParallelJobTests(_TempRoots):
    def test_model_words(self):
        self.assertEqual([runner.model_key(v) for v in ('GPT-6', 'gpt-6-astra', 'Opus', 'Fable', 'claude', '')],
                         ['astra', 'astra', 'opus', 'fable', 'opus', ''])

    def test_jobs_menu_offers_its_default_model(self):
        from app.api import parallel_job_routes as routes
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        with patch.object(routes, '_room', AsyncMock(return_value='R')):
            menu = asyncio.run(routes.list_jobs('project', SimpleNamespace(user_id='U')))
        self.assertEqual(menu['default_model'], 'astra')
        self.assertIn('astra', [option['id'] for option in menu['models']])

    def test_room_list_has_this_rooms_parallel_jobs_only(self):
        mine = self.job()
        state.create(str(uuid.uuid4()), user_id='U', room_id='R', origin_room_id='R', task='x', engine='cli')
        state.create(str(uuid.uuid4()), user_id='U', room_id='OTHER', origin_room_id='R', task='x', engine='parallel')
        self.assertEqual([s['id'] for s in runner.room_jobs('U', 'R')], [mine])
        row = runner.public(state.read(mine))
        self.assertEqual((row['model_label'], row['state_label'], row['active']), ('Opus', '開始待ち', True))

    def test_delegated_work_only_appears_in_receiving_rooms_list(self):
        from app.api import parallel_job_routes as routes
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        job_id = str(uuid.uuid4())
        state.create(job_id, user_id='U', room_id='target', origin_room_id='origin',
                     engine='cli', task='対象: 面談の部屋\n面談用紙を準備する', state='running')
        state.change(job_id, lambda s: state.event(s, 'tool', 'lookup', activity='面談の希望を確認しています'))

        def menu(room, user='U'):
            with patch.object(routes, '_room', AsyncMock(return_value=room)):
                result = asyncio.run(routes.list_jobs('project', SimpleNamespace(user_id=user),
                                                      include_delegated=True))
            return result['jobs']

        row, = menu('target')
        self.assertEqual((row['id'], row['state_label'], row['last_progress']),
                         (job_id, '進行中', '面談の希望を確認しています'))
        self.assertTrue(row['read_only'])
        self.assertIn('面談用紙', row['title'])
        self.assertEqual(menu('origin'), [])
        self.assertEqual(menu('target', 'other-user'), [])
        state.publish(job_id, 'result', '用意しました', state='completed')
        self.assertEqual(menu('target')[0]['state_label'], '完了')
        self.assertFalse(menu('target')[0]['active'])

    def test_sidebar_marks_only_the_destination_while_the_delegated_job_runs(self):
        from app.services.project_service import ProjectService
        from unittest.mock import MagicMock
        project = ProjectService.__new__(ProjectService)
        project.supabase = MagicMock()
        job_id = str(uuid.uuid4())
        state.create(job_id, user_id='U', room_id='target', origin_room_id='origin',
                     state='running', engine='api')
        result = project.supabase.table.return_value.select.return_value.in_.return_value
        result.eq.return_value.is_.return_value.execute.return_value.data = [
            {'project_id': 'T', 'metadata': {'started_by': 'command_center', 'watch_id': job_id,
                                              'origin_room_id': 'origin'}}]
        rooms = [{'id': 'T', 'room_id': 'target', 'user_id': 'U'},
                 {'id': 'O', 'room_id': 'origin', 'user_id': 'U'}]
        project._attach_active_run_state(rooms)
        self.assertEqual([p['has_delegated_work'] for p in rooms], [True, False])
        self.assertFalse(rooms[0]['has_active_run'])
        state.publish(job_id, 'result', '完了', state='completed')
        project._attach_active_run_state(rooms)
        self.assertFalse(rooms[0]['has_delegated_work'])

    def test_title_is_the_first_line(self):
        self.assertEqual(runner.title_of('\nX運用の調査\n詳しく'), 'X運用の調査')
        self.assertTrue(runner.title_of('あ' * 100).endswith('…'))


if __name__ == '__main__':
    unittest.main()
