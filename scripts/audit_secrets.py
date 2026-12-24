"""Audit reachable Git blobs and optionally the publishable working tree.

Values are compared in memory and are never printed. Private environment files
must be outside the repository. This check complements manual review.
"""
import argparse
import os
import re
import subprocess
from pathlib import Path

from dotenv import dotenv_values

PATTERNS = [re.compile(p) for p in (
    rb'AIza[0-9A-Za-z_-]{35}', rb'sk-(?:proj-)?[A-Za-z0-9_-]{24,}',
    rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
    rb'eyJ[A-Za-z0-9_-]{12,}\.eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}',
)]
PLACEHOLDERS = {
    'replace-with-a-long-random-secret', 'dev-only-change-this-secret',
    'replace-with-assessment-webhook-secret', 'replace-with-a-private-webhook-secret',
    'REPLACE_DATABASE_PASSWORD',
}
SECRET_KEYS = ('AI_API_KEY', 'JWT_SECRET', 'WEBHOOK_SECRET', 'POSTGRES_PASSWORD')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--private-env', type=Path, action='append', default=[])
    parser.add_argument('--worktree', action='store_true')
    args = parser.parse_args()
    envs = [dotenv_values('.env') if Path('.env').exists() else {}, os.environ]
    envs.extend(dotenv_values(path) for path in args.private_env)
    secrets = {str(env[k]).encode() for env in envs for k in SECRET_KEYS
               if env.get(k) and len(str(env[k])) >= 8 and env[k] not in PLACEHOLDERS}

    database_urls = re.compile(rb'postgres(?:ql)?(?:\+[a-z0-9_]+)?://[^\s/:@]+:([^\s/@]+)@', re.I)

    def has_database_password(data):
        for match in database_urls.finditer(data):
            password = match.group(1)
            if not password.startswith((b'REPLACE_', b'$', b'<', b'{')):
                return True
        return False

    def sensitive(path, data):
        return (Path(path).name == '.env' or
                (Path(path).name.startswith('.env.') and Path(path).name != '.env.example') or
                any(p.search(data) for p in PATTERNS) or has_database_password(data) or
                any(s in data for s in secrets))

    objects = subprocess.check_output(['git', 'rev-list', '--objects', '--all'], text=True).splitlines()
    proc = subprocess.Popen(['git', 'cat-file', '--batch'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    findings, blobs, files = [], 0, 0
    try:
        for item in objects:
            oid, _, path = item.partition(' ')
            proc.stdin.write((oid + '\n').encode())
            proc.stdin.flush()
            header = proc.stdout.readline().decode().split()
            if len(header) != 3:
                raise RuntimeError('Unable to inspect a Git object')
            _, kind, size = header
            data = proc.stdout.read(int(size))
            proc.stdout.read(1)
            if kind == 'blob':
                blobs += 1
                if sensitive(path, data):
                    findings.append((oid[:12], path))
            elif kind in ('commit', 'tag') and sensitive('', data):
                findings.append((oid[:12], kind))
    finally:
        proc.stdin.close()
        proc.wait()
    commits = subprocess.check_output(['git', 'rev-list', '--all'], text=True).splitlines()
    for commit in commits:
        names = subprocess.check_output(['git', 'ls-tree', '-r', '-z', '--name-only', commit])
        for raw in names.split(b'\0'):
            if raw:
                name = os.fsdecode(raw)
                if Path(name).name == '.env' or (Path(name).name.startswith('.env.')
                        and Path(name).name != '.env.example'):
                    findings.append((commit[:12], name))
    if args.worktree:
        paths = subprocess.check_output(
            ['git', 'ls-files', '-z', '--cached', '--others', '--exclude-standard']).split(b'\0')
        for raw in set(paths) - {b''}:
            path = os.fsdecode(raw)
            p = Path(path)
            if p.is_file() and not p.is_symlink():
                files += 1
                if sensitive(path, p.read_bytes()):
                    findings.append(('worktree', path))
    print(f'Git blobs scanned: {blobs}; commits checked: {len(commits)}; worktree files scanned: {files}; findings: {len(findings)}')
    for oid, path in findings:
        print(f'  {oid} {path}')
    raise SystemExit(bool(findings))


if __name__ == '__main__':
    main()
