#!/usr/bin/env python3
"""Generate a PRIVATE upgrade plan from the destination's live Compose project. Never deploys."""
import argparse
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys

CODE_MOUNTS = {'/app/app', '/app/alembic', '/app/local-app', '/usr/share/nginx/html'}
BACKEND_SERVICES = {'api', 'beat', 'flower', 'sync-worker', 'worker-reporting'}


def command(args):
    return subprocess.check_output(args, text=True)


def write_private(path, data):
    path.write_text(json.dumps(data, indent=2) + '\n')
    path.chmod(0o600)


def escape_dollars(value):
    if isinstance(value, str):
        return value.replace('$', '$$')
    if isinstance(value, list):
        return [escape_dollars(v) for v in value]
    if isinstance(value, dict):
        return {k: escape_dollars(v) for k, v in value.items()}
    return value


def external_resources(config, containers):
    """Fail if Compose points at different storage than the containers actually use."""
    for service, container in containers.items():
        if service not in config['services']:
            continue
        mounts = {m['Destination']: m for m in container['Mounts']}
        for mount in config['services'][service].get('volumes', []):
            if mount['target'] in CODE_MOUNTS:
                continue
            actual = mounts.get(mount['target'])
            if actual is None:
                raise ValueError(f'{service}: configured mount {mount["target"]} is not mounted live')
            if mount['type'] == 'volume':
                definition = config.get('volumes', {}).get(mount['source'], {})
                if definition.get('name') != actual.get('Name'):
                    raise ValueError(f'{service}: volume mismatch at {mount["target"]}; review manually')
            elif mount['type'] == 'bind' and os.path.realpath(mount['source']) != os.path.realpath(actual['Source']):
                raise ValueError(f'{service}: bind mount mismatch at {mount["target"]}; review manually')
    for key, value in config.get('volumes', {}).items():
        name = value.get('name')
        if not name:
            raise ValueError(f'Volume {key} has no resolved existing name')
        subprocess.run(['docker', 'volume', 'inspect', name], check=True, stdout=subprocess.DEVNULL)
        config['volumes'][key] = {'external': True, 'name': name}
    for key, value in config.get('networks', {}).items():
        name = value.get('name')
        if not name:
            raise ValueError(f'Network {key} has no resolved existing name')
        subprocess.run(['docker', 'network', 'inspect', name], check=True, stdout=subprocess.DEVNULL)
        config['networks'][key] = {'external': True, 'name': name}


def transform(config, manifest, containers, nginx_directory, ram_volume_name=None):
    result = copy.deepcopy(config)
    services = result['services']
    for required in ('api', 'worker-io', 'nginx'):
        if required not in services or required not in containers:
            raise ValueError(f'This planner requires the existing {required} service; map the server layout first')
    external_resources(result, containers)
    apps = []
    for name, service in services.items():
        if name in BACKEND_SERVICES or name.startswith('worker-'):
            apps.append(name)
            service['image'] = manifest['api_image']
            service.pop('build', None)
            service['pull_policy'] = 'never'
            service['volumes'] = [m for m in service.get('volumes', []) if m['target'] not in CODE_MOUNTS]
        elif name == 'nginx':
            apps.append(name)
            service['image'] = manifest['web_image']
            service.pop('build', None)
            service['pull_policy'] = 'never'
            service['volumes'] = [m for m in service.get('volumes', [])
                                  if m['target'] not in CODE_MOUNTS and not
                                  (m['target'] == '/etc/nginx' or m['target'].startswith('/etc/nginx/'))]
            service['volumes'].append({'type': 'bind', 'source': str(nginx_directory),
                                       'target': '/etc/nginx', 'read_only': True,
                                       'bind': {'create_host_path': False}})
    api_command = services['api'].get('command', [])
    api_text = api_command if isinstance(api_command, str) else ' '.join(api_command)
    port = re.search(r'--port(?:=|\s+)(\d+)', api_text)
    if not port:
        raise ValueError('Cannot determine existing API internal port; review its startup command first')
    services['api']['command'] = ['/app/.venv/bin/python', '-m', 'uvicorn', 'app.main:app',
                                  '--host', '0.0.0.0', '--port', port.group(1)]
    # Do not run bootstrap admin creation or automatic migrations during container startup.
    if services['api'].get('entrypoint'):
        raise ValueError('API has a custom entrypoint; review bootstrap behavior before proceeding')
    for name, queue in (('worker-nas', 'nas_transfer,standardize'), ('worker-batch', 'batch_processing')):
        if name not in services:
            service = copy.deepcopy(services['worker-io'])
            service.pop('container_name', None)
            service.pop('ports', None)
            service.pop('profiles', None)
            service.pop('healthcheck', None)
            service.pop('gpus', None)
            service.pop('deploy', None)
            service['mem_limit'] = '1g'
            service['cpus'] = 0.5
            service['command'] = ['/app/.venv/bin/python', '-m', 'celery', '-A',
                                  'app.workers.celery_app', 'worker', '-Q', queue, '-c', '1',
                                  f'--hostname={name}@%h', '-l', 'info']
            services[name] = service
            apps.append(name)
    if ram_volume_name:
        result.setdefault('volumes', {})['release_ram_staging'] = {'external': True, 'name': ram_volume_name}
        for name in apps:
            if name == 'nginx':
                continue
            service = services[name]
            target = '/app/ram_staging'
            if any(m['target'] == target for m in service.get('volumes', [])):
                raise ValueError(f'{name}: RAM staging is already mounted; review before replacing it')
            service.setdefault('volumes', []).append({'type': 'volume', 'source': 'release_ram_staging', 'target': target})
            service.setdefault('environment', {}).update({
                'RAM_STAGING_PATH': target, 'RAM_STAGING_MAX_BYTES': '2147483648',
                'RAM_STAGING_HIGH_WATERMARK': '0.80', 'RAM_STAGING_RESUME_WATERMARK': '0.65',
                'REQUIRE_RAM_TMPFS': 'true',
            })
    return result, apps


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--project', required=True)
    p.add_argument('--extra-compose', type=Path, action='append', default=[], help='Reviewed definition for an existing live service missing from the original files')
    p.add_argument('--ram-volume', help='Existing, separately provisioned shared 2 GiB tmpfs volume')
    p.add_argument('--release', type=Path, required=True, help='release.json from the transferred bundle')
    p.add_argument('--output', type=Path, required=True, help='New private directory for the server plan')
    args = p.parse_args()
    os.umask(0o077)
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    ids = command(['docker', 'ps', '-q', '--filter', f'label=com.docker.compose.project={args.project}']).split()
    if not ids:
        raise SystemExit('No running containers found for that project')
    live = json.loads(command(['docker', 'inspect', *ids]))
    containers = {}
    for container in live:
        labels = container['Config']['Labels']
        # Runtime images may inherit project/service labels; only Compose-created
        # containers carry these per-container management labels.
        if not labels.get('com.docker.compose.config-hash') or not labels.get('com.docker.compose.container-number'):
            continue
        if labels.get('com.docker.compose.oneoff', '').lower() == 'true':
            continue
        name = labels['com.docker.compose.service']
        if name in containers:
            raise SystemExit(f'Scaled service {name} requires a separate rollout review')
        containers[name] = container
    if 'api' not in containers:
        raise SystemExit('No api service found; inspect server-inventory.py output first')
    labels = containers['api']['Config']['Labels']
    directory = Path(labels['com.docker.compose.project.working_dir'])
    files = labels['com.docker.compose.project.config_files'].split(',')
    compose = ['docker', 'compose', '--project-directory', str(directory), '--project-name', args.project]
    if (directory / '.env').is_file():
        compose += ['--env-file', str(directory / '.env')]
    for file in files:
        if not Path(file).is_file():
            raise SystemExit(f'Original Compose file missing: {file}')
        compose += ['-f', file]
    for extra in args.extra_compose:
        compose += ['-f', str(extra.resolve())]
    config = json.loads(command(compose + ['--profile', '*', 'config', '--format', 'json']))
    # Refuse drift in existing published ports. The server configuration is the authority.
    for name, container in containers.items():
        if name not in config['services']:
            raise SystemExit(f'Live service {name} is missing from the original Compose configuration')
        expected = {(str(v['published']), str(v['target']), v.get('protocol', 'tcp'))
                    for v in config['services'][name].get('ports', []) if v.get('published')}
        actual = {(v['HostPort'], k.split('/')[0], k.split('/')[1])
                  for k, values in container['NetworkSettings']['Ports'].items() for v in (values or [])}
        if expected != actual:
            raise SystemExit(f'{name}: published ports differ between files and running containers; review first')
        for mapping in config['services'][name].get('ports', []):
            if mapping.get('host_ip'):
                key = f'{mapping["target"]}/{mapping.get("protocol", "tcp")}'
                bindings = container['NetworkSettings']['Ports'].get(key) or []
                if not any(b['HostIp'] == mapping['host_ip'] for b in bindings):
                    raise SystemExit(f'{name}: port bind address differs; review first')
        # Keep the environment actually in use, including the current signing/encryption keys.
        config['services'][name]['environment'] = dict(e.split('=', 1) for e in container['Config']['Env'] if '=' in e)
        config['services'][name].pop('env_file', None)
    manifest = json.loads(args.release.read_text())
    architecture = command(['docker', 'info', '--format', '{{.Architecture}}']).strip()
    if architecture not in ({'amd64': ('amd64', 'x86_64'), 'arm64': ('arm64', 'aarch64')}.get(manifest['architecture'], ())):
        raise SystemExit('Server architecture differs from the release image; build for the destination architecture')
    for key in ('api', 'web'):
        image_id = command(['docker', 'image', 'inspect', manifest[f'{key}_image'], '--format', '{{.Id}}']).strip()
        if image_id != manifest[f'{key}_image_id']:
            raise SystemExit(f'{key} image does not match the release manifest')
    nginx_directory = output / 'nginx'
    subprocess.run(['docker', 'cp', f'{containers["nginx"]["Id"]}:/etc/nginx', str(nginx_directory)], check=True)
    if args.ram_volume:
        volume = json.loads(command(['docker', 'volume', 'inspect', args.ram_volume]))[0]
        if (volume.get('Options') or {}).get('type') != 'tmpfs':
            raise SystemExit('Requested RAM staging volume is not a tmpfs volume')
    desired, apps = transform(config, manifest, containers, nginx_directory, args.ram_volume)
    # Pin old application image IDs for code rollback. Schema rollback is a separate reviewed operation.
    rollback = copy.deepcopy(config)
    for name, container in containers.items():
        rollback['services'][name]['image'] = container['Image']
        rollback['services'][name].pop('build', None)
        rollback['services'][name]['pull_policy'] = 'never'
    # Code rollback must not invoke an older migration tree or reset users.
    rollback['services']['api']['command'] = desired['services']['api']['command']
    write_private(output / 'rollback.compose.json', escape_dollars(rollback))
    write_private(output / 'release.compose.json', escape_dollars(desired))
    subprocess.run(['docker', 'compose', '-f', str(output / 'release.compose.json'), 'config', '--quiet'], check=True)
    write_private(output / 'review.json', {
        'project': args.project, 'release': manifest['release'],
        'application_services': apps, 'database_and_redis_recreated': False,
        'all_existing_volumes_and_networks_external': True,
        'published_ports': {k: v.get('ports', []) for k, v in desired['services'].items()},
        'next_steps': ['Review plan privately; files contain server secrets',
                       'Quiesce writes and drain workers; back up and test restore of DB and durable files',
                       'Review Alembic current/heads and pending migrations on an isolated restore',
                       'Run migration explicitly only after backups and compatibility review',
                       'Recreate application services only, with --no-deps and --no-build',
                       'Verify counts, existing files, annotation resume, NAS transfers and job progression'],
    })
    print(f'PRIVATE plan generated at {output}. No services were changed.')
    print('Keep Compose JSON files private: they contain existing server environment values.')
    print('Application services: ' + ', '.join(apps))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, subprocess.CalledProcessError) as exc:
        print(f'Plan stopped: {exc}', file=sys.stderr)
        sys.exit(1)
