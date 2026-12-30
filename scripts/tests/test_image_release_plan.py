import copy
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('release_plan', Path(__file__).resolve().parents[1] / 'plan-server-release.py')
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)


class ReleasePlanTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            'name': 'production-existing',
            'services': {
                'api': {'image': 'old-api', 'command': ['uvicorn', 'app.main:app', '--port', '19000'],
                        'ports': [{'published': '9443', 'target': 19000, 'host_ip': '127.0.0.1'}],
                        'environment': {'DATABASE_URL': 'server-database', 'APP_SECRET_KEY': 'keep$key'},
                        'volumes': [{'type': 'bind', 'source': '/old/code', 'target': '/app/app'},
                                    {'type': 'volume', 'source': 'data', 'target': '/data'}]},
                'worker-io': {'image': 'old-api', 'environment': {'DATABASE_URL': 'server-database'},
                              'volumes': [{'type': 'volume', 'source': 'data', 'target': '/data'}]},
                'nginx': {'image': 'old-web', 'ports': [{'published': '443', 'target': 80}],
                          'volumes': [{'type': 'bind', 'source': '/old/dist', 'target': '/usr/share/nginx/html'}]},
                'db': {'image': 'postgres:16', 'volumes': [{'type': 'volume', 'source': 'data', 'target': '/db'}]},
                'redis': {'image': 'redis:7'},
            },
            'volumes': {'data': {'name': 'important-existing-data'}},
            'networks': {'default': {'name': 'important-existing-network'}},
        }
        self.live = {
            'api': {'Mounts': [{'Type': 'volume', 'Name': 'important-existing-data', 'Destination': '/data'}]},
            'worker-io': {'Mounts': [{'Type': 'volume', 'Name': 'important-existing-data', 'Destination': '/data'}]},
            'nginx': {'Mounts': []},
            'db': {'Mounts': [{'Type': 'volume', 'Name': 'important-existing-data', 'Destination': '/db'}]},
            'redis': {'Mounts': []},
        }

    def transform(self):
        with patch.object(plan.subprocess, 'run'):
            return plan.transform(self.config, {'api_image': 'new-api:release', 'web_image': 'new-web:release'},
                                  self.live, Path('/private/server/nginx'))

    def test_ports_data_environment_and_infrastructure_preserved(self):
        before = copy.deepcopy(self.config)
        result, apps = self.transform()
        self.assertEqual(self.config, before)
        for name in ('api', 'nginx'):
            self.assertEqual(result['services'][name]['ports'], before['services'][name]['ports'])
        for name in ('db', 'redis'):
            self.assertEqual(result['services'][name], before['services'][name])
            self.assertNotIn(name, apps)
        self.assertEqual(result['services']['api']['environment'], before['services']['api']['environment'])
        self.assertEqual(result['volumes']['data'], {'external': True, 'name': 'important-existing-data'})
        self.assertEqual(result['networks']['default'], {'external': True, 'name': 'important-existing-network'})
        self.assertEqual(result['services']['api']['command'][-1], '19000')
        mounts = result['services']['api']['volumes']
        self.assertEqual(mounts, [{'type': 'volume', 'source': 'data', 'target': '/data'}])
        worker_command = result['services']['worker-nas']['command']
        self.assertEqual(worker_command[worker_command.index('-Q') + 1], 'nas_transfer,standardize')
        self.assertIn('worker-batch', apps)

    def test_wrong_existing_volume_is_rejected(self):
        self.live['api']['Mounts'][0]['Name'] = 'different-empty-volume'
        with self.assertRaisesRegex(ValueError, 'volume mismatch'):
            self.transform()

    def test_unknown_api_startup_is_rejected(self):
        self.config['services']['api']['command'] = ['custom-start.sh']
        with self.assertRaisesRegex(ValueError, 'internal port'):
            self.transform()

    def test_custom_bootstrap_entrypoint_requires_review(self):
        self.config['services']['api']['entrypoint'] = ['/seed-users.sh']
        with self.assertRaisesRegex(ValueError, 'entrypoint'):
            self.transform()

    def test_environment_dollars_remain_literal_in_compose(self):
        escaped = plan.escape_dollars({'environment': {'SECRET': 'keep$literal${value}'}})
        self.assertEqual(escaped['environment']['SECRET'], 'keep$$literal$${value}')


if __name__ == '__main__':
    unittest.main()
