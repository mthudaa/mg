#!/usr/bin/env python3
"""Reproducible GF180 reference matrix; logs/artifacts use the shared output root.

Run with the project interpreter. No installation, Git operations or source
netlist modification occurs. A failed/missing stage cannot produce PASS.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def output_path(value):
    from mg.output_paths import _output_destination

    return _output_destination(value, repository=ROOT)


def fixtures():
    spec = importlib.util.spec_from_file_location('mg_qualification_fixtures', ROOT / 'tests/fixtures.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def qualify(design, mode, directory, macro_config=None):
    directory.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    result = {
        'design': design,
        'guardring': mode,
        'status': 'FAIL',
        'post_simulation': 'NOT RUN',
        'specifications': 'NOT RUN',
        'integration': 'NOT RUN',
        'functional_regression': 'NOT RUN',
        'post_simulation_scope': 'explicitly stimulated nominal operating point only; not functional/specification qualification',
    }
    with (directory / 'log.txt').open('w') as log:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            try:
                from mg.pipeline import spice_to_gds_with_checks

                cfg = dict(macro_config or {})
                cfg.update({'enabled': False} if mode == 'compatibility' else {'guardring': mode})
                r = spice_to_gds_with_checks(
                    fixtures().load(design),
                    outdir=str(directory),
                    gds_path=str(directory / f'{design}.gds'),
                    macro_config=cfg,
                    verbosity=0,
                )
                result.update(
                    internal=r.get('verification'),
                    drc_magic=(r.get('drc') or {}).get('clean'),
                    drc_signoff=(r.get('drc_signoff') or {}).get('verdict'),
                    lvs_match=(r.get('lvs') or {}).get('match'),
                    macro=r.get('macro'),
                    gds=r.get('gds_path'),
                    pex=(r.get('pex') or {}).get('pex_path'),
                )
                passed = bool(r.get('all_pass'))
                if mode != 'compatibility':
                    passed = passed and (r.get('macro') or {}).get('status') == 'PASS'
                if result['pex']:
                    supplies = (r.get('macro_config') or {}).get(
                        'supplies', {'power': 'vdd', 'ground': 'vss'}
                    )
                    env = {supplies['power']: 3.3, supplies['ground']: 0.0}
                    stimulus = fixtures().nominal_stimulus(design)
                    op = subprocess.run(
                        [
                            str(ROOT / 'scripts/mg'),
                            'sim',
                            'run',
                            result['pex'],
                            '--analysis',
                            'op',
                            '--post-layout',
                            '--supplies',
                            json.dumps(env),
                            '--sources',
                            json.dumps(stimulus['sources']),
                            '--isources',
                            json.dumps(stimulus['isources']),
                        ],
                        capture_output=True,
                        text=True,
                    )
                    (directory / 'post_op.json').write_text(op.stdout)
                    if op.stderr:
                        (directory / 'post_op_stderr.txt').write_text(op.stderr)
                    try:
                        result['post_simulation'] = json.loads(op.stdout)['status']
                    except (ValueError, KeyError):
                        result['post_simulation'] = 'FAIL'
                    passed = passed and result['post_simulation'] == 'PASS'
                else:
                    passed = False
                result['status'] = 'PASS' if passed else 'FAIL'
            except Exception as exc:
                import traceback

                traceback.print_exc()
                result['error'] = f'{type(exc).__name__}: {exc}'
    result['elapsed_s'] = round(time.monotonic() - started, 2)
    (directory / 'qualification.json').write_text(json.dumps(result, indent=2, default=str) + '\n')
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--design', default='all')
    parser.add_argument(
        '--guardring', choices=['ordinary', 'dnwell', 'both', 'compatibility'], default='both'
    )
    parser.add_argument('--macro-config', help='repository-relative pin/outline configuration JSON')
    parser.add_argument(
        '--out', help='explicit output destination; default is a unique run under output_root'
    )
    args = parser.parse_args(argv)
    destination = output_path(args.out) if args.out is not None else None
    if destination is not None and destination.exists():
        parser.error('output directory already exists; choose a fresh run directory')
    design_names = fixtures().names() if args.design == 'all' else [args.design]
    for design in design_names:
        fixtures().path(design)
    modes = ['ordinary', 'dnwell'] if args.guardring == 'both' else [args.guardring]
    from mg.composition import local_path

    macro_config = json.loads(local_path(ROOT, args.macro_config).read_text()) if args.macro_config else None
    if destination is None:
        from mg.output_paths import new_run_directory

        destination = new_run_directory('macro-qualification')
    rows = []
    for design in design_names:
        for mode in modes:
            row = qualify(design, mode, destination / design / mode, macro_config)
            rows.append(row)
            print(
                json.dumps({k: row.get(k) for k in ['design', 'guardring', 'status', 'elapsed_s', 'error']}),
                flush=True,
            )
            (destination / 'summary.json').write_text(json.dumps(rows, indent=2, default=str) + '\n')
    return 0 if all(r['status'] == 'PASS' for r in rows) else 1


if __name__ == '__main__':
    raise SystemExit(main())
