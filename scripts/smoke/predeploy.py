'''Start a frozen binary on a scratch port and check it is the build it claims to be.

Runs before a deploy, against the exact file that will be swapped in: it must
report the expected --version and --build from /admin/dash/server, answer
/health, and take a chat request all the way to the pool (an empty pool means
the gateway's own 503 no_accounts_available, which is what proves the route
ran). Nothing here touches the live instance: its own config, its own port.

Only the Python standard library, so it runs under the host's python3 next to
the build tree. Exit status is non-zero on the first failed check.
'''
import argparse
import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


def request(port, key, path, body=None):
    headers = {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'}
    req = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), headers=headers,
                                 data=json.dumps(body).encode() if body else None,
                                 method='POST' if body else 'GET')
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw or b'{}')
        except ValueError:
            return exc.code, {}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--binary', required=True, help='frozen ZcodeGateway executable')
    parser.add_argument('--version', required=True, help='version the binary must report')
    parser.add_argument('--build', required=True, help='commit stamp the binary must report')
    parser.add_argument('--port', type=int, default=18499)
    parser.add_argument('--timeout', type=float, default=30.0, help='seconds to wait for startup')
    args = parser.parse_args()
    binary = Path(args.binary).resolve()
    if not binary.is_file():
        print('no such binary: %s' % binary)
        return 2

    key = 'probe-admin-key'
    with tempfile.TemporaryDirectory(prefix='predeploy.') as work:
        Path(work, 'config.yaml').write_text(
            'server:\n  host: 127.0.0.1\n  port: %d\n  admin_key: %s\n'
            'store:\n  sqlite_path: %s/probe.db\nupdate:\n  enabled: false\n' % (args.port, key, work))
        proc = subprocess.Popen([str(binary), '--config', 'config.yaml'], cwd=work,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            server = None
            deadline = time.monotonic() + args.timeout
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    print('binary exited during startup with status %d' % proc.returncode)
                    return 1
                try:
                    _, server = request(args.port, key, '/admin/dash/server')
                    break
                except (OSError, ValueError):
                    time.sleep(0.5)
            if server is None:
                print('binary did not answer /admin/dash/server within %.0fs' % args.timeout)
                return 1
            shown = (server.get('version'), server.get('build'))
            print('version/build: %s %s' % shown)
            if shown != (args.version, args.build):
                print('MISMATCH: expected %s %s (a stale build, or stale bytecode was bundled)'
                      % (args.version, args.build))
                return 1
            status, health = request(args.port, key, '/health')
            if status != 200 or health.get('status') != 'ok':
                print('health: HTTP %d %s' % (status, health))
                return 1
            print('health:', health.get('status'))
            status, reply = request(args.port, key, '/v1/chat/completions',
                                    {'model': 'GLM-5.4', 'messages': [{'role': 'user', 'content': 'hi'}]})
            code = (reply.get('error') or {}).get('code')
            print('non-stream route: HTTP %d %s' % (status, code))
            if status != 503 or code != 'no_accounts_available':
                print('chat route did not reach the pool: HTTP %d %s' % (status, reply))
                return 1
            print('probe ok')
            return 0
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == '__main__':
    sys.exit(main())
