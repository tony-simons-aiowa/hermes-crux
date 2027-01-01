"""Real released Hermes loader, tool executor and authenticated backend integration.

Run in a Hermes runtime (the stdlib suite skips this optional host integration).
Every write stays in a temporary HERMES_HOME; no running host is contacted.
"""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
HAS_HERMES = importlib.util.find_spec('hermes_cli') is not None


@unittest.skipUnless(HAS_HERMES, 'requires an installed Hermes runtime')
class ReleasedHermesIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix='crux-real-hermes-')
        cls.home = Path(cls.scratch.name)
        (cls.home / 'plugins').mkdir()
        (cls.home / 'bundled').mkdir()
        (cls.home / 'plugins' / 'hermes-crux').symlink_to(ROOT, target_is_directory=True)
        isolation = os.environ.get('CRUX_TEST_ISOLATION', 'in_process')
        (cls.home / 'config.yaml').write_text(json.dumps({
            'plugins': {'enabled': ['hermes-crux'], 'isolation': isolation},
            'database': {'journal_mode': 'delete'},
        }))
        cls.environment = patch.dict(os.environ, {'HERMES_HOME': str(cls.home), 'HERMES_BUNDLED_PLUGINS': str(cls.home / 'bundled')})
        cls.environment.start()
        from hermes_constants import set_hermes_home_override
        cls.home_token = set_hermes_home_override(cls.home)
        from hermes_cli.plugins import get_plugin_manager
        cls.manager = get_plugin_manager()
        cls.manager.discover_and_load(force=True)
        cls.isolation = isolation
        from hermes_cli import web_server
        from starlette.testclient import TestClient
        cls.web = web_server
        cls.client = TestClient(web_server.app)
        cls.client.headers[web_server._SESSION_HEADER_NAME] = web_server._SESSION_TOKEN
        cls.model = json.loads((ROOT / 'examples/project-delivery.json').read_text())

    @classmethod
    def tearDownClass(cls):
        from hermes_constants import reset_hermes_home_override
        reset_hermes_home_override(cls.home_token)
        cls.client.close()
        cls.environment.stop()
        cls.scratch.cleanup()

    def tool(self, name, args):
        from model_tools import handle_function_call
        result = json.loads(handle_function_call(name, args, task_id='crux-integration', session_id='crux-integration'))
        self.assertNotIn('error', result, result)
        return result

    def test_loader_registers_tools_and_bundled_skill(self):
        plugin = self.manager._plugins['hermes-crux']
        self.assertTrue(plugin.enabled)
        self.assertIsNone(plugin.error)
        self.assertEqual(set(plugin.tools_registered), {'crux_create', 'crux_inspect', 'crux_evaluate', 'crux_snapshot'})
        self.assertIn('hermes-crux:decision-lab', self.manager._plugin_skills)
        self.assertEqual(self.manager._running_plugin_host() is not None, self.isolation == 'host')

    def test_named_profile_storage_is_isolated(self):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override
        from hermes_cli.plugins import get_plugin_manager

        path = self.home / 'profiles' / 'crux-test'
        (path / 'plugins').mkdir(parents=True)
        (path / 'plugins' / 'hermes-crux').symlink_to(ROOT, target_is_directory=True)
        (path / 'config.yaml').write_text((self.home / 'config.yaml').read_text())
        token = set_hermes_home_override(path)
        try:
            get_plugin_manager().discover_and_load(force=True)
            self.assertEqual(self.tool('crux_inspect', {}), {'studies': []})
            item = self.tool('crux_create', {'study': self.model})
            self.assertTrue((path / 'plugin-data' / 'hermes-crux' / 'data.db').is_file())
        finally:
            reset_hermes_home_override(token)
        self.assertNotIn(item['study']['id'], {row['id'] for row in self.tool('crux_inspect', {})['studies']})

    def test_existing_profile_database_is_shared_with_dashboard(self):
        from contextlib import closing

        path = self.home / 'plugin-data' / 'hermes-crux' / 'data.db'
        path.parent.mkdir(parents=True, exist_ok=True)
        sid, snapshot_id = 'a' * 32, 'b' * 32
        created_at = '2026-12-01T00:00:00+00:00'
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS studies (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL, created_at TEXT NOT NULL, model_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS snapshots (
                    id TEXT PRIMARY KEY, study_id TEXT NOT NULL, label TEXT NOT NULL, created_at TEXT NOT NULL,
                    values_json TEXT NOT NULL, result_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS snapshots_study ON snapshots(study_id, created_at);
            ''')
            db.execute('INSERT INTO studies VALUES (?,?,?,?)',
                       (sid, 1, created_at, json.dumps(dict(self.model, id=sid))))
            db.execute('INSERT INTO snapshots VALUES (?,?,?,?,?,?)',
                       (snapshot_id, sid, 'Pre-cutover', created_at, '{}', '{}'))
        try:
            reopened = self.tool('crux_inspect', {'study_id': sid})
            response = self.client.get(f'/api/plugins/hermes-crux/studies/{sid}')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), reopened)
            self.assertEqual(reopened['snapshots'][0]['id'], snapshot_id)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('PRAGMA journal_mode').fetchone(), ('delete',))
        finally:
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('DELETE FROM snapshots WHERE id=?', (snapshot_id,))
                db.execute('DELETE FROM studies WHERE id=?', (sid,))

    def test_mutations_use_the_desktop_global_event(self):
        prefix = '/api/plugins/hermes-crux'
        with patch('tui_gateway.server._broadcast_global_event') as send:
            created = self.tool('crux_create', {'study': self.model})
            sid = created['study']['id']
            self.tool('crux_snapshot', {'study_id': sid})
            demo = self.client.post(f'{prefix}/demos/project-delivery')
            self.assertEqual(demo.status_code, 201, demo.text)
            demo_id = demo.json()['study']['id']
            saved = self.client.post(f'{prefix}/studies/{demo_id}/snapshots', json={})
            self.assertEqual(saved.status_code, 201, saved.text)
            created_rest = self.client.post(f'{prefix}/studies', json={'study': self.model})
            self.assertEqual(created_rest.status_code, 201, created_rest.text)
            rest_id = created_rest.json()['study']['id']
            self.assertEqual([entry.args for entry in send.call_args_list], [
                ('plugin.hermes-crux.study.changed', {'id': ident, 'version': 1})
                for ident in (sid, sid, demo_id, demo_id, rest_id)
            ])

    def test_sdk_argument_rejections_do_not_write_or_emit(self):
        from model_tools import handle_function_call

        def call(name, args):
            return json.loads(handle_function_call(name, args, session_id='crux-integration'))

        before = self.tool('crux_inspect', {})
        with patch('tui_gateway.server._broadcast_global_event') as send:
            for name, args in (
                ('crux_create', {}),
                ('crux_create', {'study': self.model, 'ctx': 'forged'}),
                ('crux_inspect', {'study_id': None}),
            ):
                with self.subTest(name=name, fields=list(args)):
                    result = call(name, args)
                    self.assertEqual(result.get('error_type'), 'invalid_arguments', result)
                    self.assertNotIn('hint', result)
            send.assert_not_called()
        self.assertEqual(self.tool('crux_inspect', {}), before)

    def test_valid_inputs_preserve_domain_errors_and_omission(self):
        from model_tools import handle_function_call

        hint = 'Read the hermes-crux:decision-lab skill for the bounded affine schema.'
        self.assertEqual(json.loads(handle_function_call('crux_inspect', {'study_id': ''})), {
            'error': 'study id must be the 32-character id returned at creation', 'hint': hint,
        })
        self.assertEqual(self.tool('crux_inspect', {'ordinary_extra': 'ignored'}), self.tool('crux_inspect', {}))
        before = self.tool('crux_inspect', {})
        self.assertEqual(json.loads(handle_function_call('crux_create', {
            'study': self.model, 'padding': 'x' * 131073,
        })), {'error': 'arguments must be an object of at most 128 KiB', 'hint': hint})
        self.assertEqual(self.tool('crux_inspect', {}), before)

    def test_tool_preserves_omitted_and_explicit_empty_constraints(self):
        sid = self.tool('crux_create', {'study': self.model})['study']['id']
        default = self.tool('crux_evaluate', {'study_id': sid})
        explicit = self.tool('crux_evaluate', {'study_id': sid, 'enabled_constraint_ids': []})
        self.assertEqual(default['enabled_constraint_ids'], ['on_time', 'in_budget'])
        self.assertEqual(explicit['enabled_constraint_ids'], [])

    def test_atlas_resolution_preserves_tool_and_rest_validation(self):
        from model_tools import handle_function_call

        sid = self.tool('crux_create', {'study': self.model})['study']['id']
        url = f'/api/plugins/hermes-crux/studies/{sid}/evaluate'
        axes = {'axes': ['scope', 'deadline']}
        db = self.home / 'plugin-data' / 'hermes-crux' / 'data.db'
        before = db.read_bytes()
        error = 'resolution must be an integer from 5 to 61'
        with patch('tui_gateway.server._broadcast_global_event') as send:
            for resolution, request in ((9, {**axes, 'resolution': 9}), (33, axes)):
                with self.subTest(resolution=resolution):
                    response = self.client.post(url, json=request)
                    self.assertEqual(response.status_code, 200, response.text)
                    result = self.tool('crux_evaluate', {'study_id': sid, **request})
                    self.assertEqual(result['atlas']['resolution'], resolution)
                    self.assertEqual(result, response.json())

            for resolution in (9.0, 9.5, 'invalid', True, None, 4.0, 62.0):
                with self.subTest(invalid_resolution=repr(resolution)):
                    request = {**axes, 'resolution': resolution}
                    response = self.client.post(url, json=request)
                    self.assertEqual(response.status_code, 422, response.text)
                    self.assertEqual(response.json(), {'detail': error})
                    result = json.loads(handle_function_call('crux_evaluate', {'study_id': sid, **request}))
                    if type(resolution) is float and resolution == 9.0:
                        self.assertEqual(result.get('error'), error)
                        self.assertEqual(result, {
                            'error': error,
                            'hint': 'Read the hermes-crux:decision-lab skill for the bounded affine schema.',
                        })
                    else:
                        self.assertEqual(result.get('error_type'), 'invalid_arguments', result)
                        self.assertNotIn('hint', result)
            send.assert_not_called()
        self.assertEqual(db.read_bytes(), before)

    def test_real_tool_executor_and_real_http_router_share_durable_state(self):
        created = self.tool('crux_create', {'study': self.model})
        sid = created['study']['id']
        fetched = self.client.get(f'/api/plugins/hermes-crux/studies/{sid}')
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json()['study'], created['study'])
        request = {'values': {'scope': 30, 'deadline': 12}, 'axis': 'scope', 'axes': ['scope', 'deadline'], 'resolution': 9}
        tool_result = self.tool('crux_evaluate', {'study_id': sid, **request})
        response = self.client.post(f'/api/plugins/hermes-crux/studies/{sid}/evaluate', json=request)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), tool_result)
        saved = self.client.post(f'/api/plugins/hermes-crux/studies/{sid}/snapshots', json={'values': {'scope': 30, 'deadline': 5}, 'label': 'Impossible deadline'})
        self.assertEqual(saved.status_code, 201, saved.text)
        reopened = self.tool('crux_inspect', {'study_id': sid})
        self.assertEqual(reopened['snapshots'][0]['evaluation']['point']['status'], 'infeasible')
        self.assertEqual(reopened['study']['assumptions'][0]['default'], 16)

    def test_plugin_router_obeys_host_auth_and_bad_requests_do_not_write(self):
        from starlette.testclient import TestClient
        anonymous = TestClient(self.web.app)
        response = anonymous.get('/api/plugins/hermes-crux/health')
        self.assertIn(response.status_code, (401, 403), response.text)
        before = self.client.get('/api/plugins/hermes-crux/studies').json()
        bad = self.client.post('/api/plugins/hermes-crux/studies', json={'study': {'title': 'bad'}})
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertEqual(self.client.get('/api/plugins/hermes-crux/studies').json(), before)
        anonymous.close()


if __name__ == '__main__':
    unittest.main()
