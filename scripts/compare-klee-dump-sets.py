#!/usr/bin/env python3
"""Compare two sets of KLEE klee_dump_expr dumps for total equivalence.

Both sides explore the same computation; each explored path writes
<dir>/<tag>.<id>.smt2 (value) and <dir>/<tag>.<id>.pc.smt2 (path
condition).  The two implementations may partition the input domain
differently, so the dumps are compared as a CROSS PRODUCT with a path
compatibility gate (the deq INCOMPATIBLE_PATHS rule):

  for every path a of side A and path b of side B:
    if   pc_a AND pc_b           is UNSAT  -> skip (incompatible paths)
    if   pc_a AND pc_b AND va!=vb is UNSAT -> ok (agree on the overlap)
    else                                      -> genuine disequivalence

Value dumps can contain array-initializer asserts (for the concrete
constant arrays the expression reads) in addition to the final value
assert; all of those asserts are constraints and are included.  The two
sides name their arrays independently (KLEE numbers const arrays per
run), so all arrays except the shared inputs (names starting with
"stdin") are renamed with a per-side prefix before the queries are
built.

Usage: compare-klee-dump-sets.py A_DIR B_DIR --tag TAG [--z3 z3]
       [--timeout 120] [--max-pairs N] [--max-side-paths N]

Prints a summary line:
    DUMPSET_OK pairs=N unsat=N sat=0 timeout=0 incompatible=N all_ok=true
Exit codes: 0 = equivalent, 1 = disequivalence/timeout.
"""
import gzip
import argparse

class UnpinnedDump(Exception):
    pass
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def sexp_tokens(text):
    return re.findall(r'\(|\)|[^\s()]+', text)


def parse_sexp(tokens, i=0):
    assert tokens[i] == '('
    i += 1
    out = []
    while tokens[i] != ')':
        if tokens[i] == '(':
            node, i = parse_sexp(tokens, i)
            out.append(node)
        else:
            out.append(tokens[i])
            i += 1
    return out, i + 1


def find_assert_expr(node):
    if not isinstance(node, list):
        return None
    if node and node[0] == 'assert':
        return node[1]
    for child in node:
        r = find_assert_expr(child)
        if r is not None:
            return r
    return None


def is_zero_bv(node):
    if isinstance(node, list):
        return len(node) == 3 and node[0] == '_' and node[1] == 'bv0'
    return node.startswith('(_ bv0 ')


def strip_outer_zero_eq(node):
    """Strip ONLY the dump's outer `(= (_ bv0 W) EXPR)` wrapper.

    KLEE normalizes `x != 0` into `(= false (= (_ bv0 W) x))`, so inner
    `(= (_ bv0 W) ...)` occurrences are real program semantics and must
    be preserved.  The dump printer emits (possibly nested) let-bindings
    around the wrapper; every let level is kept so the result stays
    self-contained."""
    if (isinstance(node, list) and len(node) == 3 and node[0] == '='
            and is_zero_bv(node[1])):
        return node[2]
    if (isinstance(node, list) and len(node) >= 3 and node[0] == 'let'):
        inner = strip_outer_zero_eq(node[2])
        return ['let', node[1], inner]
    return node


def unwrap_lets(node):
    while (isinstance(node, list) and len(node) >= 3 and node[0] == 'let'):
        node = node[2]
    return node


def expr_to_str(node):
    """Render an S-expression iteratively.

    CPython 3.12 enforces a *C* recursion limit that `sys.setrecursionlimit`
    does not raise, and a generator expression per level (the obvious
    `' '.join(expr_to_str(x) for x in node)`) trips it on KLEE's deeply nested
    memory-model dumps well before the Python limit.  An explicit stack keeps
    this O(1) in C-stack depth.
    """
    out = []
    stack = [node]
    while stack:
        item = stack.pop()
        if item is None:
            out.append(')')
        elif isinstance(item, list):
            out.append('(')
            stack.append(None)
            for k in range(len(item) - 1, -1, -1):
                stack.append(item[k])
                if k:
                    stack.append(' ')
        else:
            out.append(str(item))
    return ''.join(out)


def _read_text(path):
    """Read a dump, transparently gunzipping `.smt2.gz`.

    Dumps are compressed after every run: 4.4 GB of SMT became 325 MB, and the
    tools have to keep reading them."""
    p = str(path)
    if p.endswith('.gz'):
        with gzip.open(p, 'rt', errors='replace') as f:
            return f.read()
    return Path(p).read_text(errors='replace')


def _parse_forms(path):
    text = _read_text(path)
    tokens = sexp_tokens(text)
    forms = []
    i = 0
    while i < len(tokens):
        if tokens[i] == '(':
            node, i = parse_sexp(tokens, i)
            forms.append(node)
        else:
            i += 1
    decls = [l for l in text.splitlines()
             if l.strip().startswith('(declare-fun')]
    return forms, decls


class TruncatedDump(Exception):
    """A dump file that carries no assert because the hook refused to write it.

    The deq dump hook caps a single expression (2 MiB by default) and leaves a
    `; deq: dump is N bytes, over the ... cap; not written` comment instead of
    a multi-hundred-megabyte file.  Treat that as "this path carries no
    evidence", not as a parser crash.
    """


def _dump_file(p):
    """Return `p`, or `p.gz` when only the compressed dump exists."""
    if p.is_file():
        return p
    gz = p.with_suffix(p.suffix + '.gz')
    if gz.is_file():
        return gz
    return p


def parse_dump(path):
    """Return (declarations, width, value-expr, extra-asserts).

    The value assert is the LAST assert of the dump; any earlier asserts
    (constant-array initializers) are constraints and are returned as
    extra-asserts strings."""
    forms, decls = _parse_forms(path)
    asserts = [expr_to_str(find_assert_expr(root)) for root in forms
               if find_assert_expr(root) is not None]
    text = _read_text(path)
    if not asserts:
        first = text.lstrip()
        if first.startswith(';'):
            raise TruncatedDump(path)
        raise ValueError(f'{path}: no assert found')
    # A declared array that is read but never defined is an arbitrary array to
    # the solver: the dump does not determine the value, so it is not evidence.
    for m in re.finditer(r'\(declare-fun\s+([^\s()]+)\s+\(\)\s+\(Array', text):
        name = m.group(1)
        if name.startswith('stdin'):
            continue
        if f'(select {name} ' in text and f'(= {name} ' not in text:
            raise UnpinnedDump(f'{path}: unpinned constant array {name}')
    value_assert = asserts[-1]
    extras = asserts[:-1]
    assert_node = None
    for root in forms:
        a = find_assert_expr(root)
        if a is not None:
            assert_node = a
    expr = strip_outer_zero_eq(assert_node)
    # The width comes from the OUTER wrapper, not from any inner
    # `(_ bv0 W)` constants that may appear inside let-bindings.
    width = 64
    node = unwrap_lets(assert_node)
    if (isinstance(node, list) and len(node) == 3 and node[0] == '='
            and is_zero_bv(node[1])):
        width = int(node[1][2]) if len(node[1]) == 3 else width
    return decls, width, expr_to_str(expr), extras


def parse_pc(path):
    """Return (declarations, path-condition expression) from a pc dump.

    All asserts in the file are part of the path condition."""
    forms, decls = _parse_forms(path)
    asserts = [expr_to_str(find_assert_expr(root)) for root in forms
               if find_assert_expr(root) is not None]
    if not asserts:
        return (decls, None)
    if len(asserts) == 1:
        return (decls, asserts[0])
    return (decls, '(and ' + ' '.join(asserts) + ')')


def widen_to(expr, width, target):
    """Zero-extend a value expression to `target` bits.

    KLEE's SMT printer simplifies `(= (_ bv0 64) (zext X))` into
    `(= (_ bv0 32) X)` (equivalent, since zext is injective and the compared
    value is zero), so a dumped 64-bit value whose upper bits are known zero
    can come back as a 32-bit expression while the other side still prints the
    full 64-bit one.  Both harnesses cast the same 4-byte field to u64 /
    uint64_t, so comparing on a common width by zero-extending the narrower
    side recovers exactly the intended comparison.
    """
    if width == target:
        return expr
    return f'((_ zero_extend {target - width}) {expr})'


#: Array names that model a *shared* function and must NOT be renamed per side.
#: The keccak uninterpreted function (`Kuf:keccak:<width>:<mask>`) is one
#: deterministic function of its key: both engines call the same hash on the
#: same bytes, so the two dumps have to read the same array.  Prefixing it per
#: side would let each side choose a different value for the same key and make
#: the equivalence vacuous (UNSAT for the wrong reason).  Constants are the
#: opposite case -- two sides' identically named constant arrays must stay
#: independent -- which is why everything else is renamed.
SHARED_ARRAY_PREFIXES = ('Kuf:',)


def _bare_symbol(name):
    """The symbol text of an SMT-LIB quoted symbol (`|a:b|` -> `a:b`)."""
    if len(name) > 1 and name.startswith('|') and name.endswith('|'):
        return name[1:-1]
    return name


def make_renamer(names, prefix):
    """Rename every declared array (except shared 'stdin*' inputs and shared
    function arrays) with a per-side prefix so the two sides' identically-named
    constant arrays stay independent.

    Handles quoted symbols: KLEE writes a name that is not a legal SMT-LIB
    simple symbol as `|...|` (the keccak UF has colons), and a prefix has to go
    *inside* the bars, not before them.
    """
    keep = set()
    for name in names:
        if _bare_symbol(name).startswith(('stdin',) + SHARED_ARRAY_PREFIXES):
            continue
        keep.add(name)
    names = sorted(keep, key=len, reverse=True)
    if not names:
        return lambda t: t
    # `\b` cannot delimit a quoted symbol: `|` is not a word character, so a
    # boundary before it needs a word character on the left, which the "(" of
    # `(select |...|` does not provide.  Explicit non-identifier lookarounds
    # match both plain and quoted names.
    pat = re.compile(r'(?<![A-Za-z0-9_])(' +
                     '|'.join(re.escape(n) for n in names) +
                     r')(?![A-Za-z0-9_])')

    def sub(m):
        name = m.group(1)
        return '|' + prefix + name[1:-1] + '|' if name.startswith('|') else \
               prefix + name

    return lambda t: pat.sub(sub, t)


def make_byte_input_normalizer(array_names, domain_width=32):
    """Rewrite `(select ARRAY (_ bvK W))` into the byte variable `ARRAYK`.

    KLEE models a symbolic input as an array (`stdin`, and now also `txvalue`
    for the transaction value), while SymCC (via deq's SMT2 hook) models it as
    the bytes `stdin0..stdinN`. Normalizing both sides to the same byte
    variables lets the dumps of the two engines be compared.  Each array keeps
    its own prefix, so the byte variables of two arrays never collide.
    """
    if isinstance(array_names, str):
        array_names = [array_names]

    def one(name):
        sel = re.compile(
            r'\(select\s+' + re.escape(name) + r'\s+\(_\s*bv(\d+)\s+' +
            str(domain_width) + r'\)\s*\)')
        return lambda t: sel.sub(lambda m: f'{name}{m.group(1)}', t)

    subs = [one(n) for n in array_names]

    def normalise(t):
        for f in subs:
            t = f(t)
        return t

    return normalise


def drop_array_decl(decls, array_name):
    """Drop the declaration of ARRAY (or of every ARRAY in a list)."""
    names = [array_name] if isinstance(array_name, str) else list(array_name)
    pats = [re.compile(r'\(declare-fun\s+' + re.escape(n) + r'\s') for n in names]
    kept = [d for d in decls if not any(p.match(d) for p in pats)]
    if len(kept) == len(decls):
        return decls
    return kept


def add_byte_decls(decls, text):
    """Add (declare-fun stdinK () (_ BitVec 8)) for every stdinK in text."""
    have = set()
    for d in decls:
        m = re.match(r'\(declare-fun\s+((?:stdin|txvalue)\d+)\s', d)
        if m:
            have.add(m.group(1))
    out = list(decls)
    for name in sorted(set(re.findall(r'\b((?:stdin|txvalue)\d+)\b', text)) - have,
                       key=lambda n: (n.rstrip('0123456789'), int(re.search(r'(\d+)$', n).group(1)))):
        out.append(f'(declare-fun {name} () (_ BitVec 8))')
    return out


def declared_names(decls):
    names = set()
    for d in decls:
        m = re.match(r'\(declare-fun\s+(\S+)', d)
        if m:
            names.add(m.group(1))
    return names


def path_ids(d, tag):
    ids = []
    for p in sorted(list(Path(d).glob(f'{tag}.*.smt2')) +
                    list(Path(d).glob(f'{tag}.*.smt2.gz'))):
        stem = p.name[:-len('.gz')] if p.name.endswith('.gz') else p.name
        stem = stem[:-len('.smt2')]  # e.g. "out_hex.3" or "out_hex.3.pc""
        if stem.endswith('.pc'):
            continue
        ids.append(int(stem.split('.')[-1]))
    return sorted(ids)


def run_z3_batch(header, queries, z3, timeout, chunk=500, solver='z3'):
    """Answer many independent queries with few Z3 processes.

    `run_z3` starts a process per query, which is fine for a handful of paths and
    hopeless for a scenario whose two sides explore 256 paths each: 65536 Z3
    spawns take half an hour, almost all of it process startup.  Each chunk here
    is one process fed a sequence of

        (push 1) ... (assert ...) (check-sat) (pop 1)

    blocks, so the declarations are parsed once and the per-query time limit is
    Z3's own `:timeout`.  Returns one answer per query, in order.

    A chunk whose process dies (or exceeds a generous wall-clock bound) is
    reported as `timeout` for all of its queries: that fails the comparison
    exactly as an individual timeout would, rather than quietly dropping pairs.
    """
    if solver == 'both':
        # Same query text for both, so a disagreement is a solver bug rather
        # than an encoding difference.
        a = run_z3_batch(header, queries, 'z3', timeout, chunk, solver='z3')
        b = run_z3_batch(header, queries, 'cvc5', timeout, chunk, solver='cvc5')
        out = []
        for x, y in zip(a, b):
            if x == y:
                out.append(x)
            elif 'sat' in (x, y) and 'unsat' in (x, y):
                out.append('solver_conflict')
            elif x == 'sat' or y == 'sat':
                out.append('sat')
            elif x == 'unsat' or y == 'unsat':
                out.append('unsat')
            elif 'z3_error' in (x, y):
                out.append('z3_error')
            else:
                out.append('timeout')
        return out
    answers = []
    import os as _os
    _dbg = _os.environ.get("DEQ_CMP_DEBUG")
    for start in range(0, len(queries), chunk):
        part = queries[start:start + chunk]
        # The declarations go in *once* per process: repeating them per query
        # makes Z3 reject the second one as a redeclaration.
        script = ('(set-logic QF_AUFBV)\n'
                  + (f'(set-option :timeout {int(timeout * 1000)})\n'
                     if solver == 'z3' else
                     f'(set-option :tlimit-per {int(timeout * 1000)})\n')
                  + header
                  + ''.join(part))
        # Z3 reads a script from stdin with -in; cvc5 reads stdin when it is
        # given no file, and needs --incremental for the push/pop batches.
        # A cvc5 run that hits the per-query limit answers `unknown`.
        cmd = [z3, '-in'] if solver == 'z3' else [z3, '--incremental', '--lang', 'smt2']
        try:
            r = subprocess.run(cmd, input=script, capture_output=True,
                               text=True, timeout=timeout * len(part) + 120)
        except subprocess.TimeoutExpired:
            answers.extend(['timeout'] * len(part))
            continue
        out = r.stdout + r.stderr
        if '(error' in out or 'error:' in out:
            answers.extend(['z3_error'] * len(part))
            continue
        lines = [l.strip() for l in out.splitlines() if l.strip() in ('sat', 'unsat', 'unknown')]
        if len(lines) != len(part):
            # Never guess an alignment: an unparsable batch is a failure of the
            # comparison, not a proof.
            answers.extend(['z3_error'] * len(part))
            continue
        answers.extend('timeout' if l == 'unknown' else l for l in lines)
    if _dbg and any(a not in ("sat", "unsat", "timeout") for a in answers):
        print("DEBUG: non-verdict answers:", [a for a in answers if a not in ("sat","unsat","timeout")], file=sys.stderr)
        if "last_stderr" in dir():
            print("DEBUG: z3 stderr tail:", last_stderr[-1500:], file=sys.stderr)
    return answers


def run_z3(query, z3, timeout):
    with tempfile.NamedTemporaryFile('w', suffix='.smt2', delete=False) as f:
        f.write(query)
        qpath = f.name
    try:
        r = subprocess.run([z3, f'-T:{timeout}', qpath],
                           capture_output=True, text=True,
                           timeout=timeout + 30)
    except subprocess.TimeoutExpired:
        return 'timeout'
    finally:
        Path(qpath).unlink(missing_ok=True)
    out = (r.stdout + r.stderr).strip()
    # A malformed query (e.g. a reference to an undeclared array) makes Z3 print
    # (error ...) and then still answer for whatever part it did parse, which
    # would let a broken comparison masquerade as a proof.  Any Z3 error is
    # therefore a failure of the comparison, not an answer.
    if '(error' in out or 'error:' in out:
        return 'z3_error'
    if 'unsat' in out:
        return 'unsat'
    if 'sat' in out:
        return 'sat'
    return 'z3_error'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('a_dir')
    ap.add_argument('b_dir')
    ap.add_argument('--tag', required=True,
                    help='dump tag of side A (and B unless --tag-b)')
    ap.add_argument('--tag-b', default=None,
                    help='dump tag of side B')
    ap.add_argument('--mode', choices=['by-id', 'cross'], default='by-id',
                    help='by-id: pair paths with equal state ids (same '
                         'KLEE run / identical partitioning); '
                         'cross: full cross-product with the path-'
                         'compatibility gate (differently partitioned '
                         'path sets)')
    ap.add_argument('--byte-inputs', default=None, metavar='ARRAY',
                    help='normalize (select ARRAY (_ bvK 32)) reads into the '
                         'byte variables stdinK on both sides, so KLEE array '
                         'inputs can be compared with SymCC byte inputs')
    ap.add_argument('--z3', default=None,
                    help='solver binary; defaults to the --solver name')
    ap.add_argument('--solver', choices=['z3', 'cvc5', 'both'], default='z3',
                    help='solver dialect: z3 (default) or cvc5.  cvc5 needs '
                         '--incremental for the push/pop batches and takes its '
                         'per-query limit as :tlimit-per; both solvers read the '
                         'batch from stdin.')
    ap.add_argument('--timeout', type=int, default=120)
    ap.add_argument('--no-gate', action='store_true',
                    help='DIAGNOSTIC ONLY: skip the path-compatibility gate and '
                         'compare every pair as if the two path conditions were '
                         'compatible.  The verdict is then not a proof; the run '
                         'is reported as truncated so it cannot be read as one.  '
                         'It exists to extract the value query of a pair whose '
                         'gate query a non-Z3 solver has already answered.')
    ap.add_argument('--pin-input', default=None, metavar='HEXFILE',
                    help='Assert the input bytes from this hex file (the '
                         'calldata the run was seeded with) on stdin0..N.  '
                         'The value query then asks whether the two sides '
                         'differ AT THAT CONCRETE INPUT, which is decidable '
                         'even when the dumps carry a keccak: a divergence '
                         'behind a hash-keyed lookup is only reachable at '
                         'that input, and a solver cannot invert the hash to '
                         'find it.  The symbolic (unpinned) query stays the '
                         'default; this is the per-seed oracle.')
    ap.add_argument('--max-pairs', type=int, default=0)
    ap.add_argument('--max-side-paths', type=int, default=0)
    args = ap.parse_args()
    if args.z3 is None:
        args.z3 = 'cvc5' if args.solver == 'cvc5' else 'z3'
    if args.solver is None:
        args.solver = 'cvc5' if args.z3 == 'cvc5' else 'z3'

    tag_a = args.tag
    tag_b = args.tag_b or args.tag
    ids_a = path_ids(args.a_dir, tag_a)
    ids_b = path_ids(args.b_dir, tag_b)
    if args.max_side_paths:
        ids_a = ids_a[:args.max_side_paths]
        ids_b = ids_b[:args.max_side_paths]

    sides = []
    n_dump_truncated = 0
    n_unpinned = 0
    for ids, d, tag in ((ids_a, args.a_dir, tag_a),
                         (ids_b, args.b_dir, tag_b)):
        entries = []
        for pid in ids:
            # The persisted dump is `<tag>.<id>.smt2.gz` (HARD STOP 12 point 4);
            # fall back to the plain form for pre-compression trees.
            va = _dump_file(Path(d) / f'{tag}.{pid}.smt2')
            pca = _dump_file(Path(d) / f'{tag}.{pid}.pc.smt2')
            try:
                decls, width, expr, extras = parse_dump(va)
            except UnpinnedDump as e:
                print(f'INVALID_DUMP: {e}', file=sys.stderr)
                n_unpinned += 1
                continue
            except TruncatedDump:
                # The dump hook refuses to write expressions over its size cap
                # and leaves a comment instead.  Dropping the path (instead of
                # crashing the whole tag comparison) keeps the other paths
                # comparable, and the path is reported as uncovered because it
                # carries no evidence.
                print(f'DUMP_TRUNCATED: {va}', file=sys.stderr)
                n_dump_truncated += 1
                continue
            if pca.exists():
                pc_decls, pc = parse_pc(pca)
                # The pc dump declares the input arrays itself; merge its
                # declarations.
                decls = decls + [dd for dd in pc_decls if dd not in decls]
            else:
                pc = 'true'
            if args.byte_inputs:
                norm = make_byte_input_normalizer(args.byte_inputs)
                expr, pc = norm(expr), norm(pc)
                extras = [norm(x) for x in extras]
                decls = add_byte_decls(drop_array_decl(decls, args.byte_inputs),
                                       expr + pc + ' '.join(extras))
            entries.append((pid, decls, width, expr, pc, extras))
        sides.append(entries)

    entries_a, entries_b = sides
    if not entries_a or not entries_b:
        # Nothing to compare is not a proof, and the exit status has to say so:
        # reporting all_ok=false with status 0 would let a caller that only
        # checks the status treat an empty dump set as a success.
        print('DUMPSET_OK pairs=0 unsat=0 sat=0 timeout=0 incompatible=0 '
              'truncated=true all_ok=false')
        print('PARTIAL: one side produced no dumps, so nothing was compared',
              file=sys.stderr)
        return 1

    # Rename each side's constant arrays independently; shared 'stdin*'
    # inputs keep their names so the two sides are compared on the same
    # input variables.
    rename_a = make_renamer(declared_names(
        [d for _, decls, *_ in entries_a for d in decls]), 'a_')
    rename_b = make_renamer(declared_names(
        [d for _, decls, *_ in entries_b for d in decls]), 'b_')

    decl_block_parts = []
    seen = set()
    for decls, rn in (([d for _, ds, *_ in entries_a for d in ds], rename_a),
                       ([d for _, ds, *_ in entries_b for d in ds], rename_b)):
        for d in decls:
            rd = rn(d)
            if rd not in seen:
                seen.add(rd)
                decl_block_parts.append(rd)
    decl_block = '\n'.join(decl_block_parts)

    pin_block = ''
    if args.pin_input:
        raw = Path(args.pin_input).read_text().strip()
        if raw.startswith('0x'):
            raw = raw[2:]
        data = bytes.fromhex(raw)
        pin_block = ''.join(f'(assert (= stdin{i} #x{b:02x}))\n'
                            for i, b in enumerate(data))
        have = set(re.findall(r'\(declare-fun\s+stdin\d+\s', decl_block))
        decl_block += ''.join(
            f'\n(declare-fun stdin{i} () (_ BitVec 8))'
            for i in range(len(data)) if f'stdin{i} ' not in decl_block
            and f'stdin{i})' not in decl_block)

    if args.mode == 'by-id':
        pairs = []
        for a in entries_a:
            for b in entries_b:
                if a[0] == b[0]:
                    pairs.append((a, b))
                    break
    else:
        pairs = [(a, b) for a in entries_a for b in entries_b]
    if args.max_pairs:
        pairs = pairs[:args.max_pairs]

    n_unsat = n_sat = n_timeout = n_incompatible = n_other = 0
    n_conflict = 0
    n_widened = 0
    n_const_side = 0

    # Build every pair's queries first, then answer them in batches: the
    # queries are independent, and one Z3 process per pair is the difference
    # between minutes and hours on a scenario with hundreds of paths per side.
    pieces = []
    for a, b in pairs:
        ida, decls_a, wa, ea, pca, extras_a = a
        idb, decls_b, wb, eb, pcb, extras_b = b
        width = max(wa, wb)
        if wa != wb:
            n_widened += 1
        ea2, pca2 = rename_a(ea), rename_a(pca)
        eb2, pcb2 = rename_b(eb), rename_b(pcb)
        ea2, eb2 = widen_to(ea2, wa, width), widen_to(eb2, wb, width)
        extra_block = ''.join(f'(assert {rename_a(x)})\n'
                              for x in extras_a) \
            + ''.join(f'(assert {rename_b(x)})\n' for x in extras_b)
        # A dump with no reference to the symbolic input is a *constant*: it
        # claims the value on that path does not depend on any input byte.
        # Such a dump is only meaningful as evidence when the other side makes
        # the same claim (two equal constants) or when the constants it holds
        # are provably the whole story; comparing it against a symbolic
        # expression can always be made SAT by choosing an input the constant
        # side never covered, which is a dump-site defect, not a divergence.
        const_a = 'stdin' not in ea2
        const_b = 'stdin' not in eb2
        pieces.append((ida, idb, pca2, pcb2, extra_block, const_a, const_b,
                       # INCOMPATIBLE_PATHS gate is answered for EVERY pair:
                       # two paths may only be compared when their path
                       # conditions can hold at the same time.  Checking it
                       # only after a SAT answer let an UNSAT verdict come from
                       # contradictory path conditions (i.e. from an
                       # incomparable pair) and made it impossible to report
                       # which paths were never paired.
                       '(push 1)\n' + pin_block + extra_block
                       + f'(assert {pca2})\n(assert {pcb2})\n'
                       + '(check-sat)\n(pop 1)\n',
                       '(push 1)\n' + pin_block + extra_block
                       + f'(assert {pca2})\n(assert {pcb2})\n'
                       + f'(assert (not (= {ea2} {eb2})))\n'
                       + '(check-sat)\n(pop 1)\n'))

    header = decl_block + '\n'
    if args.no_gate:
        compat_answers = ['sat'] * len(pieces)
        print('NO-GATE: compatibility gate skipped (diagnostic run, not a proof)',
              file=sys.stderr)
    else:
        compat_answers = run_z3_batch(header, [p[7] for p in pieces],
                                      args.z3, args.timeout, solver=args.solver)

    # Coverage: a path of one side that shares no input with *any* path of the
    # other side is unverified, not proved.  Report those counts so a partial
    # comparison can never be read as a proof.
    compatible_pairs = []
    paired_a, paired_b = set(), set()
    for piece, cv in zip(pieces, compat_answers):
        ida, idb = piece[0], piece[1]
        if cv == 'sat':
            compatible_pairs.append(piece)
            paired_a.add(ida)
            paired_b.add(idb)
        elif cv == 'unsat':
            n_incompatible += 1
        elif cv == 'timeout':
            n_timeout += 1
        else:
            n_other += 1
    uncovered_a = len({e[0] for e in entries_a} - paired_a)
    uncovered_b = len({e[0] for e in entries_b} - paired_b)

    value_answers = run_z3_batch(header, [p[8] for p in compatible_pairs],
                                 args.z3, args.timeout, solver=args.solver)
    for piece, v in zip(compatible_pairs, value_answers):
        ida, idb, pca2, pcb2, extra_block, const_a, const_b = piece[:7]
        if v == 'unsat':
            n_unsat += 1
        elif v == 'timeout':
            n_timeout += 1
        elif v == 'solver_conflict':
            n_conflict += 1
            print(f'SOLVER_CONFLICT: path {ida} vs {idb}', file=sys.stderr)
        elif v == 'sat':
            if const_a != const_b:
                # One side dumps a constant while its path condition claims a
                # whole input class: the SAT model is an input the constant
                # side never covered, so this pair says nothing about
                # equivalence.  It is a dump-site defect to investigate.
                n_const_side += 1
                print(f'CONST_SIDE: path {ida} vs {idb}', file=sys.stderr)
            else:
                n_sat += 1
                print(f'DISEQUIVALENCE: path {ida} vs {idb}', file=sys.stderr)
        else:
            n_other += 1

    # A comparison that did not look at every pair is not a proof.  This was a
    # real hole: --max-pairs / --max-side-paths truncated the cross product and
    # the verdict still said all_ok=true, which is the one direction that must
    # never be wrong - a hidden divergence would ship as an equivalence proof.
    # by-id mode is a restricted comparison by construction, so it is partial
    # too.
    truncated = (bool(args.max_pairs) or bool(args.max_side_paths)
                 or args.mode != 'cross' or args.no_gate)
    ok = (n_sat == 0 and n_timeout == 0 and n_other == 0 and n_const_side == 0
          and n_conflict == 0
          and uncovered_a == 0 and uncovered_b == 0 and not truncated
          and n_dump_truncated == 0)
    print(f'DUMPSET_OK pairs={len(pairs)} '
          f'unsat={n_unsat} sat={n_sat} timeout={n_timeout} '
          f'incompatible={n_incompatible} other={n_other} '
          f'conflict={n_conflict} '
          f'const_side={n_const_side} '
          f'uncovered_a={uncovered_a} uncovered_b={uncovered_b} '
          f'dump_truncated={n_dump_truncated} invalid_dump={n_unpinned} '
          f'widened={n_widened} '
          f'truncated={str(truncated).lower()} '
          f'all_ok={str(ok).lower()}')
    if truncated:
        print('PARTIAL: this comparison covered only part of the pair space '
              '(--max-pairs/--max-side-paths/--mode by-id), so it is not a proof',
              file=sys.stderr)
    return 0 if ok else 1


def _run_with_big_stack():
    """Run main() on a thread with a large stack and a raised recursion limit.

    KLEE dumps of memory-heavy paths nest tens of thousands of `store` /
    `concat` nodes, and every stage of this script (parsing, printing, the
    renamer walk) is a recursive descent over them.
    """
    import threading
    box = {}

    def work():
        sys.setrecursionlimit(400000)
        try:
            box['rc'] = main()
        except BaseException as exc:
            box['exc'] = exc

    threading.stack_size(1024 * 1024 * 1024)
    t = threading.Thread(target=work)
    t.start()
    t.join()
    if 'exc' in box:
        raise box['exc']
    return box.get('rc', 1)


if __name__ == '__main__':
    sys.exit(_run_with_big_stack())
