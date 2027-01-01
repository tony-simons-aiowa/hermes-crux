"""Behavior checks for immutable models and isolated profile state."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def module(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f'{name}.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


engine, store = module('crux_engine'), module('crux_store')


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix='crux-test-')
        self.home = Path(self.scratch.name)
        self.study = engine.validate_study(json.loads((ROOT / 'examples/project-delivery.json').read_text()))

    def tearDown(self):
        self.scratch.cleanup()

    def test_model_and_snapshot_survive_module_reload_without_mutation(self):
        created = store.create(self.study, services=self.home)
        sid = created['study']['id']
        result = engine.evaluate(created['study'], {'values': {'scope': 30, 'deadline': 5}})
        store.snapshot(sid, 'Tight deadline', result['point']['values'], result, services=self.home)
        reopened = module('crux_store').get(sid, services=self.home)
        self.assertEqual(len(reopened['snapshots']), 1)
        self.assertEqual(reopened['snapshots'][0]['evaluation']['point']['status'], 'infeasible')
        self.assertEqual(reopened['study']['assumptions'][0]['default'], 16)
        self.assertEqual(reopened['version'], 1)
        self.assertIn('Illustrative', reopened['study']['description'])

    def test_profile_switch_never_reuses_launch_storage(self):
        created = store.create(self.study, services=self.home)
        profile = Path(self.scratch.name) / 'profiles' / 'other'
        # Hermes refuses to create a named profile implicitly when opening a DB.
        profile.mkdir(parents=True)
        self.assertEqual(store.list_studies(services=profile)['studies'], [])
        with self.assertRaises(KeyError):
            store.get(created['study']['id'], services=profile)
        second = store.create(self.study, services=profile)
        self.assertNotEqual(created['study']['id'], second['study']['id'])
        self.assertEqual(len(store.list_studies(services=self.home)['studies']), 1)

    def test_missing_profile_is_not_created(self):
        profile = self.home / 'profiles' / 'deleted'
        with self.assertRaises(FileNotFoundError):
            store.list_studies(services=profile)
        self.assertFalse(profile.exists())

    def test_unknown_and_traversal_ids_refused(self):
        for identifier in ('../config.yaml', '/tmp/data', 'a'*33, None):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                store.get(identifier, services=self.home)
        with self.assertRaises(KeyError):
            store.get('0'*32, services=self.home)

    def test_saved_positions_do_not_change_current_model_or_each_other(self):
        created = store.create(self.study, services=self.home)
        sid = created['study']['id']
        for scope in (10, 30):
            evaluation = engine.evaluate(created['study'], {'values': {'scope': scope}, 'enabled_constraint_ids': []})
            store.snapshot(sid, f'Scope {scope}', evaluation['point']['values'], evaluation, services=self.home)
        reopened = store.get(sid, services=self.home)
        self.assertEqual({item['values']['scope'] for item in reopened['snapshots']}, {10.0, 30.0})
        self.assertEqual(len(reopened['study']['constraints']), 2)
        self.assertEqual(len(store.list_studies(services=self.home)['studies']), 1)


if __name__ == '__main__':
    unittest.main()