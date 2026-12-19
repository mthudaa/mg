"""Bounded real SAR RTL / ngspice exchange with continuous-trace replay.

Each analog prefix is replayed from the same operating point and includes
every prior switching edge. No analog state is invented between SAR bits.
The final continuous simulation independently checks all sampled decisions.
"""

from __future__ import annotations
from bisect import bisect_left
import json
from pathlib import Path
import subprocess

from mg.output_paths import _output_destination, new_run_directory
from mg.composition import local_path


class SarBridge:
    def __init__(self, root, outdir=None, *, controller_manifest=None, functional_library=None):
        root = Path(root).resolve()
        outdir = (
            new_run_directory('ams_cosim', 'bridge')
            if outdir is None
            else _output_destination(outdir, repository=root)
        )
        if bool(controller_manifest) != bool(functional_library):
            raise ValueError('routed controller requires manifest and functional library together')
        outdir.mkdir(parents=True, exist_ok=True)
        top = 'sar4'
        sources = [local_path(root, 'projects/ams_mcu8/rtl/sar4.sv')]
        cpp = local_path(root, 'projects/ams_mcu8/tb/sar_bridge.cpp')
        self.metadata = dict(scope='SAR RTL')
        if controller_manifest:
            from mg.routed_sar import derive_routed_sar

            derived = derive_routed_sar(
                controller_manifest, functional_library, root=root, outdir=outdir / 'derived'
            )
            top = derived['top']
            sources = [Path(derived['source']), Path(derived['library'])]
            adapted = outdir / 'post_sar_bridge.cpp'
            adapted.write_text(cpp.read_text().replace('Vsar4', 'Vpost_sar'))
            cpp = adapted
            self.metadata = dict(scope='mapped controller zero-delay GLS', derivation=derived['metadata'])
        command = [
            'verilator',
            '--cc',
            '--exe',
            '--build',
            '-Wno-fatal',
            '--top-module',
            top,
            '--Mdir',
            str(outdir / 'obj'),
            *[str(p) for p in sources],
            str(cpp),
        ]
        r = subprocess.run(command, capture_output=True, text=True, timeout=180)
        (outdir / 'build.log').write_text(r.stdout + r.stderr)
        if r.returncode:
            raise RuntimeError('SAR bridge compilation failed: ' + r.stderr[-1000:])
        (outdir / 'controller.json').write_text(json.dumps(self.metadata, indent=2) + '\n')
        self.process = subprocess.Popen(
            [str(outdir / f'obj/V{top}')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )

    def advance(self, cycles, *, start=0, cmp=0, reset=1):
        self.process.stdin.write(f'{cycles} {start} {cmp} {reset}\n')
        self.process.stdin.flush()
        fields = self.process.stdout.readline().split()
        if len(fields) != 6:
            raise RuntimeError('SAR bridge closed unexpectedly')
        return dict(zip(('trial', 'sample', 'data', 'ready', 'busy', 'done'), map(int, fields)))

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def analog_netlist(extracted=None):
    from mg.ams_blocks import _deck, _definitions, dac_netlist, reference_netlist

    top = _deck(
        'ams_analog_system',
        'vdd vss ain sample t0 t1 t2 t3 u0 u1 u2 u3 cmp vref udac',
        '''
Rsource ain sampled_input 1k
XH vdd vss sampled_input sample held ams_samplehold
XD vdd vss vref t0 t1 t2 t3 trial ams_dac4
XC vdd vss held trial cmp ams_comparator
XV vdd vss vref ams_reference
XU vdd vss vref u0 u1 u2 u3 udac ams_dac4
Rload udac vss 1Meg
Cload udac vss 1p
Cref vref vss 10p
''',
    )
    definitions = (
        dac_netlist(extracted)
        + reference_netlist(extracted)
        + _definitions(['ams_samplehold', 'ams_comparator'], extracted)
    )
    return top + '\n'.join(x for x in definitions.splitlines() if not x.startswith('.lib')) + '\n'


def _pwl(events, key, stop_us):
    pts = [(0, events[0][key] * 3.3)]
    value = pts[0][1]
    for e in events[1:]:
        new = e[key] * 3.3
        if new != value:
            pts += [(e['time_us'] * 1e-6, value), ((e['time_us'] + 0.001) * 1e-6, new)]
            value = new
    pts.append((stop_us * 1e-6, value))
    return 'PWL(' + ' '.join(f'{t:.12g} {v:.12g}' for t, v in pts) + ')'


def _at(result, probe, time_us):
    x = result.x
    i = bisect_left(x, time_us * 1e-6)
    values = result.get(probe)
    return values[min(i, len(values) - 1)]


def _solver_options(solver):
    if solver not in ('sparse', 'klu'):
        raise ValueError('unsupported analog solver')
    if solver == 'klu':
        version = subprocess.run(['ngspice', '--version'], capture_output=True, text=True, timeout=10)
        if 'Compiled with KLU' not in version.stdout + version.stderr:
            raise ValueError('requested KLU solver is not available in this ngspice build')
    return f'.options {solver} reltol=1e-5'


def _analog(text, events, stop, vin, user_code, workdir, solver="sparse"):
    from mg.analysis import Testbench

    sources = {'ain': vin, 'sample': _pwl(events, 'sample', stop)}
    sources.update({f't{i}': _pwl(events, f't{i}', stop) for i in range(4)})
    sources.update({f'u{i}': 3.3 * ((user_code >> i) & 1) for i in range(4)})
    tb = Testbench(
        text,
        'ams_analog_system',
        pdk='gf180mcuD',
        supplies={'vdd': 3.3, 'vss': 0},
        sources=sources,
        probes=['cmp', 'vref', 'udac', 'v(xdut.held)', 'v(xdut.trial)'],
        extra_lines=[_solver_options(solver), '.save v(cmp) v(vref) v(udac) v(xdut.held) v(xdut.trial)'],
        timeout=180,
        workdir=str(workdir),
    )
    # These small MOS populations do not benefit from parallel model evaluation.
    # Pin the thread count so scheduling does not dominate a large passive mesh.
    probes = ['cmp', 'vref', 'udac', 'v(xdut.held)', 'v(xdut.trial)']
    r = tb.run(
        [
            'set num_threads=1',
            f'tran 1u {stop:.9g}u 0',
            'wrdata tran.dat v(cmp) v(vref) v(udac) v(xdut.held) v(xdut.trial)',
        ],
        analysis='tran',
        x_name='time',
        probes=probes,
        datfile='tran.dat',
    )
    if not r.ok:
        raise RuntimeError('analog prefix failed: ' + r.stderr[-1200:])
    return r


def _logic(voltage):
    if voltage <= 0.99:
        return 0
    if voltage >= 2.31:
        return 1
    raise ValueError(f'comparator has not resolved to a valid3.3V logic level: {voltage}')


def qualify_conversions(
    codes,
    *,
    root,
    outdir=None,
    extracted=None,
    user_code=15,
    controller_manifest=None,
    functional_library=None,
    solver="sparse",
):
    options = _solver_options(solver)
    root = Path(root).resolve()
    outdir = (
        new_run_directory('ams_cosim', 'conversions')
        if outdir is None
        else _output_destination(outdir, repository=root)
    )
    outdir.mkdir(parents=True, exist_ok=True)
    text = analog_netlist(extracted)
    (outdir / 'analog_system.spice').write_text(text)
    bridge = SarBridge(
        root,
        outdir / 'bridge',
        controller_manifest=controller_manifest,
        functional_library=functional_library,
    )
    records = []
    try:
        # Measure the loaded reference with real bias/buffer and both DACs.
        from mg.analysis import Testbench

        supplies = {'vdd': 3.3, 'vss': 0}
        source = {
            'ain': 0,
            'sample': 3.3,
            **{f't{i}': 0 for i in range(4)},
            **{f'u{i}': 3.3 * ((user_code >> i) & 1) for i in range(4)},
        }
        op = Testbench(
            text,
            'ams_analog_system',
            pdk='gf180mcuD',
            supplies=supplies,
            sources=source,
            probes=['vref'],
            extra_lines=[options],
            workdir=str(outdir / 'reference-op'),
        ).op()
        if not op.ok:
            raise RuntimeError('reference operating point failed')
        vref = op.value('vref')
        for code in codes:
            if type(code) is not int or not 0 <= code < 16:
                raise ValueError('conversion code must be0..15')
            bridge.advance(2, reset=0)
            warm = bridge.advance(10002)
            if not warm['ready']:
                raise RuntimeError('reference startup holdoff failed')
            bridge.advance(1, start=1)
            events = [dict(time_us=0, sample=1, **{f't{i}': 0 for i in range(4)})]
            state = bridge.advance(32)
            events.append(
                dict(time_us=32, sample=0, **{f't{i}': (state['trial'] >> i) & 1 for i in range(4)})
            )
            elapsed = 32
            decisions = []
            vin = (code + 0.5) * vref / 16
            for bit in (3, 2, 1, 0):
                bridge.advance(128)
                elapsed += 128
                analog = _analog(
                    text, events, elapsed, vin, user_code, outdir / f'code-{code}/bit-{bit}', solver=solver
                )
                comparator = _at(analog, 'cmp', elapsed)
                decision = _logic(comparator)
                decisions.append(
                    dict(
                        bit=bit,
                        time_us=elapsed,
                        logic=decision,
                        voltage=comparator,
                        held_v=_at(analog, 'v(xdut.held)', elapsed),
                        trial_v=_at(analog, 'v(xdut.trial)', elapsed),
                    )
                )
                state = bridge.advance(10, cmp=decision)
                elapsed += 10
                events.append(
                    dict(time_us=elapsed, sample=0, **{f't{i}': (state['trial'] >> i) & 1 for i in range(4)})
                )
            replay = _analog(
                text, events, elapsed + 2, vin, user_code, outdir / f'code-{code}/continuous', solver=solver
            )
            matched = all(_logic(_at(replay, 'cmp', d['time_us'])) == d['logic'] for d in decisions)
            droop = abs(_at(replay, 'v(xdut.held)', 32.01) - _at(replay, 'v(xdut.held)', elapsed))
            passed = bool(
                state['done']
                and not state['busy']
                and state['data'] == code
                and matched
                and elapsed <= 640
                and droop <= vref / 128
            )
            records.append(
                dict(
                    input_code=code,
                    vin_v=vin,
                    result=state['data'],
                    latency_us=elapsed,
                    status='PASS' if passed else 'FAIL',
                    continuous_replay_matches=matched,
                    decisions=decisions,
                    events=events,
                    held_droop_v=droop,
                )
            )
            (outdir / f'code-{code}/result.json').write_text(json.dumps(records[-1], indent=2) + '\n')
    finally:
        bridge.close()
    result = dict(
        status='PASS'
        if records and all(r['status'] == 'PASS' for r in records) and 1.14 <= vref <= 1.26
        else 'FAIL',
        scope='extracted analog + actual SAR RTL' if extracted else 'schematic analog + actual SAR RTL',
        vref_v=vref,
        conversions=records,
        limitations=[
            'steady-state powered reference; startup qualified separately',
            'controller uses zero-delay functional simulation; no routed timing or top interconnect qualification',
        ],
    )
    import hashlib

    result.update(
        netlist_sha256=hashlib.sha256(text.encode()).hexdigest(),
        pdk='gf180mcuD',
        temperature_c=27,
        user_dac_code=user_code,
        solver=solver,
    )
    result['controller'] = bridge.metadata
    if controller_manifest:
        result['scope'] = result['scope'].replace('actual SAR RTL', 'mapped controller zero-delay GLS')
    (outdir / 'qualification.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def _pause_marker(pauses):
    """Force accepted timepoints only at actual feedback edges.

    A free-running marker clock needlessly resolves nanosecond transitions
    every half-cycle in the full distributed RC network.
    """
    pauses = list(pauses)
    if not pauses or any(t <= 0 for t in pauses) or any(b - a <= 2e-9 for a, b in zip(pauses, pauses[1:])):
        raise ValueError('pause times must be positive and strictly increasing')
    points = ['0 0']
    for t in pauses:
        points.extend([f'{t - 1e-10:.15g} 0', f'{t:.15g} 1', f'{t + 1e-10:.15g} 0'])
    return 'Vbreak clock_marker 0 PWL(' + ' '.join(points) + ')'


def qualify_interactive_inputs(
    cases,
    *,
    root,
    outdir=None,
    extracted=None,
    user_code=15,
    controller_manifest=None,
    functional_library=None,
    solver="sparse",
):
    """One analog solver run per case; real RTL controls its feedback updates.

    A second independent continuous replay verifies the full measured trace.
    Input levels are specified in units of loaded VREF/16, without fitting.
    """
    import math
    import re
    from mg.analysis import Testbench
    from mg.interactive_spice import InteractiveSpice

    options = _solver_options(solver)
    root = Path(root).resolve()
    outdir = (
        new_run_directory('ams_cosim', 'interactive')
        if outdir is None
        else _output_destination(outdir, repository=root)
    )
    cases = list(cases)
    if not 1 <= len(cases) <= 64:
        raise ValueError('bounded co-simulation requires1..64cases')
    if len({c['name'] for c in cases}) != len(cases):
        raise ValueError('duplicate simulation case name')
    for c in cases:
        if (
            not re.fullmatch(r'[A-Za-z0-9_-]+', c['name'])
            or type(c['expected']) is not int
            or not 0 <= c['expected'] < 16
        ):
            raise ValueError('invalid simulation case name/result')
        if not math.isfinite(c['level_lsb']) or not 0 <= c['level_lsb'] <= 17:
            raise ValueError('input outside supported safe conversion range')
    outdir.mkdir(parents=True, exist_ok=True)
    text = analog_netlist(extracted)
    (outdir / 'analog_system.spice').write_text(text)
    controls = {
        'ain': 0,
        'sample': 3.3,
        **{f't{i}': 0 for i in range(4)},
        **{f'u{i}': 3.3 * ((user_code >> i) & 1) for i in range(4)},
    }
    op = Testbench(
        text,
        'ams_analog_system',
        pdk='gf180mcuD',
        supplies={'vdd': 3.3, 'vss': 0},
        sources=controls,
        probes=['vref'],
        extra_lines=[options],
        workdir=str(outdir / 'reference-op'),
    ).op()
    if not op.ok:
        raise RuntimeError('loaded reference has no operating point')
    vref = op.value('vref')
    bridge = SarBridge(
        root,
        outdir / 'bridge',
        controller_manifest=controller_manifest,
        functional_library=functional_library,
    )
    records = []
    try:
        for c in cases:
            directory = outdir / c['name']
            directory.mkdir(parents=True, exist_ok=True)
            record = dict(
                name=c['name'],
                expected=c['expected'],
                level_lsb=c['level_lsb'],
                status='FAIL',
                analog_solver_runs=0,
            )
            try:
                bridge.advance(2, reset=0)
                bridge.advance(10002)
                bridge.advance(1, start=1)
                source = dict(controls, ain=c['level_lsb'] * vref / 16)
                tb = Testbench(
                    text,
                    'ams_analog_system',
                    pdk='gf180mcuD',
                    supplies={'vdd': 3.3, 'vss': 0},
                    sources=source,
                    extra_lines=[
                        _solver_options(solver),
                        '.save v(cmp) v(vref) v(udac) v(xdut.held) v(xdut.trial)',
                        _pause_marker([t * 1e-6 for t in (32, 160, 170, 298, 308, 436, 446, 574, 584)]),
                    ],
                    workdir=str(directory / 'interactive'),
                )
                events = [dict(time_us=0, sample=1, **{f't{i}': 0 for i in range(4)})]
                decisions = []
                with InteractiveSpice(tb.build_deck([], []), directory / 'interactive', timeout=240) as sim:
                    sim.start(32e-6, 586e-6, step=1e-6)
                    record['analog_solver_runs'] = 1
                    sample = sim.values(['xdut.held'])
                    state = bridge.advance(32)
                    events.append(
                        dict(
                            time_us=sample['time_s'] * 1e6,
                            sample=0,
                            **{f't{i}': (state['trial'] >> i) & 1 for i in range(4)},
                        )
                    )
                    sim.alter(
                        {'Vsrc1': 0, **{f'Vsrc{i + 2}': 3.3 * ((state['trial'] >> i) & 1) for i in range(4)}}
                    )
                    elapsed = 32
                    for bit in (3, 2, 1, 0):
                        bridge.advance(128)
                        elapsed += 128
                        sim.resume(elapsed * 1e-6)
                        measured = sim.values(['cmp', 'vref', 'xdut.held', 'xdut.trial'])
                        if abs(measured['time_s'] - elapsed * 1e-6) > 1e-9:
                            raise ValueError('analog pause missed digital clock boundary')
                        decision = _logic(measured['cmp'])
                        decisions.append(
                            dict(bit=bit, time_us=measured['time_s'] * 1e6, logic=decision, **measured)
                        )
                        state = bridge.advance(10, cmp=decision)
                        elapsed += 10
                        sim.resume(elapsed * 1e-6)
                        capture = sim.values(['cmp'])
                        if _logic(capture['cmp']) != decision:
                            raise ValueError('comparator changed within its capture window')
                        events.append(
                            dict(
                                time_us=capture['time_s'] * 1e6,
                                sample=0,
                                **{f't{i}': (state['trial'] >> i) & 1 for i in range(4)},
                            )
                        )
                        sim.alter({f'Vsrc{i + 2}': 3.3 * ((state['trial'] >> i) & 1) for i in range(4)})
                    sim.resume(None)
                    raw = sim.save(['cmp', 'vref', 'udac', 'xdut.held', 'xdut.trial'])
                replay = _analog(
                    text,
                    events,
                    586,
                    source['ain'],
                    user_code,
                    directory / 'continuous-replay',
                    solver=solver,
                )
                matched = all(_logic(_at(replay, 'cmp', d['time_us'])) == d['logic'] for d in decisions)
                differences = [
                    abs(_at(replay, p, d['time_us']) - d[key])
                    for d in decisions
                    for p, key in [
                        ('vref', 'vref'),
                        ('v(xdut.held)', 'xdut.held'),
                        ('v(xdut.trial)', 'xdut.trial'),
                    ]
                ]
                difference = max(differences)
                droop = abs(_at(raw, 'v(xdut.held)', 32.01) - _at(raw, 'v(xdut.held)', 584))
                ref_min, ref_max = min(raw.get('vref')), max(raw.get('vref'))
                passed = bool(
                    state['done']
                    and not state['busy']
                    and state['data'] == c['expected']
                    and matched
                    and difference <= vref / 16 * 0.02
                    and droop <= vref / 128
                    and 1.14 <= ref_min <= ref_max <= 1.26
                )
                record.update(
                    result=state['data'],
                    status='PASS' if passed else 'FAIL',
                    latency_us=584,
                    continuous_replay_matches=matched,
                    max_sample_replay_difference_v=difference,
                    held_droop_v=droop,
                    vref_min_v=ref_min,
                    vref_max_v=ref_max,
                    decisions=decisions,
                    events=events,
                )
            except Exception as exc:
                record['error'] = f'{type(exc).__name__}: {exc}'
            records.append(record)
            (directory / 'result.json').write_text(json.dumps(record, indent=2) + '\n')
    finally:
        bridge.close()
    result = dict(
        status='PASS' if all(c['status'] == 'PASS' for c in records) and 1.14 <= vref <= 1.26 else 'FAIL',
        scope='extracted analog + actual SAR RTL' if extracted else 'schematic analog + actual SAR RTL',
        vref_v=vref,
        conversions=records,
        engine='interactive retained-state feedback + independent continuous replay',
        limitations=[
            'steady-state reference; startup is a separate gate',
            'controller timing and top interconnect not included',
        ],
    )
    import hashlib

    result.update(
        netlist_sha256=hashlib.sha256(text.encode()).hexdigest(),
        pdk='gf180mcuD',
        temperature_c=27,
        user_dac_code=user_code,
        solver=solver,
    )
    result['controller'] = bridge.metadata
    if controller_manifest:
        result['scope'] = result['scope'].replace('actual SAR RTL', 'mapped controller zero-delay GLS')
    (outdir / 'qualification.json').write_text(json.dumps(result, indent=2) + '\n')
    return result
