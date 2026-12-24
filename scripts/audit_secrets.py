"""Scan reachable Git blobs for credential patterns and locally configured secrets.

Reports object IDs and paths only. Never prints matched values.
"""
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
DEVELOPMENT_PLACEHOLDERS = {
    'replace-with-a-long-random-secret', 'dev-only-change-this-secret',
    'replace-with-assessment-webhook-secret', 'replace-with-a-private-webhook-secret',
}


def main():
    env = {**(dotenv_values('.env') if Path('.env').exists() else {}), **os.environ}
    secrets = [str(env[k]).encode() for k in ('AI_API_KEY', 'JWT_SECRET', 'WEBHOOK_SECRET')
               if env.get(k) and len(str(env[k])) >= 16 and env[k] not in DEVELOPMENT_PLACEHOLDERS]
    objects = subprocess.check_output(['git', 'rev-list', '--objects', '--all'], text=True).splitlines()
    proc = subprocess.Popen(['git', 'cat-file', '--batch'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    findings, blobs, placeholders = [], 0, 0
    try:
        for item in objects:
            oid, _, path = item.partition(' ')
            proc.stdin.write((oid + '\n').encode())
            proc.stdin.flush()
            header = proc.stdout.readline().decode().split()
            if len(header) != 3:
                continue
            _, kind, size = header
            data = proc.stdout.read(int(size))
            proc.stdout.read(1)
            if kind != 'blob':
                continue
            blobs += 1
            if any(p.encode() in data for p in DEVELOPMENT_PLACEHOLDERS):
                placeholders += 1
            if path == '.env' or path.endswith('/.env') or any(p.search(data) for p in PATTERNS) or any(s in data for s in secrets):
                findings.append((oid[:12], path))
    finally:
        proc.stdin.close()
        proc.wait()
    print(f'Git blobs scanned: {blobs}; findings: {len(findings)}; '
          f'blobs with documented development placeholders: {placeholders}')
    for oid, path in findings:
        print(f'  {oid} {path}')
    raise SystemExit(bool(findings))


if __name__ == '__main__':
    main()
