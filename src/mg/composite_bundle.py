"""Reusable views for a physically qualified hierarchical hard macro."""

from __future__ import annotations
from mg.compat import schema_id
import json
import re
import shutil
from pathlib import Path
from mg.composition import digest
from mg.output_paths import (
    _artifact_path,
    _artifact_view,
    _output_destination,
    _contained_path,
    _component,
    _display_path,
)


def analog_policy_violations(schematic, policy, aliases=None):
    """Every violated declared analog/power edge, in policy order (empty means clean).

    No digital cell may be interposed on a declared analog/power edge: each
    policy connection (macro instance, pin, net) must map to the expected net
    in the logical top. This is the single implementation of the audit.
    """
    from mg.powered_spice import subcircuits

    definitions = subcircuits(schematic)
    top = definitions.get(policy['top'].lower())
    if top is None:
        return ['logical top missing']
    instances = {}
    for line in top['text'].splitlines():
        f = line.split()
        if f and f[0][:1].lower() == 'x':
            instances[f[0][1:]] = f
    found = []
    for c in policy['connections']:
        f = instances.get(c['instance'])
        d = definitions.get(c['model'].lower())
        if f is None or d is None or f[-1].lower() != c['model'].lower():
            found.append('missing/changed macro instance ' + c['instance'])
            continue
        if c['pin'] not in d['ports']:
            found.append(f'{c["instance"]}.{c["pin"]} is not a port of {c["model"]}')
            continue
        actual = f[d['ports'].index(c['pin']) + 1]
        expected = (aliases or {}).get(c['net'], c['net'])
        if actual != expected:
            found.append(
                f'{c["instance"]}.{c["pin"]} expected {expected}, got {actual}; buffered/renamed path forbidden'
            )
    return found


def audit_analog_policy(schematic, policy, aliases=None):
    """Raise on the first violated analog/power edge (see analog_policy_violations)."""
    found = analog_policy_violations(schematic, policy, aliases)
    if found:
        raise ValueError('analog/power connectivity: ' + found[0])
    return {'status': 'PASS', 'checked_edges': len(policy['connections'])}


def composition_policy(checked, name):
    """The declared analog/power edges of a validated composition, per macro pin."""
    macros = {m.instance_name for m in checked['modules']}
    return {
        'top': name,
        'connections': [
            dict(instance=c['instance'], model=c['cell'], pin=p, net=c['connections'][p])
            for c in checked['children']
            if c['instance'] in macros
            for p, spec in c['ports'].items()
            if spec['kind'] in ('analog', 'power', 'ground')
        ],
    }


def _outcome(violations, edges, source):
    return dict(
        status='FAIL' if violations else 'PASS', checked_edges=edges, violations=violations, source=source
    )


def audit_composition(config, *, root, verilog=None, output_root=None):
    """Audit a composition's logical top before any LibreLane run.

    With no `verilog`, the top is the RTL that `prepare_composition` writes for
    this composition (a scratch copy is discarded). A supplied connected Verilog
    top, for example an edited or previously synthesized one, is audited instead.
    Macro schematics come from the child manifests; digital RTL children are
    port-only stubs. The check is the one the bundle publisher runs.
    """
    import tempfile
    from mg.composition import prepare_composition, validate_composition
    from mg.powered_spice import verilog_to_spice

    root = Path(root).resolve()
    checked = validate_composition(config, root=root, output_root=output_root)
    name = checked['config']['name']
    if verilog is None:
        with tempfile.TemporaryDirectory(prefix='mg-audit-') as scratch:
            prepared = prepare_composition(
                config, root=root, outdir=Path(scratch) / 'prepare', output_root=output_root
            )
            verilog = Path(prepared['rtl']).read_text()
        source = 'prepared RTL'
    else:
        source = 'supplied logical top'
    libraries = []
    seen = set()
    for child in checked['config']['children']:
        if 'manifest' not in child:
            continue
        path = _artifact_path(child['manifest'], repository=root, authorized_root=output_root)
        data = json.loads(path.read_text())
        if data['cell'] in seen:
            continue
        seen.add(data['cell'])
        libraries.append(_artifact_view(path, data['files']['sch_spice']).read_text())
    macros = {m.instance_name for m in checked['modules']}
    for c in checked['children']:
        if c['instance'] not in macros and c['cell'] not in seen:
            seen.add(c['cell'])
            libraries.append(f'.subckt {c["cell"]} ' + ' '.join(c['ports']) + '\n.ends\n')
    # Synthesis attributes such as (* keep *) are not structural content.
    schematic, origin = verilog_to_spice(re.sub(r'\(\*.*?\*\)', '', verilog, flags=re.S), libraries, top=name)
    policy = composition_policy(checked, name)
    return _outcome(
        analog_policy_violations(schematic, policy, origin.get('node_aliases')),
        len(policy['connections']),
        source,
    )


def _bundle_audit_inputs(path, data):
    return (
        (_artifact_view(path, data['files']['sch_spice'])).read_text(),
        json.loads(_artifact_view(path, data['files']['analog_policy']).read_text()),
        data.get('logical_export', {}).get('node_aliases'),
    )


def audit_bundle(manifest, *, root, output_root=None):
    """Audit a published composite bundle's recorded policy against its schematic.

    Policy only: hashes, geometry and physical evidence stay with
    validate_composite_bundle.
    """
    path = _artifact_path(manifest, repository=Path(root).resolve(), authorized_root=output_root)
    schematic, policy, aliases = _bundle_audit_inputs(path, json.loads(path.read_text()))
    return _outcome(
        analog_policy_violations(schematic, policy, aliases), len(policy['connections']), 'bundle'
    )


def _pdk_kwargs(pdk):
    """`pdk=` only for a PDK other than the GF180 default (keeps the historical call shape of the GF180 path)."""
    return {} if pdk == 'gf180mcuD' else {'pdk': pdk}


def lef_glayer(pdk):
    """LEF layer name -> gLayout metal name (None for a name that is no metal): `Metal4` -> met4 on GF180, `met4` -> met5 on sky130A.

    GF180 resolves without a profile (its LEF names are Metal<N>, the glayer number is the metal number); the profile
    test `test_gf180_lef_naming_matches_the_profile` keeps both in step."""
    if pdk == 'gf180mcuD':
        return lambda name: 'met' + name[5:] if re.fullmatch(r'Metal[1-5]', name) else None
    from mg.pdk_profile import by_name

    profile = by_name(pdk)
    # A metal gLayout cannot draw (sky130A physical met5, the PDN strap layer) still appears in a hardened LEF. It gets
    # the profile's own pseudo glayer name instead of silently inheriting the previous LAYER statement's name.
    extra = {
        lef: v['glayer']
        for lef, v in profile.integration.get('pdn_layers', {}).get('unmapped_metals', {}).items()
    }
    return lambda name: profile.glayer_for_lef(name) or extra.get(name)


def lef_interface(text, pdk='gf180mcuD'):
    """Abstract pin interface of a LEF; layer names become gLayout metal names (`Metal4` -> met4 on GF180, `met4` -> met5 on sky130A)."""
    glayer = lef_glayer(pdk)
    size = re.search(r'\bSIZE\s+([\d.eE+-]+)\s+BY\s+([\d.eE+-]+)', text)
    if not size:
        raise ValueError('LEF SIZE missing')
    pins = []
    for m in re.finditer(r'\bPIN\s+(\S+)(?=\s)(.*?)\bEND\s+\1(?=\s|$)', text, re.S):
        name, body = m[1], m[2]
        direction = re.search(r'\bDIRECTION\s+(\w+)', body)
        use = re.search(r'\bUSE\s+(\w+)', body)
        if direction is None:
            raise ValueError('LEF pin direction missing')
        kind = {'POWER': 'power', 'GROUND': 'ground'}.get(use[1] if use else '', 'digital')
        shapes = []
        layer = None
        for s in re.finditer(r'\bLAYER\s+(\S+)\s*;|\bRECT\s+([^;]+);|\bPOLYGON\s+([^;]+);', body):
            if s[1]:
                layer = glayer(s[1]) or layer
                continue
            if layer is None:
                raise ValueError('LEF shape has no routing layer')
            values = [float(v) for v in (s[2] or s[3]).split()]
            shapes.append(
                dict(
                    layer=layer,
                    **(
                        {'rect': values}
                        if s[2]
                        else {'polygon': list(map(list, zip(values[::2], values[1::2])))}
                    ),
                )
            )
        if not shapes:
            raise ValueError('LEF pin has no physical shapes')
        pins.append(dict(name=name, direction=direction[1].lower(), kind=kind, shapes=shapes))
    return dict(schema='mg.composite-interface/1', bounds=[0, 0, float(size[1]), float(size[2])], pins=pins)


def check_interface_geometry(gds, cell_name, interface, layers=None, pdk='gf180mcuD'):
    """Verify every abstract access shape against exact flattened GDS metal.

    Coverage proves geometry only; electrical connectivity remains an LVS gate.
    """
    import gdstk

    if layers is None:
        from mg.outputs import _metal_layers

        metals = _metal_layers({'pdk': pdk})
        if pdk == 'gf180mcuD':
            layers = {**metals, **{f'Metal{i}': metals[f'met{i}'] for i in range(1, 6)}}
        else:
            from mg.pdk_profile import by_name

            # The interface already carries gLayout metal names (lef_interface converts `met3` -> met4 on sky130A).
            # LEF-keyed aliases must NOT be added: on sky130A the physical names collide with the shifted glayer
            # names (LEF met3 is glayer met4), so an alias would silently look a pin up on the wrong GDS layer.
            layers = dict(metals)
            layers.update(
                {
                    v['glayer']: tuple(v['gds'])
                    for v in by_name(pdk)
                    .integration.get('pdn_layers', {})
                    .get('unmapped_metals', {})
                    .values()
                }
            )
    library = gdstk.read_gds(str(gds))
    cell = next((c for c in library.cells if c.name == cell_name), None)
    if cell is None:
        raise ValueError('composite cell absent from GDS')
    outline = gdstk.rectangle(interface['bounds'][:2], interface['bounds'][2:])
    by_layer = {}
    accesses = {}
    count = 0
    for pin in interface['pins']:
        for access in pin['shapes']:
            layer = access['layer']
            if layer not in layers:
                raise ValueError(f'unknown routing layer {layer}')
            if layer not in by_layer:
                spec = layers[layer]
                by_layer[layer] = cell.get_polygons(layer=spec[0], datatype=spec[1])
            shape = (
                gdstk.rectangle(access['rect'][:2], access['rect'][2:])
                if 'rect' in access
                else gdstk.Polygon(access['polygon'])
            )
            accesses.setdefault(layer, []).append((pin['name'], shape))
            count += 1
    for layer, entries in accesses.items():
        shapes = [shape for _, shape in entries]
        outside = gdstk.boolean(shapes, [outline], 'not', precision=0.001)
        uncovered = gdstk.boolean(shapes, by_layer[layer], 'not', precision=0.001)
        # Union coverage is equivalent to individual coverage, but scans the
        # full chip only once per layer. Locate a pin only on the failure path.
        for bad, message in (
            (outside, 'outside macro outline'),
            (uncovered, 'has uncovered GDS access geometry'),
        ):
            if not bad:
                continue
            if message.startswith('has uncovered') and sum(p.area() for p in bad) <= 1e-6:
                continue
            for name, shape in entries:
                part = gdstk.boolean([shape], bad, 'and', precision=0.001)
                if part and (message.startswith('outside') or sum(p.area() for p in part) > 1e-6):
                    raise ValueError(f'pin {name} {message}')
    return dict(status='PASS', shapes_checked=count, scope='exact GDS metal coverage')


def _physical_evidence(report):
    if report.get('status') != 'PASS':
        raise ValueError('physical qualification must PASS before publishing')
    metrics = report.get('evidence', {}).get('metrics', {})
    required = (
        'route__drc_errors',
        'magic__drc_error__count',
        'design__lvs_error__count',
        'design__xor_difference__count',
    )
    engines = report.get('dual_drc', {}).get('metrics', {}).get('engines', {})
    if (
        any(metrics.get(k) != 0 for k in required)
        or any(engines.get(e, {}).get('violations') != 0 for e in ('magic', 'klayout'))
        or not report.get('source_validation')
        or any(c.get('status') != 'PASS' for c in report['source_validation'])
    ):
        raise ValueError('required final physical evidence is incomplete')


def physical_ports(ports):
    """LEF and powered SPICE carry one pin per bit of a Verilog vector."""
    result = {}
    for port in ports:
        name = port["name"]
        width = port.get("width", 1)
        if type(width) is not int or not 1 <= width <= 256:
            raise ValueError("invalid port width")
        for bit in range(width):
            key = name if width == 1 else f"{name}[{bit}]"
            if key in result:
                raise ValueError("duplicate physical pin")
            result[key] = port
    return result


def logical_schematic(name, pnl, library, lib_path, libraries):
    """Resolve cell directions and well aliases for a routed powered netlist."""
    from mg.powered_spice import verilog_to_spice

    aliases = (
        {library + '__endcap': {'VNW': 'VDD', 'VPW': 'VSS'}} if library == 'gf180mcu_fd_sc_mcu7t5v0' else {}
    )
    std_lef = lib_path.parent.parent / 'lef' / f'{library}.lef'
    directions = {}
    for block in re.finditer(r'\bMACRO\s+(\S+)(.*?)\bEND\s+\1\b', std_lef.read_text(), re.S):
        directions[block[1]] = {}
        for pin in re.finditer(r'\bPIN\s+(\S+)(?=\s)(.*?)\bEND\s+\1(?=\s|$)', block[2], re.S):
            direction = re.search(r'\bDIRECTION\s+(\w+)', pin[2])
            if direction:
                directions[block[1]][pin[1]] = direction[1].lower()
    return verilog_to_spice(
        pnl.read_text(), libraries, top=name, pin_defaults=aliases, port_directions=directions
    )


def publish_composite(config, report, *, root, outdir, output_root=None):
    _physical_evidence(report)
    from mg.pdk_profile import load
    from mg.outputs import write_verilog, PortSpec

    root = Path(root).resolve()
    outdir = _output_destination(outdir, repository=root)
    run = _artifact_path(report['case']['config'], repository=root, authorized_root=output_root).parent
    name = config['name']
    # Read only explicit run tags; an older successful run cannot fill gaps.
    finals = [_contained_path(run, run / 'runs' / _component(tag) / 'final') for tag in report['run_tags']]

    def view(folder, suffix, *, required=True):
        choices = [
            _contained_path(run, p) for f in finals for p in (f / folder).rglob('*' + suffix) if p.is_file()
        ]
        if not choices:
            if required:
                raise ValueError('qualified run lacks ' + folder + ' view')
            return None
        return choices[-1]

    gds = _artifact_path(report['final_gds']['path'], repository=root, authorized_root=output_root)
    if digest(gds) != report['final_gds']['sha256']:
        raise ValueError('final GDS hash differs from physical evidence')
    lef = view('lef', '.lef')
    pnl = view('pnl', '.v')
    nl = view('nl', '.v')
    spef = view('spef', '.spef')
    # Select nominal RC, never opportunistically mix min/max corners.
    nom = [_contained_path(run, p) for f in finals for p in (f / 'spef/nom').glob('*.spef')]
    if not nom:
        raise ValueError('nominal routed SPEF missing')
    spef = nom[-1]
    pdk = config.get('pdk', 'gf180mcuD')
    interface = lef_interface(lef.read_text(), pdk)
    check_interface_geometry(gds, name, interface, **_pdk_kwargs(pdk))
    requested = physical_ports(config['ports'])
    if set(requested) != {p['name'] for p in interface['pins']}:
        raise ValueError('LEF and composition pin names differ')
    for pin in interface['pins']:
        p = requested[pin['name']]
        if pin['direction'] != p['direction'] or (
            p['kind'] in ('power', 'ground') and pin['kind'] != p['kind']
        ):
            raise ValueError('LEF direction/supply role differs from composition')
        pin['kind'] = p['kind']
    ll = json.loads((run / 'config.json').read_text())
    library = ll['STD_CELL_LIBRARY']
    lib_path = load(pdk).path() / f'libs.ref/{library}/spice/{library}.spice'
    if not lib_path.is_file() and config.get('pdk_extension'):
        lib_path = _artifact_path(
            Path(config['pdk_extension']) / f'libs.ref/{library}/spice/{library}.spice',
            repository=root,
            authorized_root=output_root,
        )
    libraries = [lib_path.read_text()]
    seen = set()
    sources = []
    for c in config['children']:
        if 'manifest' not in c:
            continue
        path = _artifact_path(c['manifest'], repository=root, authorized_root=output_root)
        data = json.loads(path.read_text())
        snapshots = [
            r['sha256']
            for r in report['case'].get('sources', [])
            if r.get('manifest') == _display_path(path, root)
        ]
        if not snapshots or any(h != digest(path) for h in snapshots):
            raise ValueError('child manifest changed after qualification started')
        if data['cell'] not in seen:
            schematic = _artifact_view(path, data['files']['sch_spice'])
            libraries.append(schematic.read_text())
            seen.add(data['cell'])
            sources.append(dict(manifest=_display_path(path, root), sha256=digest(path)))
    schematic, origin = logical_schematic(name, pnl, library, lib_path, libraries)
    from mg.composition import validate_composition

    checked = validate_composition(config, root=root, output_root=output_root)
    policy = composition_policy(checked, name)
    policy['result'] = audit_analog_policy(schematic, policy, origin.get('node_aliases'))
    if outdir.exists():
        raise ValueError('bundle destination already exists; preserve it and choose a new one')
    outdir.mkdir(parents=True)
    files = {}
    for key, path, extension in [
        ('gds', gds, '.gds'),
        ('lef', lef, '.lef'),
        ('pnl', pnl, '.pnl.v'),
        ('nl', nl, '.nl.v'),
        ('spef', spef, '.nom.spef'),
    ]:
        dest = outdir / (name + extension)
        shutil.copy2(path, dest)
        files[key] = dest.name
    from mg.macro_access import open_bottom_power_access

    abstract = outdir / files['lef']
    revised, access = open_bottom_power_access(
        gds, name, abstract.read_text(), **({} if pdk == 'gf180mcuD' else {'pdk': pdk})
    )
    abstract.write_text(revised)
    access_path = outdir / 'power_access.json'
    access_path.write_text(json.dumps(access, indent=2) + '\n')
    files['power_access'] = access_path.name
    sch = outdir / (name + '.spice')
    sch.write_text(schematic)
    files['sch_spice'] = sch.name
    intent = outdir / 'analog_policy.json'
    intent.write_text(json.dumps(policy, indent=2) + '\n')
    files['analog_policy'] = intent.name
    if set(origin["ports"]) != set(requested) or len(origin["ports"]) != len(requested):
        raise ValueError("powered netlist and composition bit names differ")
    specs = {
        p['name']: PortSpec(
            p['name'], p['kind'] if p['kind'] in ('power', 'ground') else p['direction'], p.get('width', 1)
        )
        for p in config['ports']
    }
    order = list(dict.fromkeys(requested[bit]["name"] for bit in origin["ports"]))
    files['verilog'] = Path(write_verilog(name, [specs[p] for p in order], str(outdir))).name
    evidence = outdir / 'qualification.json'
    evidence.write_text(json.dumps(report, indent=2) + '\n')
    files['qualification'] = evidence.name
    model = view('lib', '.lib', required=False)
    if model:
        dest = outdir / (name + '.lib')
        shutil.copy2(model, dest)
        files['lib'] = dest.name
    from mg.ip_package import installed_pdk

    metadata = dict(
        schema='mg.views/2',
        kind='composite',
        cell=name,
        pdk=pdk,
        interface=interface,
        pdk_build=installed_pdk(pdk),
        ports=[
            dict(
                name=n,
                direction=specs[n].direction,
                **({'width': specs[n].width} if specs[n].width > 1 else {}),
            )
            for n in order
        ],
        files=files,
        hashes={k: digest(outdir / v) for k, v in files.items()},
        children=sources,
        validation={
            'status': 'PASS',
            'scope': 'hierarchical physical qualification; independently checked children',
        },
        timing={'status': 'NOT RUN', 'characterized': False},
        extracted_function={'status': 'NOT RUN'},
        logical_export=origin,
        std_cell_library=library,
        std_cell_spice_sha256=digest(lib_path),
        provenance={'verified_gds_sha256': digest(gds), 'qualification_image': report['image']},
    )
    manifest = outdir / (name + '.views.json')
    manifest.write_text(json.dumps(metadata, indent=2) + '\n')
    return manifest


def check_child_sources(children, *, root, output_root=None, _seen=None, archive=None):
    """Bind a reusable parent to every recorded descendant and its view hashes."""
    root = Path(root).resolve()
    seen = set() if _seen is None else _seen
    for child in children:
        if archive is not None:
            from mg.ip_package import dependency_path

            path = _artifact_view(archive, dependency_path(archive, child).relative_to(archive.parent))
        else:
            path = _artifact_path(child['manifest'], repository=root, authorized_root=output_root)
        if digest(path) != child['sha256']:
            raise ValueError('child manifest hash differs from qualification source')
        if path in seen:
            raise ValueError('recursive child provenance')
        seen.add(path)
        data = json.loads(path.read_text())
        if {'gds', 'lef', 'verilog', 'sch_spice'} - data.get('files', {}).keys():
            raise ValueError('child required views missing')
        for key, relative in data['files'].items():
            if not relative:
                continue
            if Path(relative).is_absolute() or '..' in Path(relative).parts:
                raise ValueError('child view traversal forbidden')
            view = _artifact_view(path, relative)
            if digest(view) != data.get('hashes', {}).get(key):
                raise ValueError('child view hash mismatch: ' + key)
        check_child_sources(
            data.get('children', []),
            root=root,
            output_root=output_root,
            _seen=seen,
            archive=path if archive is not None else None,
        )
        seen.remove(path)


def validate_composite_bundle(manifest, *, root, output_root=None):
    root = Path(root).resolve()
    path = _artifact_path(manifest, repository=root, authorized_root=output_root)
    d = json.loads(path.read_text())
    issues = []
    for k, h in d.get('hashes', {}).items():
        try:
            p = _artifact_view(path, d['files'][k])
            if digest(p) != h:
                issues.append(k + ' view hash mismatch')
        except (ValueError, KeyError, OSError) as exc:
            issues.append(str(exc))
            continue
    for key in ('gds', 'lef', 'verilog', 'sch_spice', 'pnl', 'spef', 'qualification', 'analog_policy'):
        if key not in d.get('hashes', {}):
            issues.append('missing hashed ' + key)
    if not issues:
        try:
            check_child_sources(
                d.get('children', []),
                root=root,
                output_root=output_root,
                archive=path if schema_id(d.get('package_schema')) == 'mg.ip/2' else None,
            )
        except (ValueError, KeyError, FileNotFoundError) as exc:
            issues.append(str(exc))
        try:
            check_interface_geometry(
                path.parent / d['files']['gds'],
                d['cell'],
                lef_interface((path.parent / d['files']['lef']).read_text(), d.get('pdk', 'gf180mcuD')),
                **_pdk_kwargs(d.get('pdk', 'gf180mcuD')),
            )
        except ValueError as exc:
            issues.append(str(exc))
        try:
            evidence = json.loads((path.parent / d['files']['qualification']).read_text())
            _physical_evidence(evidence)
            snapshots = {
                (r['manifest'], r['sha256'])
                for r in evidence.get('case', {}).get('sources', [])
                if 'manifest' in r
            }
            children = {(r['manifest'], r['sha256']) for r in d.get('children', [])}
            if snapshots != children:
                raise ValueError('child provenance differs from archived qualification sources')
            actual = d['hashes']['gds']
            if (
                evidence.get('final_gds', {}).get('sha256') != actual
                or d.get('provenance', {}).get('verified_gds_sha256') != actual
            ):
                raise ValueError('current GDS differs from archived physical evidence')
        except ValueError as exc:
            issues.append(str(exc))
        try:
            audit_analog_policy(*_bundle_audit_inputs(path, d))
        except ValueError as exc:
            issues.append(str(exc))
    from mg.composition import integration_pdks

    if d.get('kind') != 'composite' or d.get('pdk') not in integration_pdks():
        issues.append('unsupported composite technology/kind')
    status = 'FAIL' if issues else 'PASS'
    return dict(
        status=status,
        interface={'status': status, 'issues': issues},
        physical={'status': status},
        timing=d.get('timing', {'status': 'NOT RUN'}),
        integration={'status': 'NOT RUN'},
        issues=issues,
    )
