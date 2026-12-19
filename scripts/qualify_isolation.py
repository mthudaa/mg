#!/usr/bin/env python3
"""Sequential GF180 isolation and BJT qualification using the checked pipeline.

New evidence goes under MG_OUT or ~/mg. Never overwrites an existing run.
Example: .venv/bin/python scripts/qualify_isolation.py --suite all
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import subprocess

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def _available_memory():
    return next(
        int(line_text.split()[1]) * 1024
        for line_text in Path('/proc/meminfo').read_text().splitlines()
        if line_text.startswith('MemAvailable:')
    )


def bjt_source(model):
    cell = 'qual_' + model
    ports = 'vdd vss base emitter' if model.startswith('pnp') else 'vdd vss collector base emitter'
    nodes = 'vss base emitter' if model.startswith('pnp') else 'collector base emitter vss'
    return f'.subckt {cell} {ports}\nXQ1 {nodes} {model} par=1\n.ends {cell}\n'


def run_case(name, source, mode, directory, stimulus):
    from mg.pipeline import spice_to_gds_with_checks
    from mg.analysis import Testbench
    from mg import pdk_profile

    started = time.monotonic()
    directory.mkdir(parents=True, exist_ok=False)
    (directory / 'source.spice').write_text(source)
    row = {
        'design': name,
        'isolation': mode,
        'status': 'FAIL',
        'post_op': 'NOT RUN',
        'pre_op': 'NOT RUN',
        'corners': ['typical'],
        'temperature_c': 27,
        'monte_carlo_runs': 0,
        'llm_calls': 0,
        'llm_tokens': 0,
    }
    with (
        (directory / 'log.txt').open('w') as log,
        contextlib.redirect_stdout(log),
        contextlib.redirect_stderr(log),
    ):
        try:
            result = spice_to_gds_with_checks(source, outdir=str(directory), isolation=mode, verbosity=0)
            pex = result.get('pex') or {}
            row.update(
                all_pass=bool(result['all_pass']),
                magic=bool(result['drc']['clean']),
                klayout=result['drc_signoff']['verdict'],
                lvs=bool(result['lvs']['match']),
                internal=bool(result['verification']['clean']),
                macro=(result.get('macro') or {}).get('status'),
                measured_isolation=result['isolation'],
                bjt_normalization=(result.get('lvs') or {}).get('bjt_normalization'),
                bjt_lvs_defaults=(result.get('lvs') or {}).get('bjt_lvs_defaults'),
                gds=result['gds_path'],
                pex=pex.get('pex_path'),
            )
            row['gds_sha256'] = hashlib.sha256(Path(row['gds']).read_bytes()).hexdigest()
            bounds = result['macro_interface']['bounds']
            row['area_um2'] = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
            row['physical_tools'] = [
                {k: engine.get(k) for k in ('engine', 'tool_version', 'deck')}
                for engine in result['drc_signoff']['results']
            ]
            if row['pex']:
                text = Path(row['pex']).read_text()
                supplies = result['macro_config']['supplies']
                tb = Testbench(
                    text,
                    result['cell_name'],
                    pdk='gf180mcuD',
                    supplies={supplies['power']: 3.3, supplies['ground']: 0.0},
                    sources=stimulus.get('sources', {}),
                    isources=stimulus.get('isources', {}),
                    workdir=str(directory / 'post_op'),
                )
                with pdk_profile.resolve('gf180mcuD').env():
                    op = tb.op()
                row['post_op'] = 'PASS' if op.ok else 'FAIL'
            # External checkers alone do not prove that an isolation request
            # was obeyed: compare the generated geometry with its policy.
            ordinary = all((not d['isolated']) for d in row['measured_isolation']['devices'])
            row['policy_check'] = not (
                mode == 'auto' and ordinary and row['measured_isolation']['contains_dnwell']
            )
            row['status'] = (
                'PASS'
                if (
                    row['all_pass']
                    and row['macro'] == 'PASS'
                    and row['post_op'] == 'PASS'
                    and row['policy_check']
                )
                else 'FAIL'
            )
        except Exception as exc:
            import traceback

            traceback.print_exc()
            row['error'] = f'{type(exc).__name__}: {exc}'
    row['wall_s'] = round(time.monotonic() - started, 2)
    (directory / 'qualification.json').write_text(json.dumps(row, indent=2) + '\n')
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', choices=['reference', 'bjt', 'all'], default='all')
    parser.add_argument('--design', help='One reference name or BJT model')
    parser.add_argument('--isolation', choices=['both', 'dnwell', 'auto'], default='both')
    parser.add_argument('--out', help='New output directory; defaults to ~/mg/qualification/<unique>')
    parser.add_argument('--worker', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        request = json.loads(Path(args.worker).read_text())
        if _available_memory() < 2 * 1024**3:
            raise RuntimeError('Qualification stopped: less than 2 GiB available memory')
        row = run_case(
            request['name'],
            request['source'],
            request['mode'],
            Path(request['directory']),
            request['stimulus'],
        )
        return int(row['status'] != 'PASS')
    from mg.output_paths import new_run_directory
    from mg import pdk_profile
    from mg.drc import KLayoutDRC

    if _available_memory() < 2 * 1024**3:
        parser.error('Qualification stopped: less than 2 GiB available memory')
    os.environ['MG_KLAYOUT_THREADS'] = '1'
    available, reason = KLayoutDRC().available()
    if not available:
        parser.error(f'KLayout qualification is unavailable: {reason}')
    out = (
        Path(args.out).expanduser().resolve() if args.out else new_run_directory('qualification', 'isolation')
    )
    if args.out:
        out.mkdir(parents=True, exist_ok=False)
    profile = pdk_profile.resolve('gf180mcuD')
    models = profile.path() / profile.model_file_rel
    (out / 'environment.json').write_text(
        json.dumps(
            {
                'pdk': profile.name,
                'pdk_resolved_path': str(profile.path().resolve()),
                'model_sha256': hashlib.sha256(models.read_bytes()).hexdigest(),
                'python': sys.version,
                'klayout_threads': 1,
                'source_sha256': {
                    str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in [
                        ROOT / 'scripts/qualify_isolation.py',
                        *(
                            ROOT / 'src/mg' / f
                            for f in (
                                'pipeline.py',
                                'placement_engine.py',
                                'isolation_policy.py',
                                'macro_guardring.py',
                                'macro.py',
                                'magic_compat.py',
                                'router.py',
                                'spice_parser.py',
                                'checks.py',
                                'pdk_profile.py',
                                'pdks/gf180mcuD.json',
                            )
                        ),
                    ]
                },
            },
            indent=2,
        )
        + '\n'
    )
    spec = importlib.util.spec_from_file_location('qualification_fixtures', ROOT / 'tests/fixtures.py')
    fixtures = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixtures)
    cases = []
    if args.suite in ('reference', 'all'):
        cases += [(n, fixtures.load(n), fixtures.nominal_stimulus(n)) for n in fixtures.names()]
    if args.suite in ('bjt', 'all'):
        profile = pdk_profile.resolve('gf180mcuD')
        cases += [
            (
                d.model,
                bjt_source(d.model),
                {
                    'sources': (
                        {'base': 2.6, 'emitter': 3.3}
                        if d.model.startswith('pnp')
                        else {'collector': 2.0, 'base': 0.7, 'emitter': 0.0}
                    )
                },
            )
            for d in profile.devices.values()
            if d.kind == 'bjt' and d.layout
        ]
    if args.design:
        cases = [c for c in cases if c[0] == args.design]
        if not cases:
            parser.error(f'design {args.design!r} is not in the selected suite')
    modes = ['dnwell', 'auto'] if args.isolation == 'both' else [args.isolation]
    rows = []
    for name, source, stimulus in cases:
        for mode in modes:
            if _available_memory() < 2 * 1024**3:
                raise RuntimeError('Qualification stopped: less than 2 GiB available memory')
            # A fresh process releases gLayout's cell caches after each case.
            # A long in-process matrix otherwise retains every layout in RAM.
            request_path = out / f'{name}-{mode}.request.json'
            request_path.write_text(
                json.dumps(
                    dict(
                        name=name,
                        source=source,
                        mode=mode,
                        directory=str(out / name / mode),
                        stimulus=stimulus,
                    )
                )
            )
            completed = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), '--worker', str(request_path)], check=False
            )
            result_path = out / name / mode / 'qualification.json'
            if not result_path.is_file():
                raise RuntimeError(
                    f'Qualification worker failed before producing evidence: {name}/{mode}, exit {completed.returncode}'
                )
            row = json.loads(result_path.read_text())
            rows.append(row)
            (out / 'summary.json').write_text(json.dumps(rows, indent=2) + '\n')
            print(f'{name} {mode}: {row["status"]} ({row["wall_s"]} s)', flush=True)
    print(f'Report: {out / "summary.json"}', flush=True)
    return int(any(r['status'] != 'PASS' for r in rows))


if __name__ == '__main__':
    raise SystemExit(main())
