#!/usr/bin/env python3
"""One query for all mapped outputs of a concolic case (task 3).

The per-tag comparator answers, for each dump tag, `pcA and pcB and (vA != vB)`.
That is a set of partial proofs.  This tool asks the single question the
campaign actually wants:

    pcA and pcB and (vA_1 != vB_1 or vA_2 != vB_2 or ... )

i.e. is there ONE input, on the two paths, whose mapped outputs disagree
anywhere.  `--pin-input` instantiates the input to the seed (the per-seed
oracle), `--solver both` runs z3 and cvc5 on the same text and reports a
disagreement as a conflict.

It reuses the comparator module for parsing, the stdin-to-byte normalisation,
the per-side renaming and the batch solver, so the encoding cannot drift from
the per-tag path.
"""
import argparse
import importlib.util
import sys
from pathlib import Path

TAGS = ['code', 'res', 'w1', 'w2', 'ref', 'st', 'wr', 'halt', 'olen', 'out']


def load_cmp(path):
    spec = importlib.util.spec_from_file_location('cmp', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('case_dir')
    ap.add_argument('--tool', required=True, help='compare-klee-dump-sets.py path')
    ap.add_argument('--tags', default=','.join(TAGS))
    ap.add_argument('--timeout', type=int, default=300)
    ap.add_argument('--solver', choices=['z3', 'cvc5', 'both'], default='both')
    ap.add_argument('--pin-input', default=None)
    ap.add_argument('--emit', default=None, help='write the assembled query here')
    ap.add_argument('--no-gate', action='store_true',
                    help='skip the pcA and pcB gate: the value query itself is '
                         'the question, and a SAT model witnesses compatibility')
    ap.add_argument('--gate-only', action='store_true',
                    help='ask only whether pcA and pcB are compatible')
    ap.add_argument('--assume-all', action='store_true',
                    help='pass the path conditions as assumptions too, so no '
                         'formula is asserted.  Asserting them makes z3 simplify '
                         'a PC of tens of KB at assert time, which :timeout does '
                         'not cover - measured: a single wr tag (76-byte value) '
                         'took 181 s and timed out because of its PCs.')
    ap.add_argument('--assume', action='store_true',
                    help='ask the negated goal with (check-sat-assuming ...) '
                         'instead of (assert ...) + (check-sat).  Asserting a '
                         'MB-sized value equality makes z3 simplify it at '
                         'assert time, which is NOT covered by :timeout and '
                         'takes minutes on the storage-heavy dumps; an '
                         'assumption is handed to the solver, where the '
                         'budget applies.  Measured on balanceOf-B-L100-V0: '
                         'assert >90 s (killed, timeout ignored) vs assume '
                         '31 s at a 30 s budget (unknown).')
    a = ap.parse_args()

    m = load_cmp(a.tool)
    case = Path(a.case_dir)
    tags = [t for t in a.tags.split(',') if t]

    decls, extras, exprs, pcs = [], [], {}, {}
    for t in tags:
        def pick(d, stem):
            # dumps are stored gzipped after every run; fall back to plain
            gz = d / (stem + '.gz')
            return gz if gz.is_file() else d / stem
        va = pick(case / 'rust-dumps', f'{t}_r.1.smt2')
        vb = pick(case / 'c-dumps', f'{t}_c.1.smt2')
        pca_p = pick(case / 'rust-dumps', f'{t}_r.1.pc.smt2')
        pcb_p = pick(case / 'c-dumps', f'{t}_c.1.pc.smt2')
        if not (va.is_file() and vb.is_file() and pca_p.is_file() and pcb_p.is_file()):
            continue
        da, wa, ea, xa = m.parse_dump(va)
        db, wb, eb, xb = m.parse_dump(vb)
        pda, pca = m.parse_pc(pca_p)
        pdb, pcb = m.parse_pc(pcb_p)
        norm = m.make_byte_input_normalizer(['stdin', 'txvalue'])
        ea, eb = norm(ea), norm(eb)
        pca, pcb = norm(pca), norm(pcb)
        w = max(wa, wb, 64)
        exprs[t] = (m.widen_to(ea, wa, w), m.widen_to(eb, wb, w),
                    [norm(x) for x in xa] + [norm(x) for x in xb])
        pcs[t] = (pca, pcb)
        decls += da + db + pda + pdb

    if not exprs:
        print('TOTAL pairs=0 (no tag has both sides)')
        return 2

    names = m.declared_names(decls)
    ren_a = m.make_renamer(names, 'a_')
    ren_b = m.make_renamer(names, 'b_')
    decl_block = '\n'.join(sorted({d for d in decls if not d.startswith('(declare-fun stdin ')}))
    # Every tag contributes its own copy of the same declarations; a repeated
    # declare-fun is a Z3 error, so the block is a set.
    text_a = ' '.join(pcs[t][0] for t in exprs) + ' ' + \
             ' '.join(x for t in exprs for x in exprs[t][2])
    text_b = ' '.join(pcs[t][1] for t in exprs) + ' ' + \
             ' '.join(x for t in exprs for x in exprs[t][2])
    decl_block = m.drop_array_decl(decl_block.split('\n'), ['stdin', 'txvalue'])
    # Every byte variable that appears anywhere - path conditions, extras and
    # the value expressions themselves - needs a declaration; deriving them from
    # the path conditions alone leaves stdinK undeclared when K appears only in
    # a value.
    all_text = ' '.join([text_a, text_b] + [exprs[t][0] + ' ' + exprs[t][1]
                                            for t in exprs])
    decl_block = m.add_byte_decls(decl_block, all_text)
    decl_block = '\n'.join(ren_a(d) for d in decl_block)

    pin = ''
    if a.pin_input:
        raw = Path(a.pin_input).read_text().strip()
        if raw.startswith('0x'):
            raw = raw[2:]
        data = bytes.fromhex(raw)
        pin = ''.join(f'(assert (= stdin{i} #x{b:02x}))\n' for i, b in enumerate(data))
        # Asserting a byte that no dump mentions still needs its declaration.
        decl_block += ''.join(
            f'\n(declare-fun stdin{i} () (_ BitVec 8))'
            for i in range(len(data))
            if f'stdin{i} ' not in decl_block and f'stdin{i})' not in decl_block)

    lines = ['(push 1)']
    # A concolic run dumps every tag from ONE path, so `pca`/`pcb` are the same
    # text for every tag.  Asserting them once per tag made the query N_tags x
    # larger than the conjunction it encodes (measured: 3.03 MB vs 0.56 MB of
    # dumps for approve-100-0, and cvc5 needs the bytes before it can dedupe).
    # Assert each distinct condition once; the conjunction is unchanged.
    asserted = set()
    assumed = []
    for t in exprs:
        pca, pcb = pcs[t]
        for text in (ren_a(pca), ren_b(pcb)):
            if text not in asserted:
                asserted.add(text)
                if a.assume_all:
                    assumed.append(text)
                else:
                    lines.append(f'(assert {text})')
        for x in exprs[t][2]:
            if x not in asserted:
                asserted.add(x)
                if a.assume_all:
                    assumed.append(x)
                else:
                    lines.append(f'(assert {x})')
    lines.append(pin.rstrip() if pin else '')
    if not a.gate_only:
        eqs = ' '.join(f'(= {ren_a(exprs[t][0])} {ren_b(exprs[t][1])})'
                       for t in exprs)
        if a.assume_all:
            lines.append('(check-sat-assuming (' + ' '.join(assumed) +
                         f' (not (and {eqs}))))')
        elif a.assume:
            lines.append(f'(check-sat-assuming ((not (and {eqs}))))')
        else:
            lines.append(f'(assert (not (and {eqs})))')
    if a.gate_only or not a.assume:
        lines.append('(check-sat)')
    lines.append('(pop 1)')
    query = '\n'.join(x for x in lines if x is not None)

    if a.emit:
        Path(a.emit).write_text(decl_block + '\n' + query + '\n')
    answers = m.run_z3_batch(decl_block + '\n', [query], 'z3' if a.solver == 'z3' else 'cvc5',
                             a.timeout, solver=a.solver)
    verdict = answers[0] if answers else 'z3_error'
    kind = {'unsat': 'equivalent', 'sat': 'DIVERGENCE', 'timeout': 'timeout',
            'solver_conflict': 'SOLVER_CONFLICT'}.get(verdict, 'error')
    # A query whose value expressions mention no input byte is constant: the
    # negation is false (or the path condition is unsat) whatever the input is,
    # so `unsat` proves nothing about the input-dependent behaviour.  Report
    # that as its own class instead of calling it equivalent
    # (CONCOLIC-CONSENSUS 14.3); the batch records the class verbatim.
    if verdict == 'unsat':
        values_text = ' '.join(exprs[t][0] + ' ' + exprs[t][1] for t in exprs)
        if 'stdin' not in values_text:
            kind = 'vacuous'
    if a.gate_only:
        print(f'GATE verdict={verdict} class={kind} solver={a.solver} '
              f'pinned={bool(a.pin_input)}')
        return 0 if verdict == 'sat' else (1 if verdict == 'unsat' else 3)
    print(f'TOTAL tags={len(exprs)} verdict={verdict} class={kind} '
          f'solver={a.solver} pinned={bool(a.pin_input)}')
    return 0 if verdict == 'unsat' else (1 if verdict == 'sat' else 3)


if __name__ == '__main__':
    # The dumps nest thousands of terms deep (a 69-byte transfer dump), so the
    # S-expression reader needs a big stack, not just a big limit.
    import threading
    sys.setrecursionlimit(200000)
    threading.stack_size(512 * 1024 * 1024)
    rc = []
    t = threading.Thread(target=lambda: rc.append(main()))
    t.start(); t.join()
    sys.exit(rc[0] if rc else 4)
