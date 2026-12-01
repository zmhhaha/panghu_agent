"""Local package D regression suite; no model, network, pytest, or shared service."""
import importlib
import json
import sqlite3
import subprocess
import sys
import threading
import unittest
import uuid
from unittest.mock import patch

from scientific_agent.pi_client import PiClient, WorkerError
from scientific_agent.pi_contracts import public_status


class MemoryDB:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:', check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.fail_reports = False
        self.fail_index = False
        self.skip_report_insert = False
        self.sql = []

    def _execute(self, sql):
        with self.lock:
            self.sql.append(sql)
            if self.fail_reports and 'scientific_reports' in sql: raise OSError('report store offline')
            if self.fail_index and 'scientific_pi_index' in sql: raise OSError('index offline')
            if self.skip_report_insert and sql.startswith('INSERT INTO scientific_reports'): return
            self.connection.execute(sql)
            self.connection.commit()

    def _query(self, sql):
        with self.lock:
            if self.fail_reports and 'scientific_reports' in sql: raise OSError('report store offline')
            if self.fail_index and 'scientific_pi_index' in sql: raise OSError('index offline')
            return [dict(row) for row in self.connection.execute(sql).fetchall()]

    def init_db(self, service):
        assert service == 'scientific'
        self._execute('CREATE TABLE IF NOT EXISTS scientific_tasks (id TEXT PRIMARY KEY, topic TEXT, status TEXT, user_id TEXT, report TEXT, error TEXT)')
        self._execute("CREATE TABLE IF NOT EXISTS scientific_reports (id TEXT PRIMARY KEY, task_id TEXT, topic TEXT, summary TEXT, keywords TEXT, content TEXT, model_used TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)")

    def clear_stale_tasks(self):
        self._execute("UPDATE scientific_tasks SET status='failed' WHERE status IN ('pending','running')")

    def create_task(self, topic, user_id):
        task_id = str(uuid.uuid4())
        with self.lock:
            self.connection.execute('INSERT INTO scientific_tasks VALUES (?,?,?,?,NULL,NULL)', (task_id, topic, 'pending', user_id))
            self.connection.commit()
        return task_id

    def get_task(self, task_id):
        rows = self._query("SELECT * FROM scientific_tasks WHERE id='"+task_id+"'")
        return rows[0] if rows else None

    def get_running_task_by_user(self, user_id): return None
    def get_report_by_task(self, task_id): return self.get_report(task_id)
    def get_report(self, task_id):
        rows = self._query("SELECT * FROM scientific_reports WHERE id='"+task_id+"'")
        return rows[0] if rows else None
    def search_reports(self, q, limit, offset):
        return self._query('SELECT * FROM scientific_reports LIMIT '+str(limit)+' OFFSET '+str(offset))


class ClientTests(unittest.TestCase):
    def test_exact_v1_routes_and_auth_including_health(self):
        calls = []
        task_id = str(uuid.uuid4())
        def transport(*args):
            calls.append(args)
            return 200, {'content-type':'text/plain'}, b'{}'
        client = PiClient('http://worker/', 'control-secret', transport)
        client.put({'task_id':task_id}); client.get(task_id); client.cancel(task_id)
        client.result(task_id); client.pending('opaque+/='); client.ack(task_id,{'attempt':1})
        client.artifacts(task_id); client.artifact(task_id,'report'); client.health()
        paths = [('PUT','/tasks/'+task_id),('GET','/tasks/'+task_id),('POST','/tasks/'+task_id+'/cancel'),
                 ('GET','/tasks/'+task_id+'/result'),('GET','/tasks?publication=pending&limit=50&cursor=opaque%2B%2F%3D'),
                 ('POST','/tasks/'+task_id+'/publication-ack'),('GET','/tasks/'+task_id+'/artifacts'),
                 ('GET','/tasks/'+task_id+'/artifacts/report'),('GET','/health')]
        self.assertEqual([(call[0],call[1]) for call in calls],[(method,'http://worker/v1'+path) for method,path in paths])
        self.assertTrue(all(call[2]['Authorization']=='Bearer control-secret' for call in calls))

    def test_no_control_secret_in_errors_or_transport_exceptions(self):
        for body in (b'not-json', b'[]', json.dumps({'error':{'code':'user_busy','message':'secret /private/control'}}).encode()):
            client = PiClient('http://worker','secret',lambda *args:(429,{},body))
            with self.assertRaises(WorkerError) as error: client.health()
            self.assertNotIn('secret',str(error.exception))
            self.assertNotIn('/private',str(error.exception))
        def fail(*args): raise TimeoutError('secret')
        with self.assertRaises(WorkerError) as error: PiClient('http://worker','secret',fail).health()
        self.assertEqual(error.exception.status,503)
        self.assertNotIn('secret',str(error.exception))

    def test_import_and_construction_do_not_touch_network(self):
        with patch('urllib.request.urlopen', side_effect=AssertionError('network on import')) as urlopen:
            import app.api.scientific_agent as api
            importlib.reload(api)
            PiClient('http://worker','secret')
            self.assertEqual(urlopen.call_count,0)

    def test_api_import_does_not_require_crewai_or_legacy_execution_module(self):
        result = subprocess.run([sys.executable,'-c', '''
import importlib.abc, sys
class NoCrew(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'scientific_agent.crew' or fullname == 'crewai' or fullname.startswith('crewai.'):
            raise ModuleNotFoundError('CrewAI is absent', name=fullname)
sys.meta_path.insert(0, NoCrew())
import app.api.scientific_agent as api
assert '/api/v1/research/projects' in api.app.openapi()['paths']
assert '/scientific-research' not in api.app.openapi()['paths']
assert 'scientific_agent.pi_projection' not in sys.modules
'''],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_all_cancel_timeout_public_mappings(self):
        for state in ('cancelled','timed_out','failed'): self.assertEqual(public_status(state),'failed')
        for state in ('publishing','validating','cancel_requested'): self.assertEqual(public_status(state),'running')


if __name__ == '__main__':
    unittest.main()
