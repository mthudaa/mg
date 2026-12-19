#!/usr/bin/env python3
"""Qualify the GF180 AMS candidates; preserve every attempted run's evidence."""

from __future__ import annotations
import argparse
import contextlib
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))


def macro_config(name):
    analog = {
        'ams_dac_slice': {'vref': 'input', 'left': 'inout', 'right': 'inout'},
        'ams_dac_last': {'vref': 'input', 'left': 'inout'},
        'ams_comparator': {'inp': 'input', 'inn': 'input', 'out': 'output'},
        'ams_samplehold': {'ain': 'input', 'held': 'output'},
        'ams_reference_core': {'raw': 'output', 'vb': 'output'},
        'ams_reference_buffer': {'inp': 'input', 'inn': 'input', 'vb': 'input', 'out': 'output'},
    }[name]
    pins = {n: {'direction': d, 'edge': 'W' if d == 'input' else 'E'} for n, d in analog.items()}
    for n in ('code',) if name.startswith('ams_dac') else ('sample',) if name == 'ams_samplehold' else ():
        pins[n] = {'direction': 'input', 'edge': 'S'}
    return {'guardring': 'dnwell', 'supplies': {'power': 'vdd', 'ground': 'vss'}, 'pins': pins}


def qualify(names, output=None):
    from mg.ams_blocks import leaf_netlists, dac_netlist, reference_netlist
    from mg.pipeline import spice_to_gds_with_checks
    from mg.checks import run_pex
    from mg.pdk_profile import load
    from mg.output_paths import new_run_directory, _output_destination, _contained_path, _display_path

    blocks = leaf_netlists()
    selected = list(names or blocks)
    for name in selected:
        if name not in blocks:
            raise ValueError(f'unknown leaf {name}')
    # Maintained sources are inputs, never a generation destination.
    inputs = ROOT / 'projects/ams_mcu8/netlists'
    for name, text in {**blocks, 'ams_dac4': dac_netlist(), 'ams_reference': reference_netlist()}.items():
        path = _contained_path(ROOT, inputs / f'{name}.spice')
        if path.exists() and path.read_text().strip() != text.strip():
            raise ValueError(f'preserve existing input {_display_path(path, ROOT)}; generator/source differs')
    if output is None:
        output = new_run_directory('ams', 'leaves')
    else:
        output = _output_destination(output, repository=ROOT)
        if output.exists():
            raise ValueError('qualification destination already exists; choose a new run directory')
        output.mkdir(parents=True)
    records = []
    for name in selected:
        if name not in blocks:
            raise ValueError(f'unknown leaf {name}')
        d = output / name
        d.mkdir()
        (d / 'generated_netlist.spice').write_text(blocks[name])
        item = {
            'leaf': name,
            'status': 'FAIL',
            'source_sha256': hashlib.sha256(blocks[name].encode()).hexdigest(),
        }
        with (
            (d / 'log.txt').open('w') as log,
            contextlib.redirect_stdout(log),
            contextlib.redirect_stderr(log),
        ):
            try:
                r = spice_to_gds_with_checks(
                    blocks[name],
                    pdk='gf180mcuD',
                    outdir=str(d),
                    gds_path=str(d / f'{name}.gds'),
                    macro_config=macro_config(name),
                    verbosity=0,
                )
                item.update(
                    physical='PASS' if r.get('all_pass') else 'FAIL',
                    macro=(r.get('macro') or {}).get('status', 'NOT RUN'),
                    verification=r.get('verification'),
                    drc_magic=r.get('drc', {}).get('clean'),
                    drc_signoff=r.get('drc_signoff', {}).get('verdict'),
                    lvs=r.get('lvs', {}).get('match'),
                )
                if r.get('all_pass') and item['macro'] == 'PASS':
                    with load('gf180mcuD').env():
                        rc = run_pex(r['gds_path'], cell_name=name, mode=3, workdir=str(d / 'full_rc'))
                    (d / 'full_rc/log.txt').write_text(rc.get('log', ''))
                    item['full_rc'] = {
                        k: rc.get(k) for k in ('pex_path', 'inventory', 'summary', 'returncode')
                    }
                    if rc.get('pex_path') and rc.get('inventory', {}).get('has_interconnect_rc'):
                        item['status'] = 'PASS'
                item['manifest'] = _display_path(d / f'{name}.views.json', ROOT)
            except Exception as exc:
                import traceback

                traceback.print_exc()
                item['error'] = str(exc)
        records.append(item)
        (d / 'qualification.json').write_text(json.dumps(item, indent=2, default=str) + '\n')
        print(json.dumps(item, default=str), flush=True)
    result = {
        'status': 'PASS' if all(r['status'] == 'PASS' for r in records) else 'FAIL',
        'scope': 'leaf physical + full RC extraction; not extracted functional qualification',
        'pdk': 'gf180mcuD',
        'leaves': records,
    }
    (output / 'qualification.json').write_text(json.dumps(result, indent=2, default=str) + '\n')
    return result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--leaf', action='append')
    p.add_argument('--outdir', help='explicit output destination; default is a unique run under output_root')
    a = p.parse_args(argv)
    return 0 if qualify(a.leaf, a.outdir)['status'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
