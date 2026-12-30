#!/usr/bin/env python3
"""Build and export a credential-free application release. Never touches running services."""
import argparse
from datetime import datetime, timezone
import hashlib
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent.parent
EXCLUDE = shutil.ignore_patterns('.git', '.venv', 'node_modules', '__pycache__', '*.pyc',
                                '.env', '.env.*', '.app_credentials.json', 'config.env',
                                'work_data', 'nas_data', 'logs', 'dist', '.pytest_cache')


def run(args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def inspect_image(name):
    return json.loads(run(['docker', 'image', 'inspect', name], capture_output=True).stdout)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, default=ROOT, help='Reviewed merged source tree, if different from this checkout')
    parser.add_argument('--runtime-base', default='unified_platform-api:latest')
    parser.add_argument('--gateway-base', default='unified_platform-nginx:latest')
    parser.add_argument('--desktop-source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    source_root = args.source_root.resolve()
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        raise SystemExit('Output directory must be new or empty; keep previous releases intact.')
    output.mkdir(parents=True, exist_ok=True)
    os.chmod(output, 0o700)
    api_base, web_base = inspect_image(args.runtime_base), inspect_image(args.gateway_base)
    dependency_hash = hashlib.sha256((source_root / 'backend/pyproject.toml').read_bytes()).hexdigest()
    actual = run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sha256sum',
                  api_base['Id'], '/app/pyproject.toml'], capture_output=True).stdout.split()[0]
    if dependency_hash != actual:
        raise SystemExit('Runtime dependencies changed. Build and test a fresh dependency base first.')
    if not (args.desktop_source / 'desktop_app.py').is_file():
        raise SystemExit('Desktop source must contain desktop_app.py')
    if shutil.disk_usage(output).free < 10 * 1024**3:
        raise SystemExit('Need at least 10 GiB available to build and export the release.')
    release = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    api_tag, web_tag = f'datanexus-api:{release}', f'datanexus-web:{release}'
    with tempfile.TemporaryDirectory(prefix='datanexus-release-') as tmp:
        stage = Path(tmp)
        for part in ('app', 'alembic'):
            shutil.copytree(source_root / 'backend' / part, stage / 'backend' / part, ignore=EXCLUDE)
        shutil.copy2(source_root / 'backend/alembic.ini', stage / 'backend/alembic.ini')
        shutil.copytree(source_root / 'frontend', stage / 'frontend', ignore=EXCLUDE)
        desktop = stage / 'desktop'
        desktop.mkdir()
        # Allowlisted source only. Never package workstation credentials/configuration.
        for directory in ('annotator_agent', 'assets', 'scripts'):
            if (args.desktop_source / directory).is_dir():
                shutil.copytree(args.desktop_source / directory, desktop / directory, ignore=EXCLUDE)
        for path in args.desktop_source.iterdir():
            if path.is_file() and (path.suffix in ('.py', '.sh', '.ps1', '.bat')
                                   or path.name in ('README.md', 'requirements_agent.txt', 'requirements_editor.txt')):
                shutil.copy2(path, desktop / path.name)
        files = {str(p.relative_to(stage)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(stage.rglob('*')) if p.is_file()}
        source_hash = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        for kind, tag, base_key, base_id in (
            ('api', api_tag, 'RUNTIME_BASE', api_base['Id']),
            ('web', web_tag, 'GATEWAY_BASE', web_base['Id']),
        ):
            # Docker ARG in FROM accepts an image tag; pin a local tag to the inspected ID.
            base_tag = f'datanexus-release-base-{kind}:{release}'
            run(['docker', 'tag', base_id, base_tag])
            run(['docker', 'build', '--pull=false', '--build-arg', f'{base_key}={base_tag}',
                 '--build-arg', f'RELEASE_ID={release}', '-f',
                 str(ROOT / f'deploy/image-release/Dockerfile.{kind}'), '-t', tag, str(stage)])
    manifest = {
        'release': release, 'architecture': api_base['Architecture'],
        'api_image': api_tag, 'web_image': web_tag,
        'api_image_id': inspect_image(api_tag)['Id'], 'web_image_id': inspect_image(web_tag)['Id'],
        'runtime_base_id': api_base['Id'], 'gateway_base_id': web_base['Id'],
        'source_sha256': source_hash, 'files': files,
        'dependency_model': 'Exact tested runtime image plus packaged source; no dependency reinstall',
        'contains_database_or_user_files': False,
    }
    (output / 'release.json').write_text(json.dumps(manifest, indent=2) + '\n')
    archive = output / f'datanexus-{release}.images.tar.gz'
    with gzip.open(archive, 'wb', compresslevel=1) as target:
        with subprocess.Popen(['docker', 'image', 'save', api_tag, web_tag], stdout=subprocess.PIPE) as process:
            shutil.copyfileobj(process.stdout, target, length=8 * 1024 * 1024)
            if process.wait() != 0:
                raise SystemExit('Docker image export failed')
    for name in ('server-inventory.py', 'plan-server-release.py'):
        shutil.copy2(ROOT / 'scripts' / name, output / name)
    shutil.copy2(ROOT / 'deploy/image-release/README.md', output / 'README.md')
    sums = []
    for path in sorted(output.iterdir()):
        if path.is_file() and path.name != 'SHA256SUMS':
            with path.open('rb') as source:
                sums.append(f"{hashlib.file_digest(source, 'sha256').hexdigest()}  {path.name}\n")
    (output / 'SHA256SUMS').write_text(''.join(sums))
    print(f'Release prepared: {output}\nAPI: {api_tag}\nWeb: {web_tag}')


if __name__ == '__main__':
    main()
