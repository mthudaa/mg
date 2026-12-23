"""parallel_tests.py <root> <logdir> [-j N] [files...]. Split long files using previous timings."""

import json, os, re, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

a = sys.argv[1:]
j = 12
if '-j' in a:
    i = a.index('-j')
    j = int(a[i + 1])
    del a[i : i + 2]
root, log = Path(a[0]).resolve(), Path(a[1]).resolve()
log.mkdir(parents=True, exist_ok=True)
hist = (
    json.loads((log.parent / 'durations.json').read_text())
    if (log.parent / 'durations.json').exists()
    else {}
)
files = a[2:] or sorted(str(p.relative_to(root)) for p in (root / 'tests').rglob('test_*.py'))
env = dict(os.environ, PYTHONPATH='src', OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1', MKL_NUM_THREADS='1')
interpreter = root / '.venv/bin/python'
base = [str(interpreter) if interpreter.is_file() else sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider']
if not files:
    sys.exit("No tests selected")


def cost(f):
    return hist.get(f, {}).get('total', 5)


def collect(f):
    r = subprocess.run(base + ['--collect-only', f], cwd=root, env=env, capture_output=True, text=True)
    if r.returncode:
        # Never run a partial node list. Let pytest report the error for the entire file.
        return []
    return [l for l in r.stdout.splitlines() if l.startswith(f + '::')]


jobs = []
long = [f for f in files if cost(f) > 45]
with ThreadPoolExecutor(j) as ex:
    nodes = dict(zip(long, ex.map(collect, long)))
for f in files:
    if not nodes.get(f):
        jobs.append((cost(f), f, [f]))
        continue
    t = hist[f]['tests']
    bins = [[0, []] for _ in range(max(2, int(cost(f) // 30) + 1))]
    for n in sorted(nodes[f], key=lambda n: -t.get(n, 0.1)):
        b = min(bins, key=lambda b: b[0])
        b[0] += t.get(n, 0.1)
        b[1].append(n)
    order = {n: i for i, n in enumerate(nodes[f])}
    jobs += [(b[0], f, sorted(b[1], key=order.get)) for b in bins if b[1]]
jobs.sort(key=lambda x: -x[0])
new = {}


def run(k):
    c, f, sel = jobs[k]
    n = f"{Path(f).stem}-{k}"
    t = time.time()
    r = subprocess.run(
        base + ['--durations=0', '--durations-min=0.5', *sel],
        cwd=root,
        env=dict(env, MG_OUT=str(log / 'out' / n)),
        capture_output=True,
        text=True,
    )
    (log / f'{n}.log').write_text(r.stdout + r.stderr)
    return k, r.returncode, time.time() - t, r.stdout


tot = {}
fail = []
t0 = time.time()
res = []
with ThreadPoolExecutor(j) as ex:
    for k, rc, dt, out in ex.map(run, range(len(jobs))):
        f = jobs[k][1]
        h = new.setdefault(f, dict(total=0, tests={}))
        h['total'] += dt
        res.append((dt, f, len(jobs[k][2])))
        for s, n in re.findall(r'^([\d.]+)s (?:call|setup|teardown)\s+(\S.*)$', out, re.M):
            h['tests'][n] = h['tests'].get(n, 0) + float(s)
        last = out.strip().splitlines()[-1] if out.strip() else ''
        for c, w in re.findall(r'(\d+) (passed|failed|skipped|errors?|subtests passed)', last):
            tot[w] = tot.get(w, 0) + int(c)
        if rc:
            fail.append(f'rc={rc} {f} (see {Path(f).stem}-{k}.log)')
            fail.extend(re.findall(r'^((?:FAILED|ERROR) .*)$', out, re.M))
hist.update(new)
(log.parent / 'durations.json').write_text(json.dumps(hist))
print(tot, f'{time.time() - t0:.0f} seconds', len(jobs), 'processes')
print('\n'.join(x[:240] for x in fail) or 'no failures')
print([(round(d), f[11:]) for d, f, _ in sorted(res, reverse=True)[:5]])
sys.exit(1 if fail else 0)
