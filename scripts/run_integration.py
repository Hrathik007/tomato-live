"""Run the full destructive integration suite in a disposable Compose project.

Only the randomly named test project's containers and volumes are removed.
"""
import os
import socket
import subprocess
import sys
from pathlib import Path
from uuid import uuid4
from urllib.parse import quote
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def free_ports(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(('127.0.0.1', 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


def main():
    api, secondary, pg, redis = free_ports(4)
    project = 'tomato-test-' + uuid4().hex[:12]
    password = os.environ.get('POSTGRES_PASSWORD') or dotenv_values(ROOT / '.env').get('POSTGRES_PASSWORD')
    if not password:
        raise RuntimeError('Set POSTGRES_PASSWORD in .env')
    env = {**os.environ, 'POSTGRES_PASSWORD': password, 'COMPOSE_PROJECT_NAME': project,
           'COMPOSE_FILE': os.pathsep.join(str(ROOT / f) for f in
                ('docker-compose.yml', 'docker-compose.test.yml')),
           'API_PORT': str(api), 'TEST_POSTGRES_PORT': str(pg), 'TEST_REDIS_PORT': str(redis),
           'TOMATO_SECONDARY_PORT': str(secondary), 'TOMATO_BASE_URL': f'http://127.0.0.1:{api}',
           'DATABASE_URL': f'postgresql+psycopg://tomato:{quote(password, safe="")}@127.0.0.1:{pg}/tomato',
           'REDIS_URL': f'redis://127.0.0.1:{redis}/0', 'AI_ENABLED': 'false'}
    docker = env.get('DOCKER_BINARY', 'docker')
    def compose(*args, check=True):
        return subprocess.run([docker, 'compose', *args], cwd=ROOT, env=env, check=check)
    try:
        print(f'Starting isolated integration project {project}', flush=True)
        compose('up', '-d', '--build', '--wait', '--scale', 'dispatch-worker=2')
        return subprocess.run([sys.executable, '-m', 'pytest', '-o', 'addopts=', '-q', *sys.argv[1:]],
                              cwd=ROOT, env=env).returncode
    finally:
        compose('down', '--volumes', '--remove-orphans', check=False)


if __name__ == '__main__':
    raise SystemExit(main())
