#!/usr/bin/env python3
"""Read-only Docker deployment inventory. Does not print environment/secret values."""
import argparse
import json
import platform
import socket
import subprocess


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True)


def inventory(project=None):
    ids = docker('ps', '-aq', '--filter', 'label=com.docker.compose.project').split()
    containers = json.loads(docker('inspect', *ids)) if ids else []
    projects = sorted({c['Config']['Labels']['com.docker.compose.project'] for c in containers})
    if project:
        containers = [c for c in containers if c['Config']['Labels']['com.docker.compose.project'] == project]
    result = {'hostname': socket.gethostname(), 'architecture': platform.machine(),
              'projects': projects, 'containers': []}
    for c in containers:
        labels = c['Config']['Labels']
        result['containers'].append({
            'name': c['Name'].lstrip('/'), 'project': labels.get('com.docker.compose.project'),
            'service': labels.get('com.docker.compose.service'), 'state': c['State']['Status'],
            'image_id': c['Image'], 'image_reference': c['Config']['Image'],
            'compose_files': labels.get('com.docker.compose.project.config_files'),
            'working_directory': labels.get('com.docker.compose.project.working_dir'),
            'ports': c['NetworkSettings']['Ports'],
            'mounts': [{k: m[k] for k in ('Type', 'Name', 'Source', 'Destination', 'RW') if k in m}
                       for m in c['Mounts']],
            'networks': sorted(c['NetworkSettings']['Networks']),
            'environment_variable_names': sorted(e.partition('=')[0] for e in c['Config']['Env']),
        })
    return result


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project')
    print(json.dumps(inventory(p.parse_args().project), indent=2))
