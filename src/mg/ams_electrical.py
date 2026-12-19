"""Nominal transistor-level AMS measurements, with explicit source provenance."""

from __future__ import annotations
import csv
import hashlib
import json
from pathlib import Path
import statistics

from mg.analysis import Testbench
from mg.ams_blocks import reference_netlist, _deck, _definitions
from mg.ams_cosim import analog_netlist, _at
from mg.converters import dac_metrics


def _record(outdir, text, result, extracted):
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / 'netlist.spice').write_text(text)
    result.update(
        scope='extracted analog leaves' if extracted else 'schematic analog',
        netlist_sha256=hashlib.sha256(text.encode()).hexdigest(),
        temperature_c=27,
        pdk='gf180mcuD',
    )
    (outdir / 'qualification.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def _sources(code=15, trial=0):
    return {
        'ain': 0,
        'sample': 3.3,
        **{f't{i}': 3.3 * ((trial >> i) & 1) for i in range(4)},
        **{f'u{i}': 3.3 * ((code >> i) & 1) for i in range(4)},
    }


def _bench(text, cell, outdir, *, sources, probes, extra=(), supplies=None):
    return Testbench(
        text,
        cell,
        pdk='gf180mcuD',
        temp=27,
        supplies=supplies if supplies is not None else {'vdd': 3.3, 'vss': 0},
        sources=sources,
        probes=probes,
        extra_lines=[
            '.options reltol=1e-5',
            '.save ' + ' '.join(p if '(' in p else f'v({p})' for p in probes),
            *extra,
        ],
        timeout=600,
        workdir=str(outdir),
    )


def measure_loaded_dac(outdir, *, extracted=None, netlist=None, scope=None):
    if netlist is not None and not scope:
        raise ValueError('custom routed netlist requires explicit measurement scope')
    outdir = Path(outdir)
    text = netlist if netlist is not None else analog_netlist(extracted)
    values = []
    refs = []
    for k in range(16):
        r = _bench(
            text, 'ams_analog_system', outdir / f'code-{k}', sources=_sources(k), probes=['udac', 'vref']
        ).op()
        if not r.ok:
            raise RuntimeError('loaded DAC operating point failed')
        values.append(r.value('udac'))
        refs.append(r.value('vref'))
    metrics = dac_metrics(range(16), values, vref=refs[-1])
    passed = metrics['status'] == 'PASS' and min(refs) >= 1.14 and max(refs) <= 1.26
    result = _record(
        outdir,
        text,
        dict(
            status='PASS' if passed else 'FAIL',
            metrics=metrics,
            voltages_v=values,
            references_v=refs,
            reference_convention='actual loaded VREF at code15, internal trial DAC zero; fixed for sweep; no fit',
        ),
        extracted,
    )
    if scope:
        result['scope'] = scope
        (outdir / 'qualification.json').write_text(json.dumps(result, indent=2) + '\n')
    data = outdir / 'dac.csv'
    with data.open('w') as f:
        writer = csv.writer(f)
        writer.writerow(['code', 'voltage', 'reference'])
        writer.writerows(zip(range(16), values, refs))
    (outdir / 'dac.meta.json').write_text(
        json.dumps(
            dict(
                netlist_sha256=result['netlist_sha256'],
                engine='ngspice',
                scope='extracted' if extracted else 'schematic',
            ),
            indent=2,
        )
        + '\n'
    )
    return result


def measure_reference_startup(outdir, *, extracted=None):
    outdir = Path(outdir)
    text = reference_netlist(extracted)
    tb = _bench(
        text,
        'ams_reference',
        outdir,
        supplies={'vss': 0},
        sources={'vdd': 'PWL(0 0 10u 3.3 6m 3.3)'},
        probes=['vref'],
        extra=['Rload vref 0 10k', 'Cload vref 0 10p', 'Iload vref 0 PULSE(0 120u 2m 1u 1u 500u 1m)'],
    )
    r = tb.run(
        ['set num_threads=1', 'tran 5u 6m', 'wrdata tran.dat v(vref)'],
        analysis='tran',
        x_name='time',
        probes=['vref'],
        datfile='tran.dat',
    )
    if not r.ok:
        raise RuntimeError('reference startup simulation failed')
    voltage = r.get('vref')
    pre = [(t, v) for t, v in zip(r.x, voltage) if t < 0.0019]
    target = statistics.median(v for t, v in pre if t > 0.001)
    bad = [i for i, (t, v) in enumerate(pre) if abs(v - target) > 0.01 * target]
    index = max(bad, default=-1) + 1
    startup = pre[index][0] if index < len(pre) else None
    loaded = [v for t, v in zip(r.x, voltage) if t >= 0.0021]
    passed = (
        startup is not None
        and startup <= 0.005
        and 1.14 <= min(loaded) <= max(loaded) <= 1.26
        and 1.14 <= target <= 1.26
    )
    return _record(
        outdir,
        text,
        dict(
            status='PASS' if passed else 'FAIL',
            startup_s=startup,
            settled_vref_v=target,
            loaded_min_v=min(loaded),
            loaded_max_v=max(loaded),
            load='10kohm||10pF plus switched120uA; conservative both-DAC load',
        ),
        extracted,
    )


def measure_samplehold(outdir, *, extracted=None):
    outdir = Path(outdir)
    text = _deck(
        'ams_hold_tb',
        'vdd vss vin sample held',
        'Rsource vin ain 1k\nXH vdd vss ain sample held ams_samplehold',
    ) + _definitions(['ams_samplehold'], extracted)
    cases = []
    for start, finish in ((0, 1.2), (1.2, 0)):
        tb = _bench(
            text,
            'ams_hold_tb',
            outdir / f'{start}-{finish}',
            sources={
                'vin': f'PWL(0 {start} 100u {start} 100.001u {finish} 800u {finish})',
                'sample': 'PULSE(0 3.3 100u 1n 1n 32u 2m)',
            },
            probes=['held'],
        )
        r = tb.run(
            ['set num_threads=1', 'tran 1u 800u', 'wrdata tran.dat v(held)'],
            analysis='tran',
            x_name='time',
            probes=['held'],
            datfile='tran.dat',
        )
        if not r.ok:
            raise RuntimeError('sample/hold transient failed')
        acquisition = abs(_at(r, 'held', 131.99) - finish)
        droop = abs(_at(r, 'held', 132.1) - _at(r, 'held', 716))
        capture_error = abs(_at(r, 'held', 132.1) - finish)
        cases.append(
            dict(
                start_v=start,
                target_v=finish,
                acquisition_error_v=acquisition,
                capture_error_v=capture_error,
                hold_droop_v=droop,
                status='PASS' if max(acquisition, droop, capture_error) <= 1.2 / 128 else 'FAIL',
            )
        )
    return _record(
        outdir,
        text,
        dict(
            status='PASS' if all(c['status'] == 'PASS' for c in cases) else 'FAIL',
            cases=cases,
            input_resistance_ohm=1000,
            acquisition_us=32,
            hold_us=584,
        ),
        extracted,
    )


def measure_transition_centers(outdir, *, extracted=None):
    """Static real-comparator sweeps guide, but do not replace, dynamic brackets."""
    outdir = Path(outdir)
    text = analog_netlist(extracted)
    centers = []
    op = _bench(text, 'ams_analog_system', outdir / 'reference-op', sources=_sources(), probes=['vref']).op()
    if not op.ok:
        raise RuntimeError('loaded reference operating point failed')
    reference = op.value('vref')
    for k in range(1, 16):
        tb = _bench(
            text,
            'ams_analog_system',
            outdir / f'trial-{k}',
            sources=_sources(trial=k),
            probes=['cmp', 'vref'],
        )
        r = tb.run(
            ['set num_threads=1', 'dc Vsrc0 0 1.3 .003', 'wrdata dc.dat v(cmp) v(vref)'],
            analysis='dc',
            x_name='vin',
            probes=['cmp', 'vref'],
            datfile='dc.dat',
        )
        if not r.ok:
            raise RuntimeError('comparator DC sweep failed')
        outputs = r.get('cmp')
        if any(b < a - 1e-5 for a, b in zip(outputs, outputs[1:])):
            raise ValueError('nonmonotonic comparator transfer')
        high = next((i for i, v in enumerate(outputs) if v >= 2.31), None)
        if high is None:
            raise ValueError('comparator never reaches logic high')
        low = max((i for i in range(high) if outputs[i] <= 0.99), default=-1)
        if low < 0:
            raise ValueError('comparator never reaches logic low')
        midpoint = (r.x[low] + r.x[high]) / 2
        centers.append(
            dict(
                transition=k,
                static_center_v=midpoint,
                static_center_lsb=midpoint / (reference / 16),
                static_uncertainty_v=(r.x[high] - r.x[low]) / 2,
            )
        )
    return _record(
        outdir,
        text,
        dict(
            status='PASS',
            vref_v=reference,
            transitions=centers,
            limitations=['static acquisition-on test; dynamic SAR brackets still required'],
        ),
        extracted,
    )
