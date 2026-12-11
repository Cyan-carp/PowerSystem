"""Run Python inside the production VM through the PVE host's `qm guest exec`.

The VM is only reachable via the host, so every server-side call goes through here.
Timeouts are deliberately tight: `qm guest exec` gets 40s and the local ssh wrapper
55s, so a hung guest surfaces as an error instead of a silent stall.
"""
import json
import subprocess
import sys

sys.stdout.reconfigure(encoding='utf-8')

DEFAULT_HOST = 'root@192.168.111.3'
DEFAULT_VM = '117'
GUEST_TIMEOUT = 40


def remote(code, host=DEFAULT_HOST, vm=DEFAULT_VM):
    command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', host,
               'qm guest exec ' + vm + ' --timeout ' + str(GUEST_TIMEOUT) +
               ' --pass-stdin 1 -- /usr/bin/python3 -']
    p = subprocess.run(command, input=code, capture_output=True, text=True,
                       encoding='utf-8', timeout=GUEST_TIMEOUT + 15)
    if p.returncode:
        raise RuntimeError(p.stderr)
    reply = json.loads(p.stdout)
    if reply.get('exitcode') != 0:
        raise RuntimeError(reply.get('err-data', '') + reply.get('out-data', ''))
    return reply.get('out-data', '')
