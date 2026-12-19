"""Stitch analog leaf terminals through the actual routed composite SPEF."""

import json
from pathlib import Path
from mg.composition import local_path, digest
from mg.powered_spice import subcircuits
from mg.spef import parse_spef, emit_network


def stitch_passive_composite(manifest, *, root):
    """Rewire DAC/reference leaf ports using exact hashed signal RC.

    Digital/antenna loads and switched aggressors require a separate model;
    encountering them fails rather than yielding an incomplete ADC model.
    Supply routing remains ideal at the composite boundary.
    """
    root = Path(root).resolve()
    manifest = Path(manifest).resolve()
    if not manifest.is_relative_to(root):
        raise ValueError('manifest outside worktree')
    manifest = local_path(root, manifest.relative_to(root))
    data = json.loads(manifest.read_text())
    if data.get('kind') != 'composite' or data.get('pdk') != 'gf180mcuD':
        raise ValueError('expected GF180 composite')
    files = {}
    for kind in ('spef', 'sch_spice'):
        path = local_path(root, (manifest.parent / data['files'][kind]).relative_to(root))
        if digest(path) != data['hashes'][kind]:
            raise ValueError('composite source hash mismatch: ' + kind)
        files[kind] = path
    network = parse_spef(files['spef'].read_text())
    if network['design'] != data['cell']:
        raise ValueError('SPEF design differs from composite')
    definitions = subcircuits(files['sch_spice'].read_text())
    top = definitions[data['cell'].lower()]
    devices = [
        line.split()
        for line in top['text'].splitlines()[1:-1]
        if line.strip() and not line.lstrip().startswith('*')
    ]
    supply_only = [
        r for r in devices if not r[0].startswith('Xu_') and set(r[1:-1]) <= set(('avdd', 'dvdd', 'vss'))
    ]
    if any(not r[0].startswith('Xu_') and not set(r[1:-1]) <= set(('avdd', 'dvdd', 'vss')) for r in devices):
        raise ValueError('composite has digital/device loads requiring explicit models')
    devices = [r for r in devices if r[0].startswith('Xu_')]
    expected = {}
    for row in devices:
        if row[-1].lower() not in definitions:
            raise ValueError('missing child schematic definition')
        ports = definitions[row[-1].lower()]['ports']
        if len(ports) != len(row[1:-1]):
            raise ValueError('child terminal count mismatch')
        expected.update(
            {
                row[0][1:] + ':' + pin: net
                for pin, net in zip(ports, row[1:-1])
                if net not in ('avdd', 'dvdd', 'vss')
            }
        )
    selected = [n for n, v in network['nets'].items() if any(c['node'] in expected for c in v['connections'])]
    bindings = {p: p for p in top['ports'] if p in network['nets']}
    lines, nodes = emit_network(network, selected, bindings)
    if not expected.keys() <= nodes.keys():
        raise ValueError('missing routed analog terminal')
    unknown = [
        c['node']
        for n in selected
        for c in network['nets'][n]['connections']
        if c['kind'] == 'I' and c['node'] not in expected
    ]
    if unknown:
        raise ValueError('unmodeled digital receiver/antenna load: ' + ', '.join(unknown[:3]))
    model = data['cell'] + '_routed'
    rows = ['.subckt ' + model + ' ' + ' '.join(top['ports'])]
    for row in devices:
        ports = definitions[row[-1].lower()]['ports']
        actual = row[1:-1]
        rows.append(
            row[0]
            + ' '
            + ' '.join(
                nodes[row[0][1:] + ':' + p] if net not in ('avdd', 'dvdd', 'vss') else net
                for p, net in zip(ports, actual)
            )
            + ' '
            + row[-1]
        )
    rows += lines + ['.ends ' + model]
    report = dict(
        scope='composite signal routing RC; ideal boundary supplies',
        status='NOT RUN',
        cell=model,
        source_manifest=str(manifest.relative_to(root)),
        source_hashes={k: digest(p) for k, p in files.items()},
        selected_nets=selected,
        node_map=nodes,
        omitted_supply_only_instances=len(supply_only),
        limitations=['supply-only filler/decap loads omitted under ideal supply assumption'],
        resistors=sum(row.startswith('R') for row in lines),
        capacitors=sum(row.startswith('C') for row in lines),
        ports=top['ports'],
    )
    return '\n'.join(rows) + '\n', report


def routed_dac_reference_system(manifests, extracted, *, root):
    """Both DACs and reference with their routed RC and real analog leaf models.

    ADC hold/comparator internal connections remain ideal until the coupled ADC
    network is supplied. This model does not include the parent MCU VREF tree.
    """
    from mg.ams_cosim import analog_netlist

    text = analog_netlist(extracted)
    reports = {}
    decks = []
    for kind, instances in [('dac', ('XD', 'XU')), ('reference', ('XV',))]:
        deck, report = stitch_passive_composite(manifests[kind], root=root)
        reports[kind] = report
        decks.append(deck)
        for instance in instances:
            line = next(row for row in text.splitlines() if row.startswith(instance + ' '))
            if kind == 'dac':
                trial = instance == 'XD'
                wires = {
                    'avdd': 'vdd',
                    'vss': 'vss',
                    'vref': 'vref',
                    'out': 'trial' if trial else 'udac',
                    **{f'code{i}': f'{"t" if trial else "u"}{i}' for i in range(4)},
                }
            else:
                wires = {'avdd': 'vdd', 'vss': 'vss', 'vref': 'vref'}
            text = text.replace(
                line, instance + ' ' + ' '.join(wires[p] for p in report['ports']) + ' ' + report['cell']
            )
    text += '\n'.join(decks)
    return text, dict(
        status='NOT RUN',
        scope='leaf devices/RC + internal DAC/reference routing RC',
        composites=reports,
        limitations=[
            'ideal supply distribution',
            'ADC internal signal RC/digital loads excluded',
            'parent MCU reference distribution excluded',
        ],
    )
