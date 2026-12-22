#!/usr/bin/env python3
"""查询生产 Hub RabbitMQ (hub-production vhost) 各模型队列积压。"""
import json, subprocess, sys

SSH_KEY = '/Users/huron/.ssh/id_ed25519_ailab'
SSH_HOST = 'root@10.12.111.133'
SSH_PORT = '35208'
CMD = ('kubectl --kubeconfig=/etc/rancher/k3s/k3s.yaml -n moqi-hub-production '
       'exec hub-batch-mq-0 -- rabbitmqctl list_queues -p hub-production '
       'name messages messages_ready messages_unacknowledged consumers -q')


def fetch(timeout=25):
    args = ['ssh', '-i', SSH_KEY, '-p', SSH_PORT, '-o', 'ConnectTimeout=8',
            '-o', 'StrictHostKeyChecking=no', '-o', 'BatchMode=yes', SSH_HOST, CMD]
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    out = {}
    total = 0
    for line in r.stdout.splitlines():
        parts = line.strip().split('\t')
        if len(parts) < 5:
            continue
        name = parts[0]
        try:
            msg, ready, unack = int(parts[1]), int(parts[2]), int(parts[3])
        except ValueError:
            continue
        if name.startswith('moqi.model.'):
            if msg > 0:
                out[name.replace('moqi.model.', '')] = dict(msg=msg, ready=ready,
                                                           unack=unack)
            total += msg
    return {'total': total, 'queues': out, 'ts': __import__('time').time(),
            'error': None if r.returncode == 0 else (r.stderr[-200:] or 'rc=%s' % r.returncode)}


if __name__ == '__main__':
    print(json.dumps(fetch(), ensure_ascii=False))
