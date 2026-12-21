"""Entry point for receiver.pyz. Only the local installation selects paths and endpoints."""

import ipaddress
import json
import os
import re
import socket
import sys
from pathlib import Path

from hermes_compute.agents import agent_session
from hermes_compute.agents import session_windows


def require(value):
    if not value:
        raise ValueError('invalid receiver')


def settings(directory):
    path = directory / 'receiver.json'
    require(path.is_absolute() and path.resolve(strict=True) == path and path.is_file()
            and path.stat().st_nlink == 1 and path.stat().st_size <= 8192)
    policy = json.loads(path.read_bytes(), object_pairs_hook=agent_session._unique)
    require(set(policy) == {'host', 'user', 'cache', 'payload', 'ssh_source', 'controller',
                            'address', 'api_port', 'local_port', 'model'})
    require(policy['host'] == socket.gethostname() and policy['user'].casefold() == os.getlogin().casefold())
    client, _, _, _ = os.environ['SSH_CONNECTION'].split()
    require(ipaddress.ip_address(client) == ipaddress.ip_address(policy['ssh_source']))
    return policy


def receive(policy, line):
    require(len(line) <= 4096 and line.endswith(b'\n'))
    msg = json.loads(line, object_pairs_hook=agent_session._unique)
    require(set(msg) == {'controller', 'port', 'model', 'address', 'api_port',
                         'api_key', 'relay_key', 'attempt'})
    for key in ('controller', 'model', 'address', 'api_port'):
        require(msg[key] == policy[key])
    require(type(msg['port']) is int and 1024 <= msg['port'] <= 65535)
    require(re.fullmatch('[a-f0-9]{32}', msg['attempt']))
    for key in ('api_key', 'relay_key'):
        require(re.fullmatch('[a-f0-9]{64}', msg[key]))
    require(msg['api_key'] != msg['relay_key'])
    return msg


def main():
    require(os.name == 'nt' and sys.flags.isolated and sys.flags.no_site
            and sys.flags.dont_write_bytecode and sys.version_info >= (3, 13) and sys.argv[1:] in ([], ['--check']))
    archive = Path(sys.argv[0])
    require(archive.name == 'receiver.pyz' and archive.resolve(strict=True) == archive
            and archive.stat().st_nlink == 1)
    policy = settings(archive.parent)
    payload = Path(policy['payload'])
    lib = payload / 'venv/Lib/site-packages'
    require(lib.is_absolute() and lib.resolve(strict=True) == lib and lib.is_dir())
    sys.path.append(str(lib))
    import psutil

    proc = psutil.Process()
    require(proc.pid == os.getpid() and proc.create_time() > 0
            and proc.username().split('\\')[-1].casefold() == policy['user'].casefold())
    if sys.argv[1:]:
        # A check cannot start a Gateway, make a profile or read any conversation.
        for path in (payload / 'bin/hermes.exe', payload / 'hermes-agent/run_agent.py', Path(sys.executable), Path(psutil.__file__)):
            require(path.resolve(strict=True) == path and path.is_file() and path.is_relative_to(payload))
        cache = Path(policy['cache'])
        require(cache.resolve(strict=True) == cache and cache.is_dir() and os.access(cache, os.W_OK))
        ports = {policy['api_port'], policy['local_port']}
        free = not any(c.status == 'LISTEN' and c.laddr.port in ports for c in psutil.net_connections(kind='tcp'))
        local = any(a.address == policy['address'] for group in psutil.net_if_addrs().values() for a in group)
        require(local)
        print(json.dumps(dict(ready=free and not any(cache.iterdir()), host=policy['host'],
                              model=policy['model'], port=policy['api_port'])), flush=True)
        return
    msg = receive(policy, sys.stdin.buffer.readline(4097))
    peer = session_windows.Gateway(
        payload, policy['model'], f"http://{policy['controller']}:{msg['port']}/v1",
        policy['address'], policy['api_port'], policy['local_port'], msg['api_key'], msg['relay_key'],
    )
    receipt = session_windows.serve(Path(policy['cache']), peer)
    print(json.dumps(dict(receipt, attempt=msg['attempt'])), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Never echo the input, paths, gateway environment or diagnostic payload to the channel.
        sys.exit(2)
