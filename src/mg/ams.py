"""Checked project orchestration for the GF180 four-bit mixed-signal example."""

from __future__ import annotations
from mg.compat import schema_id
import json
from pathlib import Path

from mg.composition import local_path
from mg.output_paths import (
    _output_destination,
    new_run_directory,
    _artifact_path,
    _artifact_view,
    _display_path,
)


def check_project(config, *, root):
    if schema_id(config.get('schema')) != 'mg.ams/1' or config.get('pdk') != 'gf180mcuD':
        raise ValueError('expected gf180mcuD mg.ams/1 project')
    if config.get('bits') != 4 or config.get('clock_hz') != 1000000:
        raise ValueError('first qualified project requires4bits and1MHz')
    for mapping in ('leaf_manifests', 'macro_manifests'):
        for path in config.get(mapping, {}).values():
            _artifact_path(path, repository=root, must_exist=False)
    for item in config.get('extracted_leaves', {}).values():
        _artifact_path(item['path'], repository=root, must_exist=False)
    if config.get('pdk_extension'):
        _artifact_path(config['pdk_extension'], repository=root, must_exist=False)
    from mg.ams_blocks import leaf_netlists

    canonical = leaf_netlists()
    if set(config['leaves']) != set(canonical):
        raise ValueError('AMS demo requires the six canonical leaves')
    for name, source in config['leaves'].items():
        if local_path(root, source).read_text().strip() != canonical[name].strip():
            raise ValueError(
                'AMS demo requires canonical leaf sources; use a composition for custom circuits: ' + name
            )
    from mg.netlist_check import check_netlist
    from mg.pdk_profile import load

    records = {}
    for name, source in config['leaves'].items():
        p = local_path(root, source)
        r = check_netlist(p.read_text(), load('gf180mcuD'))
        errors = [x for x in r['issues'] if x['severity'] == 'error']
        if errors:
            raise ValueError(f'{name}: {errors}')
        records[name] = 'PASS'
    for path in config['rtl']:
        local_path(root, path)
    return {'leaves': records, 'pdk': 'gf180mcuD', 'qualification': 'NOT RUN'}


def _port(name, kind, direction='inout'):
    return dict(name=name, kind=kind, direction=direction)


def compositions(leaf_manifests, *, root):
    """Build independent DAC, reference and complete SAR ADC configurations."""

    def leaf(inst, name, conns):
        analog = {
            'ams_dac_slice': ('vref', 'left', 'right'),
            'ams_dac_last': ('vref', 'left'),
            'ams_samplehold': ('ain', 'held'),
            'ams_comparator': ('inp', 'inn', 'out'),
            'ams_reference_core': ('raw', 'vb'),
            'ams_reference_buffer': ('inp', 'inn', 'vb', 'out'),
        }
        kinds = {n: 'analog' for n in analog[name]}
        if name.startswith('ams_dac'):
            kinds['code'] = 'digital'
        if name == 'ams_samplehold':
            kinds['sample'] = 'digital'
        if name == 'ams_comparator':
            kinds['out'] = 'digital'
        return dict(
            instance=inst,
            manifest=leaf_manifests[name],
            pin_kinds=kinds,
            connections=dict(vdd='avdd', vss='vss', **conns),
        )

    power = [_port('avdd', 'power'), _port('vss', 'ground')]
    common = dict(schema='mg.composition/1', pdk='gf180mcuD', die_area=[0, 0, 800, 800])
    dac_children = []
    for i in (3, 2, 1):
        dac_children.append(
            leaf(
                f'u_slice{i}',
                'ams_dac_slice',
                dict(vref='vref', code=f'code{i}', left='out' if i == 3 else f'n{i}', right=f'n{i - 1}'),
            )
        )
    dac_children.append(leaf('u_slice0', 'ams_dac_last', dict(vref='vref', code='code0', left='n0')))
    dac = dict(
        common,
        name='ams_dac4',
        ports=power
        + [_port('vref', 'analog', 'input'), _port('out', 'analog', 'output')]
        + [_port(f'code{i}', 'digital', 'input') for i in range(4)],
        nets=[_port(f'n{i}', 'analog') for i in range(3)],
        children=dac_children,
    )
    ref = dict(
        common,
        name='ams_reference',
        ports=power + [_port('vref', 'analog', 'output')],
        nets=[_port('raw', 'analog'), _port('vb', 'analog')],
        children=[
            leaf('u_reference', 'ams_reference_core', dict(raw='raw', vb='vb')),
            leaf('u_buffer', 'ams_reference_buffer', dict(inp='raw', inn='vref', vb='vb', out='vref')),
        ],
    )
    digital_in = ('clk', 'rst_n', 'start', 'cmp')
    digital_out = (
        'busy',
        'done',
        'ready',
        'sample',
        *[f'trial{i}' for i in range(4)],
        *[f'data{i}' for i in range(4)],
    )
    ctrl = dict(
        instance='u_sar',
        rtl=dict(
            module='sar4_scalar',
            sources=['projects/ams_mcu8/rtl/sar4.sv', 'projects/ams_mcu8/rtl/sar4_scalar.sv'],
            ports=[_port(n, 'digital', 'input') for n in digital_in]
            + [_port(n, 'digital', 'output') for n in digital_out],
        ),
        connections={n: n for n in (*digital_in, *digital_out)},
    )
    adc_children = []
    for child in dac_children:
        c = json.loads(json.dumps(child))
        c['connections'] = {
            k: ('trial_out' if v == 'out' else 'trial' + v[4:] if v.startswith('code') else v)
            for k, v in c['connections'].items()
        }
        adc_children.append(c)
    adc_children += [
        leaf('u_hold', 'ams_samplehold', dict(ain='ain', sample='sample', held='held')),
        leaf('u_cmp', 'ams_comparator', dict(inp='held', inn='trial_out', out='cmp')),
        ctrl,
    ]
    adc = dict(
        common,
        name='ams_adc4',
        clock={'port': 'clk', 'period_ns': 1000},
        ports=power
        + [_port('dvdd', 'power'), _port('ain', 'analog', 'input'), _port('vref', 'analog', 'input')]
        + [_port(n, 'digital', 'input') for n in ('clk', 'rst_n', 'start')]
        + [_port(n, 'digital', 'output') for n in ('busy', 'done', 'ready', *[f'data{i}' for i in range(4)])],
        nets=[_port(f'n{i}', 'analog') for i in range(3)]
        + [_port(n, 'analog') for n in ('trial_out', 'held')]
        + [_port(n, 'digital') for n in ('sample', 'cmp', *[f'trial{i}' for i in range(4)])],
        children=adc_children,
    )
    return {'dac': dac, 'reference': ref, 'adc': adc}


def mcu_composition(macros, *, root, std_cell_library='gf180mcu_as_sc_mcu7t3v3', pdk_extension=None):
    from mg.mcu8 import system_ports

    ports = [
        _port('avdd', 'power'),
        _port('dvdd', 'power'),
        _port('vss', 'ground'),
        _port('ain', 'analog', 'input'),
        _port('dac_out', 'analog', 'output'),
        _port('vref', 'analog', 'output'),
    ]
    ports += [_port(n, 'digital', 'input') for n in ('clk', 'rst_n', *[f'gpio_in{i}' for i in range(8)])]
    ports += [
        _port(n, 'digital', 'output')
        for n in ('halted', 'fault', *[f'gpio_out{i}' for i in range(8)], *[f'gpio_oe{i}' for i in range(8)])
    ]
    nets = [
        _port(n, 'digital')
        for n in (
            'adc_start',
            'adc_busy',
            'adc_done',
            'adc_ready',
            *[f'adc_data{i}' for i in range(4)],
            *[f'dac_data{i}' for i in range(4)],
        )
    ]
    adc = dict(
        avdd='avdd',
        dvdd='dvdd',
        vss='vss',
        ain='ain',
        vref='vref',
        clk='clk',
        rst_n='rst_n',
        start='adc_start',
        busy='adc_busy',
        done='adc_done',
        ready='adc_ready',
        **{f'data{i}': f'adc_data{i}' for i in range(4)},
    )
    dac = dict(
        avdd='avdd', vss='vss', vref='vref', out='dac_out', **{f'code{i}': f'dac_data{i}' for i in range(4)}
    )
    sources = [f'projects/ams_mcu8/rtl/{n}.sv' for n in ('cpu8', 'mcu8', 'mcu8_rom', 'mcu8_firmware')]
    result = dict(
        schema='mg.composition/1',
        pdk='gf180mcuD',
        name='ams_mcu8',
        std_cell_library=std_cell_library,
        clock={'port': 'clk', 'period_ns': 1000},
        die_area=[0, 0, 2800, 1200],
        macro_power_bridges=True,
        analog_routes={'vref': {'width_um': 2.0, 'spacing_um': 1.0}},
        ports=ports,
        nets=nets,
        children=[
            dict(instance='u_adc', manifest=macros['adc'], connections=adc),
            dict(instance='u_dac', manifest=macros['dac'], connections=dac),
            dict(
                instance='u_reference',
                manifest=macros['reference'],
                connections=dict(avdd='avdd', vss='vss', vref='vref'),
            ),
            dict(
                instance='u_mcu',
                rtl=dict(module='mcu8_firmware', ports=system_ports(), sources=sources),
                connections={p['name']: p['name'] for p in system_ports()},
            ),
        ],
    )
    # Child single-domain AVDD grids must match the secondary AVDD phase of
    # the parent DVDD/AVDD grid. Unaligned M4 extensions can short supplies.
    from mg.pdn_bridge import phase_aligned_location

    cursor = 20.0
    for child in result['children']:
        if 'manifest' not in child:
            continue
        data = json.loads(_artifact_path(child['manifest'], repository=root).read_text())
        bounds = data['interface']['bounds']
        width = bounds[2] - bounds[0]
        phase = 0.0 if child['instance'] == 'u_adc' else 2 * (1.6 + 1.7)
        # Reserve bottom rows for clock roots and I/O buffers outside row-cut halos.
        location = phase_aligned_location([cursor, 48.0], phase=phase)
        child['placement'] = dict(location=location, orientation='N')
        cursor = location[0] + width + 20.0
    if cursor > result['die_area'][2]:
        raise ValueError('phase-aligned macros exceed MCU outline')
    if pdk_extension:
        result['pdk_extension'] = pdk_extension
    return result


def _qualifier(root):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        'ams_macro_qualification', root / 'scripts/qualify_macro_integration.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _qualified_leaf_inputs(config, root):
    """Revalidate explicitly selected bundles and bind each original DUT."""
    from mg.composition import digest

    manifests = config.get('leaf_manifests', {})
    if set(manifests) != set(config['leaves']):
        raise ValueError('leaf_manifests must name all six project leaves')
    qualifier = _qualifier(root)
    checks = {}
    for name, source in config['leaves'].items():
        path = _artifact_path(manifests[name], repository=root)
        data = json.loads(path.read_text())
        if data.get('cell') != name or data.get('pdk') != 'gf180mcuD':
            raise ValueError('leaf manifest cell/technology mismatch')
        dut = _artifact_view(path, data['files']['dut_spice'])
        if dut.read_text().strip() != local_path(root, source).read_text().strip():
            raise ValueError('qualified leaf source differs: ' + name)
        check = qualifier.revalidate_manifest(path)
        if check['status'] != 'PASS':
            raise ValueError('leaf bundle revalidation failed: ' + name)
        checks[name] = dict(manifest=manifests[name], manifest_sha256=digest(path), validation=check)
    return dict(manifests), checks


def _harden_project_composition(config, root, outdir):
    import subprocess
    import sys

    outdir.mkdir(parents=True, exist_ok=True)
    source = outdir / 'input-composition.json'
    source.write_text(json.dumps(config, indent=2) + '\n')
    command = [
        sys.executable,
        str(root / 'scripts/qualify_macro_integration.py'),
        '--composition',
        str(source),
        '--outdir',
        str(outdir / 'flow'),
        '--timeout',
        '7200',
    ]
    process = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=14520)
    (outdir / 'runner.log').write_text(process.stdout + process.stderr)
    report = outdir / 'flow/qualification.json'
    if not report.is_file():
        return dict(
            status='FAIL',
            error='macro hardening produced no qualification report',
            returncode=process.returncode,
        )
    result = json.loads(report.read_text())
    if process.returncode and result.get('status') == 'PASS':
        result.update(status='FAIL', error='runner failed despite PASS report')
    return result


def extracted_inputs_from_leaves(qualification, *, root):
    """Carry fresh, successful extraction artifacts into the next run stage."""
    from mg.composition import digest
    from mg.pex import extraction_inventory

    root = Path(root).resolve()
    inputs = {}
    if qualification.get('status') != 'PASS':
        raise ValueError('successful leaf qualification required')
    for item in qualification['leaves']:
        rc = item.get('full_rc', {})
        if (
            item.get('status') != 'PASS'
            or rc.get('returncode') != 0
            or not rc.get('inventory', {}).get('has_interconnect_rc')
        ):
            raise ValueError('successful full-RC extraction required for ' + item['leaf'])
        path = _artifact_path(rc['pex_path'], repository=root)
        if not extraction_inventory(path.read_text())['has_interconnect_rc']:
            raise ValueError('delivered distributed RC missing')
        manifest = _artifact_path(item['manifest'], repository=root)
        data = json.loads(manifest.read_text())
        gds = _artifact_view(manifest, data['files']['gds'])
        if digest(gds) != data['hashes']['gds']:
            raise ValueError('extracted leaf GDS source hash changed')
        inputs[item['leaf']] = dict(
            path=_display_path(path, root),
            sha256=digest(path),
            gds_sha256=digest(gds),
            manifest=item['manifest'],
        )
    return inputs


def run_project(config, *, root, outdir=None, stage='all'):
    """Execute selected gates; never promote missing timing/system tests to PASS.

    Explicit input bundles can be revalidated for expensive-stage resumption.
    Electrical checks include schematic and optionally declared extracted leaves.
    """
    if stage not in ('leaves', 'electrical', 'compose', 'mcu', 'firmware', 'all'):
        raise ValueError('unknown AMS stage')
    check_project(config, root=root)
    root = Path(root).resolve()
    outdir = (
        new_run_directory('ams', 'project')
        if outdir is None
        else _output_destination(outdir, repository=root)
    )
    outdir.mkdir(parents=True, exist_ok=True)
    result = dict(
        schema='mg.ams-result/1',
        status='PARTIAL',
        summary='AMS qualification in progress',
        issues=[],
        stages={
            k: 'NOT RUN'
            for k in ('leaves', 'electrical', 'compositions', 'mcu', 'firmware', 'timing', 'extracted_system')
        },
    )
    manifests = {}
    macros = {}
    extracted_entries = dict(config.get('extracted_leaves', {}))

    def save():
        result['status'] = 'FAIL' if any(v == 'FAIL' for v in result['stages'].values()) else 'PARTIAL'
        result['summary'] = 'AMS gates: ' + ', '.join(f'{k}={v}' for k, v in result['stages'].items())
        (outdir / 'ams.json').write_text(json.dumps(result, indent=2) + '\n')

    save()
    if stage in ('leaves', 'all') and not config.get('leaf_manifests'):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            'ams_leaf_qualification', root / 'scripts/qualify_ams_leaves.py'
        )
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        r = script.qualify(list(config['leaves']), str(outdir / 'leaves'))
        result['stages']['leaves'] = r['status']
        result['leaf_results'] = r
        if r['status'] == 'PASS' and not extracted_entries:
            extracted_entries = extracted_inputs_from_leaves(r, root=root)
            result['extracted_inputs'] = extracted_entries
        manifests = {item['leaf']: item['manifest'] for item in r['leaves'] if item.get('status') == 'PASS'}
        save()
    elif config.get('leaf_manifests') and stage in ('leaves', 'compose', 'all'):
        try:
            manifests, checks = _qualified_leaf_inputs(config, root)
            result['leaf_results'] = checks
            result['stages']['leaves'] = 'PASS'
        except (ValueError, KeyError, FileNotFoundError) as exc:
            result['stages']['leaves'] = 'FAIL'
            result['issues'].append(str(exc))
        save()
    if stage in ('electrical', 'all'):
        from mg.ams_electrical import measure_loaded_dac, measure_reference_startup, measure_samplehold

        result['electrical'] = dict(adc_accuracy='NOT RUN', routed_system='NOT RUN')
        variants = {'source': None}
        if extracted_entries:
            from mg.composition import digest
            from mg.pex import extraction_inventory

            try:
                extracted = {}
                if set(extracted_entries) != set(config['leaves']):
                    raise ValueError('extracted_leaves must cover all six leaves')
                for name, item in extracted_entries.items():
                    path = _artifact_path(item['path'], repository=root)
                    if digest(path) != item['sha256']:
                        raise ValueError('extracted leaf hash mismatch: ' + name)
                    text = path.read_text()
                    if not extraction_inventory(text)['has_interconnect_rc']:
                        raise ValueError('distributed RC missing: ' + name)
                    extracted[name] = text
                variants['extracted_leaves'] = extracted
            except (ValueError, KeyError, FileNotFoundError) as exc:
                result['stages']['electrical'] = 'FAIL'
                result['issues'].append(str(exc))
        for scope, extracted in variants.items():
            checks = {}
            result['electrical'][scope] = checks
            for name, measure in [
                ('loaded_dac', measure_loaded_dac),
                ('startup', measure_reference_startup),
                ('samplehold', measure_samplehold),
            ]:
                try:
                    checks[name] = measure(outdir / 'electrical' / scope / name, extracted=extracted)
                except Exception as exc:
                    checks[name] = dict(status='FAIL', error=str(exc))
                save()
        if result['stages']['electrical'] != 'FAIL':
            result['stages']['electrical'] = (
                'FAIL'
                if any(
                    c['status'] != 'PASS' for scope in variants for c in result['electrical'][scope].values()
                )
                else 'PARTIAL'
            )
        save()
    if stage in ('compose', 'all'):
        if set(manifests) != set(config['leaves']):
            result['stages']['compositions'] = 'NOT AVAILABLE'
            result['issues'].append('composition requires qualified leaf_manifests for all six leaves')
        else:
            reports = {}
            result['composition_results'] = reports
            for name, cfg in compositions(manifests, root=root).items():
                cfg['std_cell_library'] = config.get('std_cell_library', 'gf180mcu_as_sc_mcu7t3v3')
                if config.get('pdk_extension'):
                    cfg['pdk_extension'] = config['pdk_extension']
                try:
                    reports[name] = _harden_project_composition(cfg, root, outdir / 'compositions' / name)
                    if reports[name].get('status') == 'PASS' and reports[name].get('macro_manifest'):
                        macros[name] = reports[name]['macro_manifest']
                except Exception as exc:
                    reports[name] = dict(status='FAIL', error=str(exc))
                save()
            result['stages']['compositions'] = 'PASS' if len(macros) == 3 else 'FAIL'
        save()
    if stage in ('mcu', 'all'):
        if not macros and config.get('macro_manifests'):
            from mg.composite_bundle import validate_composite_bundle

            try:
                if set(config['macro_manifests']) != {'adc', 'dac', 'reference'}:
                    raise ValueError('macro_manifests must name adc, dac, reference')
                for name, path in config['macro_manifests'].items():
                    check = validate_composite_bundle(_artifact_path(path, repository=root), root=root)
                    if check['status'] != 'PASS':
                        raise ValueError('composite revalidation failed: ' + name)
                    macros[name] = path
            except (ValueError, KeyError, FileNotFoundError) as exc:
                macros = {}
                result['issues'].append(str(exc))
        if len(macros) != 3:
            result['stages']['mcu'] = 'NOT AVAILABLE'
            result['issues'].append('MCU requires three qualified macro_manifests')
        else:
            cfg = mcu_composition(
                macros,
                root=root,
                std_cell_library=config.get('std_cell_library', 'gf180mcu_as_sc_mcu7t3v3'),
                pdk_extension=config.get('pdk_extension'),
            )
            try:
                result['mcu_result'] = _harden_project_composition(cfg, root, outdir / 'mcu')
                result['stages']['mcu'] = result['mcu_result']['status']
            except Exception as exc:
                result['stages']['mcu'] = 'FAIL'
                result['issues'].append(str(exc))
        save()
    if stage in ('firmware', 'all'):
        parent = result.get('mcu_result', {}).get('macro_manifest') or config.get('mcu_manifest')
        extension = config.get('pdk_extension')
        library = config.get('functional_library')
        if not library and extension:
            name = config.get('std_cell_library', 'gf180mcu_as_sc_mcu7t3v3')
            library = str(Path(extension) / 'libs.ref' / name / 'verilog' / (name + '.v'))
        if not parent or not library:
            result['stages']['firmware'] = 'NOT AVAILABLE'
            result['issues'].append(
                'firmware requires qualified mcu_manifest and functional_library or pdk_extension'
            )
        else:
            try:
                from mg.routed_mcu import qualify_mcu_bundle

                result['firmware'] = qualify_mcu_bundle(
                    _artifact_path(parent, repository=root),
                    _artifact_path(library, repository=root),
                    root=root,
                    outdir=outdir / 'firmware',
                )
                result['stages']['firmware'] = result['firmware']['status']
            except Exception as exc:
                result['stages']['firmware'] = 'FAIL'
                result['issues'].append(str(exc))
        save()
    return result
