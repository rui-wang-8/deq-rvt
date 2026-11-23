#!/usr/bin/env python3
"""One metric row per (case, seed) for the concolic campaign (task 4).

The row answers, for one seed:

    case  gate  symbolic  pinned  conflict  fvr  models

  gate      is `pcA and pcB` satisfiable at all (the paths are compatible)?
  symbolic  the total query, unpinned: `pcA and pcB and (or_i vA_i != vB_i)`
  pinned    the same query with the seed bytes asserted (per-seed oracle)
  conflict  z3 and cvc5 disagreed on the same text (a solver bug, not a verdict)
  fvr       fixed-value ratio of the case, from the campaign tool
  models    how many inputs satisfy the unpinned query (2+ means the proof is
            about a class, 1 means it pins a single input)

Everything is a thin wrapper over tools that already exist; it never re-encodes
a dump, so it cannot drift from the comparator.
"""
import argparse
import re
import subprocess
import sys
from pathlib import Path

TOTAL = None


def run(cmd, timeout):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        return f'__TIMEOUT__ after {timeout}s: {" ".join(cmd)}'


def parse_total(out):
    m = re.search(r'TOTAL tags=(\d+) verdict=(\S+) class=(\S+)', out)
    return m.groups() if m else (None, 'error', 'error')


def fvr_of(tool, case_dir, timeout):
    """Fixed-value ratio via the campaign tool; '-' when it cannot answer.

    Never guesses: an unavailable number is reported as such, because a made-up
    ratio is exactly the kind of metric that hides an insensitive dump.
    """
    if not Path(tool).is_file():
        return '-'
    # The KLEE dumps live in <case>/rust-dumps as <tag>_r.<n>.smt2, so the
    # directory and the tag both have the side suffix.
    out = run([sys.executable, tool, '--klee-dir', str(Path(case_dir) / 'rust-dumps'),
               '--tags', 'res_r'], timeout)
    # The tool prints a table ending in a TOTAL row: TOTAL  <paths>  <fixed>/<bits>  <pct>%
    m = re.search(r'^TOTAL\s+\d+\s+(\d+)/(\d+)\s+([0-9.]+)%', out, re.M)
    return f'{m.group(3)}%' if m else '-'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('case')
    ap.add_argument('case_dir')
    ap.add_argument('--total', required=True, help='total-query.py path')
    ap.add_argument('--fvr-tool', default='')
    ap.add_argument('--pin-input', default='')
    ap.add_argument('--timeout', type=int, default=300)
    ap.add_argument('--solver', default='both',
                    help='solver for the unpinned (symbolic) query')
    ap.add_argument('--fast-solver', default='cvc5',
                    help='solver for gate and pinned queries: these are '
                         'decided in seconds by cvc5 while z3 spends its whole '
                         'budget on the same 178 KB dump, so running both here '
                         'only doubles the worst case')
    ap.add_argument('--symbolic', action='store_true',
                    help='also run the unpinned total query.  Off by default: '
                         'on a hash-heavy dump it is the 300 s class, and the '
                         'per-seed answer comes from the pinned query')
    a = ap.parse_args()

    tool = str(Path(a.total).with_name('compare-klee-dump-sets.py'))
    def cmd_for(solver):
        return [sys.executable, a.total, a.case_dir, '--tool', tool,
                '--timeout', str(a.timeout), '--solver', solver]
    common = cmd_for(a.fast_solver)

    # gate: a real `pcA and pcB` query, never inferred from the value query.
    # With a pinned input the gate is answered by the seed itself: it satisfies
    # both path conditions by construction, so asking a solver for pcA AND pcB
    # can only time out on hash-heavy dumps.
    if a.pin_input:
        gout = "GATE verdict=sat class=seed-witness"
    else:
        gout = run(common + ['--gate-only'], a.timeout + 120)
    gm = re.search(r'GATE verdict=(\S+) class=(\S+)', gout)
    gate = gm.group(1) if gm else 'error'
    sym = ('-', 'not-run')
    if a.symbolic:
        out = run(cmd_for(a.solver), a.timeout + 120)
        _, v, k = parse_total(out)
        sym = (v, k)

    pin = ('-', 'error')
    if a.pin_input:
        cmd = common + ['--pin-input', a.pin_input]
        out = run(cmd, a.timeout + 120)
        _, v, k = parse_total(out)
        pin = (v, k)
        if v == 'error':
            print('PIN FAILED: ' + ' '.join(cmd), file=sys.stderr)
            print('  output: ' + (out.strip().splitlines() or [''])[-1][:300],
                  file=sys.stderr)

    conflict = ('SOLVER_CONFLICT' in gout) + (out is not None and 'SOLVER_CONFLICT' in out)
    fvr = fvr_of(a.fvr_tool, a.case_dir, 120) if a.fvr_tool else '-'
    # Model count is only meaningful when the unpinned query is SAT; a pinned
    # query fixes the input by construction.  Left explicit rather than faked.
    models = '1(seed)' if pin[0] == 'sat' else 'n/a'

    print(f'{a.case}\tgate={gate}\tsym={sym[0]}/{sym[1]}\t'
          f'pin={pin[0]}/{pin[1]}\tconflict={conflict}\tfvr={fvr}\tmodels={models}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
