"""Keep the 2026 queue running across service outages and long-paper pauses.

Each controller run rebuilds state from status.json, so a restart only loses the
in-flight API calls. The controller is the only writer, so nothing is left
running after it exits.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / 'pipeline'
STATUS = WORK / 'state/status.json'
CONTROLLER = WORK / 'run_2026_all.py'
LOG = WORK / 'supervisor.log'
MAX_RESTARTS = 60
SETTLED = {'verified', 'blocked'}


def emit(text):
    with LOG.open('a', encoding='utf-8') as handle:
        handle.write(text + '\n')
    print(text, flush=True)


def counts():
    data = json.loads(STATUS.read_text(encoding='utf-8'))['full_batch']
    result = {}
    for task in data['tasks']:
        result[task['status']] = result.get(task['status'], 0) + 1
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--parallel', type=int, default=3, help='Papers processed concurrently.')
    parser.add_argument('--timeout', type=int, default=900, help='Seconds allowed per API request.')
    parser.add_argument('--ocr-slots', type=int, default=0,
                        help='Papers allowed in local OCR at once; 0 = logical CPUs // 4.')
    args = parser.parse_args()
    missing = [name for name in ('GAOKAO_API_BASE', 'GAOKAO_API_KEY', 'GAOKAO_MODEL') if not os.environ.get(name)]
    if missing:
        # Restarting cannot fix configuration; fail once instead of looping.
        emit('SUPERVISOR_CONFIG_MISSING ' + ', '.join(missing))
        return 2
    environment = dict(os.environ)
    if args.ocr_slots:
        # Read by local_extraction.py under either controller.
        environment['GAOKAO_OCR_SLOTS'] = str(args.ocr_slots)
    restarts = 0
    while True:
        before = counts()
        command = [sys.executable, '-I', '-X', 'utf8', '-u', str(CONTROLLER)]
        emit(f'SUPERVISOR_START parallel={args.parallel} restart={restarts} counts={json.dumps(before, ensure_ascii=False)}')
        with (WORK / 'supervisor_run.log').open('a', encoding='utf-8') as log:
            code = subprocess.call([*command, '--parallel', str(args.parallel), '--timeout', str(args.timeout),
                                    '--allow-unverified-pilot'],
                                   cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env=environment)
        after = counts()
        emit(f'SUPERVISOR_EXIT code={code} counts={json.dumps(after, ensure_ascii=False)}')
        if not (set(after) - SETTLED):
            emit('SUPERVISOR_DONE all tasks settled')
            return 0
        if restarts >= MAX_RESTARTS:
            emit('SUPERVISOR_GIVE_UP restart limit reached')
            return 1
        restarts += 1
        time.sleep(60)


if __name__ == '__main__':
    raise SystemExit(main())
