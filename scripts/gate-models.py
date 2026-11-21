#!/usr/bin/env python3
"""How many inputs satisfy the paired path conditions?

`pcA AND pcB` is the gate: if it has exactly one model, a proof over that path
covers a single input, and every "equivalent" verdict is a point fact.  If it
has two or more, the path covers a class.

Method (no solver-internal API): ask the gate query for one model, then ask
again with that model blocked.  Two answers `sat` means >= 2 models.

Usage: gate-models.py CASE_DIR [--tool TOTAL_QUERY] [--timeout S]
"""
import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

STDIN = re.compile(r'\(declare-fun\s+(stdin\d+)\s')


def run(cmd, timeout):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        return ''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('case_dir')
    ap.add_argument('--tool', default=str(Path(__file__).with_name('total-query.py')))
    ap.add_argument('--timeout', type=int, default=120)
    a = ap.parse_args()

    q = Path(tempfile.mkdtemp()) / 'gate.smt2'
    out = run([sys.executable, a.tool, a.case_dir, '--tool',
               str(Path(a.tool).with_name('compare-klee-dump-sets.py')),
               '--gate-only', '--emit', str(q), '--timeout', str(a.timeout),
               '--solver', 'cvc5'], a.timeout + 60)
    if not q.is_file():
        print(f'models=error gate-cmd: {out.strip().splitlines()[-1:] }')
        return 1
    text = q.read_text()
    names = sorted(set(STDIN.findall(text)), key=lambda s: int(s[5:]))
    if not names:
        print('models=0(no stdin declared)')
        return 0

    # one model
    # inside the push scope, right after the check that produced the model
    with_model = text.replace('(check-sat)',
                              '(check-sat)\n(get-value (' + ' '.join(names) + '))', 1)
    qm = q.with_name('with_model.smt2')
    qm.write_text(with_model)
    got = run(['cvc5', '--incremental', '--produce-models', '--lang', 'smt2', str(qm)], a.timeout + 60)
    pairs = re.findall(r'\((stdin\d+)\s+(#x[0-9a-fA-F]+|#b[01]+|\(_ bv\d+ \d+\))\)', got)
    if not pairs:
        print('models=error no model in solver output')
        return 1

    # block that model
    block = '(assert (not (and ' + ' '.join(f'(= {n} {v})' for n, v in pairs) + ')))\n'
    qb = q.with_name('blocked.smt2')
    qb.write_text(text + block)
    got2 = run(['cvc5', '--incremental', '--produce-models', '--lang', 'smt2', str(qb)], a.timeout + 60)
    second = 'sat' in got2.split()
    print(f'models={"2+" if second else "1"} bits={len(pairs)} '
          f'second={"sat" if second else got2.strip().splitlines()[-1:]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
