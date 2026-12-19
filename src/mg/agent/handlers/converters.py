"""Converter accuracy from recorded measurements, with source binding."""

import csv
import json
from pathlib import Path
from mg.agent.envelope import Result
from mg.agent import runio


def _measure(args, ctx, kind):
    from mg.config import repo_root
    from mg.composition import local_path, digest
    from mg.converters import adc_metrics, dac_metrics

    root = Path(repo_root()).resolve()
    r = Result(tool=f'measure.{kind}')
    data = local_path(root, args['data'])
    meta_path = data.with_suffix('.meta.json')
    meta = {}
    if meta_path.is_file():
        meta = json.loads(local_path(root, meta_path.relative_to(root)).read_text())
    if args.get('netlist'):
        source = local_path(root, args['netlist'])
        if meta.get('netlist_sha256') != digest(source) or (
            args.get('post_layout') and meta.get('scope') != 'extracted'
        ):
            r.set('FAIL', 'measurement does not match this netlist/stage')
            return r.issue(
                'MEASUREMENT_SOURCE',
                'missing/stale source hash or wrong extracted scope',
                hint='rerun the sweep on the exact requested netlist and write its data.meta.json',
            )
    if data.stat().st_size > 32 * 1024 * 1024:
        raise ValueError('converter sweep exceeds 32 MiB')
    with data.open() as f:
        rows = list(csv.DictReader(f))
    if kind == 'adc':
        m = adc_metrics(
            [float(x['vin']) for x in rows],
            [float(x['code']) for x in rows],
            vref=float(args['vref']),
            bits=int(args.get('bits') or 4),
        )
    else:
        m = dac_metrics(
            [float(x['code']) for x in rows],
            [float(x['voltage']) for x in rows],
            vref=float(args['vref']),
            bits=int(args.get('bits') or 4),
        )
    r.metrics = m
    r.data['measurement_provenance'] = meta
    r.data['scope'] = 'measurement accuracy only; not physical or system qualification'
    r.set(m['status'], f'{kind.upper()} recorded accuracy {m["status"]}; no gain/offset fit')
    if args.get('spec'):
        from mg.agent.handlers.spec import apply

        if not apply(r, m, args['spec'], source='extracted' if args.get('post_layout') else 'schematic'):
            r.set('FAIL')
    result = ctx.path(f'{kind}_metrics.json')
    result.write_text(json.dumps(dict(metrics=m, provenance=meta), indent=2) + '\n')
    r.artifacts.update(metrics_json=runio.rel(result), data=runio.rel(data))
    return r


def adc(args, ctx):
    return _measure(args, ctx, 'adc')


def dac(args, ctx):
    return _measure(args, ctx, 'dac')
