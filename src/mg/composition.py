"""Typed analog/digital macro composition (GF180MCU D and sky130A); never places transistors.

Preparation emits RTL and a LibreLane recipe. Its result is deliberately NOT
RUN: source hashes and a connection graph are not physical qualification.
"""

from __future__ import annotations

from mg.compat import schema_id
import contextlib
import copy
import hashlib
import json
import math
import re
from pathlib import Path

from mg import pdk_profile, pdn_bridge
from mg.integrate import Module, write_librelane_config
from mg.macro import validate_identifier

KINDS = {'analog', 'digital', 'power', 'ground'}
DEFAULT_PDK = 'gf180mcuD'


def integration_pdks():
    """Canonical names of the PDK profiles that declare a LibreLane `integration` block."""
    return [p.name for p in pdk_profile.all_profiles() if p.integration.get('librelane')]


def integration_profile(pdk):
    """The profile of a composition's PDK; only canonical names with an integration block are accepted."""
    if pdk not in integration_pdks():
        raise ValueError(f'composition pdk must be one of {", ".join(integration_pdks())}, not {pdk!r}')
    return pdk_profile.by_name(pdk)


def pdn_settings(pdk):
    """pdn_bridge technology settings (layer names, contact/keep-out constants) of a PDK profile."""
    return pdn_bridge.settings_from_integration(integration_profile(pdk).integration)


@contextlib.contextmanager
def pdn_context(pdk):
    """Run the PDN geometry model with the layers and constants of `pdk`, restoring the previous ones afterwards."""
    with pdn_bridge.configured(pdn_settings(pdk)):
        yield


#: (width, height) um of the standard-cell site per library (profile `integration.librelane.site_um`);
#: a library absent here needs an explicit `core_area` in the composition for power prediction.
SITE_UM = {
    lib: tuple(site)
    for p in pdk_profile.all_profiles()
    for lib, site in p.integration.get('librelane', {}).get('site_um', {}).items()
}
#: GF180 PDN keys integrate.write_librelane_config sets for mg.views/2 macros
#: (a test compares these with the generated configuration).
VIEWS2_PDN = dict(PDN_VPITCH=12.0, PDN_HPITCH=12.0, PDN_VOFFSET=6.0, PDN_HOFFSET=6.0)


def views2_grid_keys(pdk):
    """PDN_* keys of the profile's views/2 recipe that shape the strap grid (pitch, offset, width, spacing, halo)."""
    return {
        k: v
        for k, v in integration_profile(pdk).integration['librelane']['views2_pdn'].items()
        if k.startswith('PDN_')
    }


def local_path(root, value, *, must_exist=True, generated_root=None):
    """Source paths stay relative; explicit generated roots permit absolute artifacts."""
    root = Path(root).resolve()
    p = Path(value)
    if p.is_absolute() and generated_root is not None:
        from mg.output_paths import _contained_path

        resolved = _contained_path(Path(generated_root), p)
        if must_exist and not resolved.is_file():
            raise ValueError(f'missing input file: {p}')
        return resolved
    if p.is_absolute() or '..' in p.parts:
        raise ValueError('path must be relative without parent traversal')
    if any(part.lower().startswith('.env') for part in p.parts):
        raise ValueError('secret paths are forbidden')
    resolved = (root / p).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError('path resolves outside worktree')
    if any(part.lower().startswith('.env') for part in resolved.relative_to(root).parts):
        raise ValueError('path resolves to a secret file')
    if must_exist and not resolved.is_file():
        raise ValueError(f'missing input file: {p}')
    return resolved


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _ports(items):
    out = {}
    for value in items:
        p = dict(value)
        name = validate_identifier(p['name'], 'port/net')
        if name in out:
            raise ValueError(f'duplicate port/net {name}')
        if p.get('kind') not in KINDS:
            raise ValueError(f'{name}: explicit signal kind required')
        p.setdefault('width', 1)
        if type(p['width']) is not int or not 1 <= p['width'] <= 256:
            raise ValueError(f'{name}: width must be integer in 1..256')
        if p['kind'] != 'digital' and p['width'] != 1:
            raise ValueError('only digital buses are supported')
        if p.get('direction', 'inout') not in ('input', 'output', 'inout'):
            raise ValueError(f'{name}: invalid direction')
        out[name] = p
    return out


def _net(value, nets):
    match = re.fullmatch(r'([A-Za-z_][A-Za-z0-9_$]*)(?:\[(\d+)\])?', value)
    if not match or match[1] not in nets:
        raise ValueError(f'unknown signal net {value}')
    p = dict(nets[match[1]])
    if match[2] is not None:
        if not 0 <= int(match[2]) < p['width']:
            raise ValueError(f'bus index out of range: {value}')
        p['width'] = 1
    return p


ORIENTATIONS = pdn_bridge.ORIENTATIONS


def oriented_rect(rect, width, height, orientation):
    """Map a macro-local rectangle [x0,y0,x1,y1] under a DEF orientation.

    The macro cell occupies [0,0,width,height] before placement. DEF/LEF
    semantics: S rotates 180 degrees, FN mirrors about the vertical axis and
    FS mirrors about the horizontal axis (x unchanged, y -> height - y).
    """
    return pdn_bridge.transform_rect(rect, width, height, orientation)


def power_nets(nets):
    """VDD nets in PDN order: every power net, dvdd first (as the LibreLane config)."""
    powers = [n for n, p in nets.items() if p['kind'] == 'power']
    if 'dvdd' in powers:
        powers.remove('dvdd')
        powers.insert(0, 'dvdd')
    return powers


#: composition `pdn` key -> LibreLane PDN_* variables (halo sets both halos).
PDN_KEYS = dict(
    hpitch='PDN_HPITCH',
    vpitch='PDN_VPITCH',
    hoffset='PDN_HOFFSET',
    voffset='PDN_VOFFSET',
    hwidth='PDN_HWIDTH',
    vwidth='PDN_VWIDTH',
    hspacing='PDN_HSPACING',
    vspacing='PDN_VSPACING',
    halo=('PDN_HORIZONTAL_HALO', 'PDN_VERTICAL_HALO'),
)


def pdn_overrides(config):
    """LibreLane PDN_* variables the composition's `pdn` key sets (validated; empty when absent)."""
    pdn = config.get('pdn')
    if pdn is None:
        return {}
    if not isinstance(pdn, dict) or set(pdn) - set(PDN_KEYS):
        raise ValueError(f'pdn accepts only {", ".join(sorted(PDN_KEYS))}')
    out = {}
    for key, value in pdn.items():
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or value < 0
            or (value == 0 and key != 'hoffset' and key != 'voffset' and key not in ('hspacing', 'vspacing'))
        ):
            raise ValueError(f'pdn {key} must be a finite number (positive; offsets and spacings may be 0)')
        for name in PDN_KEYS[key] if isinstance(PDN_KEYS[key], tuple) else (PDN_KEYS[key],):
            out[name] = float(value)
    return out


def pdn_core_area(config):
    """Core area LibreLane will floorplan for this composition (explicit or derived)."""
    if config.get('core_area') is not None:
        return list(config['core_area'])
    library = config.get(
        'std_cell_library', integration_profile(config.get('pdk', DEFAULT_PDK)).std_cell_library
    )
    if library not in SITE_UM:
        raise ValueError(
            f'core area of {library} is unknown; set core_area in the composition to predict the PDN'
        )
    return pdn_bridge.core_area(config.get('die_area', [0, 0, 1000, 1000]), SITE_UM[library])


def pdn_grid_for(config, nets, ll=None):
    """Top-level PDN grid the flow will generate, from the composition alone."""
    powers = power_nets(nets)
    keys = dict(
        views2_grid_keys(config.get('pdk', DEFAULT_PDK)), VDD_NETS=powers, GND_NETS=['vss'] * len(powers)
    )
    keys.update(pdn_overrides(config))
    keys.update({k: v for k, v in (ll or {}).items() if k.startswith('PDN_')})
    return pdn_bridge.PdnGrid.from_config(keys, pdn_core_area(config))


def _child_manifest(root, child, output_root=None, pdk=DEFAULT_PDK):
    from mg.output_paths import _artifact_path, _artifact_view

    path = _artifact_path(child['manifest'], repository=root, authorized_root=output_root)
    data = json.loads(path.read_text())
    if schema_id(data.get('schema')) != 'mg.views/2' or data.get('pdk') != pdk:
        raise ValueError(
            f'composition requires {pdk} mg.views/2 manifests, not {data.get("pdk")}'
            if pdk != DEFAULT_PDK
            else 'composition requires GF180MCU D mg.views/2 manifests'
        )
    files = {}
    for key, rel in data['files'].items():
        if not rel:
            continue
        # Resolve views within the same trusted source or generated boundary.
        if Path(rel).is_absolute() or '..' in Path(rel).parts:
            raise ValueError('manifest view traversal is forbidden')
        p = _artifact_view(path, rel)
        expected = data.get('hashes', {}).get(key)
        if expected is None or digest(p) != expected:
            raise ValueError(f'{child["instance"]}: {key} view hash mismatch/missing')
        files[key] = str(p)
    if {'gds', 'lef', 'verilog', 'sch_spice'} - files.keys():
        raise ValueError('macro needs GDS, LEF, Verilog and schematic SPICE')
    if 'pdk_build' in data:
        from mg.ip_package import require_compatible, installed_pdk

        require_compatible(data, installed_pdk(pdk))
    iface = {p['name']: p for p in data.get('interface', {}).get('pins', [])}
    ports = []
    overrides = child.get('pin_kinds', {})
    if set(overrides) - {p['name'] for p in data['ports']}:
        raise ValueError('pin kind override names unknown pin')
    for p in data['ports']:
        direction = p['direction']
        kind = (
            direction
            if direction in ('power', 'ground')
            else overrides.get(p['name'], iface.get(p['name'], {}).get('kind'))
        )
        ports.append(dict(p, kind=kind, direction='inout' if kind in ('power', 'ground') else direction))
    checked = _ports(ports)
    module = Module(
        data['cell'],
        str(path.parent),
        files,
        data['ports'],
        schema=data['schema'],
        pdk=data['pdk'],
        interface=data.get('interface', {}),
        instance=child['instance'],
        kind=data.get('kind'),
    )
    return checked, module, data, path


def validate_composition(config, *, root, output_root=None):
    """Return resolved inputs without creating outputs or trusting PASS labels."""
    root = Path(root).resolve()
    cfg = copy.deepcopy(config)
    if schema_id(cfg.get('schema')) != 'mg.composition/1':
        raise ValueError('expected mg.composition/1')
    if cfg.get('pdk') not in integration_pdks():
        raise ValueError(
            f'composition pdk must be one of {", ".join(integration_pdks())}, not {cfg.get("pdk")!r}'
        )
    pdk = cfg['pdk']
    profile = integration_profile(pdk)
    if (
        cfg.get('std_cell_library', profile.std_cell_library)
        not in profile.integration['librelane']['std_cell_libraries']
    ):
        raise ValueError(
            'unsupported GF180 standard-cell library'
            if pdk == DEFAULT_PDK
            else f'unsupported {pdk} standard-cell library'
        )
    if cfg.get('pdk_extension'):
        from mg.output_paths import _artifact_path

        extension = _artifact_path(
            cfg['pdk_extension'], repository=root, authorized_root=output_root, must_exist=False
        )
        if not extension.is_dir():
            raise ValueError('PDK extension directory is missing')
    pdn_overrides(cfg)
    if type(cfg.get('macro_power_bridges', False)) is not bool:
        raise ValueError('macro_power_bridges must be boolean')
    options = cfg.get('power_bridge')
    if options is not None:
        if not cfg.get('macro_power_bridges'):
            raise ValueError('power_bridge options require macro_power_bridges')
        if (
            not isinstance(options, dict)
            or set(options) - {'min_column_um', 'edge_um'}
            or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in options.values())
        ):
            raise ValueError('power_bridge accepts positive finite min_column_um and edge_um only')
    if cfg.get('core_area') is not None:
        ca = cfg['core_area']
        if (
            not isinstance(ca, (list, tuple))
            or len(ca) != 4
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in ca)
            or not ca[2] > ca[0]
            or not ca[3] > ca[1]
        ):
            raise ValueError('core_area must be four finite numbers [x0,y0,x1,y1]')
    for child in cfg.get('children', []):
        placement = child.get('placement', {})
        if not isinstance(placement, dict) or set(placement) - {'location', 'orientation', 'align_power'}:
            raise ValueError('placement accepts only location, orientation and align_power')
        if type(placement.get('align_power', False)) is not bool:
            raise ValueError('align_power must be boolean')
    validate_identifier(cfg['name'], 'composition')
    ports = _ports(cfg['ports'])
    internal = _ports(cfg.get('nets', []))
    if ports.keys() & internal.keys():
        raise ValueError('duplicate top/internal signal net')
    nets = {**ports, **internal}
    for net, rule in cfg.get('analog_routes', {}).items():
        if net not in nets or nets[net]['kind'] != 'analog':
            raise ValueError('routing rule requires an analog net')
        if set(rule) != {'width_um', 'spacing_um'}:
            raise ValueError('analog route requires width_um and spacing_um')
        for key, value in rule.items():
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not 0.28 <= value <= 10
            ):
                raise ValueError('analog route width/spacing must be finite 0.28..10 um')
    if {p['name'] for p in nets.values() if p['kind'] == 'ground'} != {'vss'}:
        raise ValueError('one explicit common ground net vss is required')
    clock = cfg.get('clock')
    if clock:
        p = ports.get(clock['port'], {})
        if p.get('kind') != 'digital' or p.get('direction') != 'input' or p.get('width') != 1:
            raise ValueError('clock must name a scalar digital input')
        if (
            not isinstance(clock['period_ns'], (int, float))
            or not math.isfinite(clock['period_ns'])
            or clock['period_ns'] <= 0
        ):
            raise ValueError('clock period must be finite and positive')
    children = cfg.get('children', [])
    if not children:
        raise ValueError('composition needs children')
    names = set()
    resolved = []
    modules = []
    sources = []
    supplies = {}

    def driven_bits(target):
        match = re.fullmatch(r'([A-Za-z_][A-Za-z0-9_$]*)(?:\[(\d+)\])?', target)
        base = match[1]
        indices = [int(match[2])] if match[2] is not None else range(nets[base]['width'])
        return [(base, i) for i in indices]

    drivers = {
        bit: ['top']
        for name, p in ports.items()
        if p.get('direction') == 'input'
        for bit in driven_bits(name)
    }
    for child in children:
        inst = validate_identifier(child['instance'], 'instance')
        if inst in names or inst in nets:
            raise ValueError(f'duplicate/colliding instance {inst}')
        names.add(inst)
        if ('manifest' in child) == ('rtl' in child):
            raise ValueError('child needs exactly one of manifest or rtl')
        if 'manifest' in child:
            cp, module, manifest, path = _child_manifest(root, child, output_root=output_root, pdk=pdk)
            modules.append(module)
            cell = module.cell
            sources.append(
                {
                    'manifest': str(path.relative_to(root)) if path.is_relative_to(root) else str(path),
                    'sha256': digest(path),
                    'validation': manifest.get('validation', {}).get('status', 'NOT RUN'),
                }
            )
        else:
            rtl = child['rtl']
            cell = validate_identifier(rtl['module'], 'RTL module')
            cp = _ports(rtl['ports'])
            if not rtl.get('sources'):
                raise ValueError('RTL source files required')
            for source in rtl['sources']:
                p = local_path(root, source)
                # A single source may declare several instantiated RTL modules.
                source_name = str(p.relative_to(root))
                if not any(s.get("rtl") == source_name for s in sources):
                    sources.append({'rtl': source_name, 'sha256': digest(p)})
        if cell == cfg['name']:
            raise ValueError('recursive top module reference')
        conns = child.get('connections', {})
        if conns.keys() != cp.keys():
            raise ValueError(f'{inst}: connections must cover exactly every child port')
        supplies[inst] = {}
        for pin, target in conns.items():
            tp = _net(target, nets)
            pp = cp[pin]
            if pp['kind'] != tp['kind']:
                raise ValueError(f'{inst}.{pin}: {pp["kind"]} pin / {tp["kind"]} net kind mismatch')
            if pp['width'] != tp['width']:
                raise ValueError(f'{inst}.{pin}: width mismatch')
            if pp['kind'] in ('power', 'ground'):
                supplies[inst][pin] = target
            elif pp.get('direction') == 'output':
                for bit in driven_bits(target):
                    drivers.setdefault(bit, []).append(f'{inst}.{pin}')
        resolved.append({'instance': inst, 'cell': cell, 'connections': conns, 'ports': cp})
    for net, ds in drivers.items():
        if len(ds) > 1:
            raise ValueError(f'multiple drivers for {net}: {ds}')
    area = cfg.get('die_area', [0, 0, 1000, 1000])
    if (
        len(area) != 4
        or any(type(v) not in (int, float) or not math.isfinite(v) for v in area)
        or area[0] != 0
        or area[1] != 0
        or area[2] <= 0
        or area[3] <= 0
    ):
        raise ValueError('die_area must be [0,0,positive width,positive height]')
    return dict(
        config=cfg,
        ports=ports,
        nets=nets,
        children=resolved,
        modules=modules,
        sources=sources,
        supply_map={m.instance_name: supplies[m.instance_name] for m in modules},
    )


def power_instances(checked, placements):
    """Per-macro LEF geometry, placement and pin->net map for the supply model."""
    out = []
    for module in checked['modules']:
        lef = module.path('lef')
        if not lef:
            raise ValueError(f'macro {module.cell} is missing required LEF')
        place = placements[module.instance_name]
        out.append(
            dict(
                name=module.instance_name,
                lef=pdn_bridge.parse_lef(Path(lef).read_text()),
                location=list(place['location']),
                orientation=place['orientation'],
                nets=dict(checked['supply_map'][module.instance_name]),
            )
        )
    return out


def pdn_halo(config):
    """Macro halo (um) the flow will use: the composition `pdn.halo` or the MG default of 1 um."""
    over = pdn_overrides(config)
    return max(over.get('PDN_HORIZONTAL_HALO', 1.0), over.get('PDN_VERTICAL_HALO', 1.0))


def macro_pdn_obstructions(checked, placements):
    """LibreLane `PDN_OBSTRUCTIONS` for the composition: one Metal4 rectangle per macro (see pdn_bridge.macro_obstructions)."""
    with pdn_context(checked['config']['pdk']):
        rects = pdn_bridge.macro_obstructions(
            pdn_halo(checked['config']), power_instances(checked, placements)
        )
        return [[pdn_bridge.active_settings()['pin_layer'], *rect] for _, rect in rects]


def bridge_settings(cfg):
    """None without a bridge stage, else the min_column_um/edge_um its selection rule uses."""
    if not cfg.get('macro_power_bridges'):
        return None
    return {
        'min_column_um': float(
            (cfg.get('power_bridge') or {}).get('min_column_um', pdn_bridge.BRIDGE_MIN_COLUMN_UM)
        ),
        'edge_um': float((cfg.get('power_bridge') or {}).get('edge_um', pdn_bridge.BRIDGE_EDGE_UM)),
    }


def _remedy(grid, bad, instances, bridges=None):
    """Suggested fix per failing instance: nearest reaching y, or why none exists."""
    by_name = {i['name']: i for i in instances}
    lines = []
    for name in dict.fromkeys(f['instance'] for f in bad):
        try:
            where = pdn_bridge.align_location(grid, by_name[name], bridges=bridges)
            lines.append(
                f'{name}: nearest reaching location {where} (set placement.align_power to derive it)'
            )
        except pdn_bridge.PowerReachError:
            lines.append(
                f'{name}: no y position reaches every supply pin; the pin spacing does not fit '
                f'the {grid.hpitch:g} um PDN phase of its nets (use tall W/E supply columns or another orientation)'
            )
    return '; '.join(lines)


def check_power_reach(checked, placements, *, enforce=True):
    with pdn_context(checked['config']['pdk']):
        return _check_power_reach(checked, placements, enforce=enforce)


def _check_power_reach(checked, placements, *, enforce=True):
    """Predict, before any flow, whether every macro supply pin reaches the PDN.

    Two refusals, both before any file is written: a macro Metal4 shape in the
    PDN-0179 danger zone of a core edge (ChannelRepairError) and a supply pin
    that neither reaches a same-net strap nor can be bridged
    (PowerReachError). With `macro_power_bridges` the prediction includes what
    the bridge stage will add: every pin is `direct`, `bridged` (with the rail
    and extension rectangle) or `unreachable`; the first two are recorded, the
    last raises. A macro with Metal5 shapes is `unmodelled` (advisory). `enforce`
    only decides whether a failure to predict at all (unknown core, missing
    LEF) raises; unreachable pins and channel failures always raise.
    """
    cfg = checked['config']
    bridges = bridge_settings(cfg)
    try:
        grid = pdn_grid_for(cfg, checked['nets'])
        instances = power_instances(checked, placements)
        groups = pdn_bridge.plan_supply(grid, instances, bridges=bridges)
        if not any(groups.values()):
            raise pdn_bridge.PowerReachError(
                'no supply pin geometry found to check; every macro needs POWER/GROUND pin shapes in its LEF'
            )
    except (ValueError, OSError) as exc:
        if enforce:
            raise
        return dict(
            status='NOT AVAILABLE',
            reason=str(exc),
            scope='prediction only; macro_power_bridges stage decides',
        )
    record = dict(
        core_area=list(grid.core),
        nets=list(grid.nets),
        warnings=[],
        channel_bounds_um={
            e: list(pdn_bridge.channel_bounds(grid, e)) for e in ('left', 'right', 'bottom', 'top')
        },
        pdn=dict(cfg.get('pdn') or {}),
        bridges=bridges,
        direct=groups['direct'],
        bridged=groups['bridged'],
        unreachable=groups['unreachable'],
        unmodelled=groups['unmodelled'],
    )
    record['pins'] = [
        dict(
            instance=i['instance'],
            pin=i['pin'],
            net=i['net'],
            group=g,
            reached=g == 'direct',
            contacts=i.get('contacts', 0),
        )
        for g in ('direct', 'bridged', 'unreachable', 'unmodelled')
        for i in groups[g]
    ]
    bad = groups['unreachable']
    if bad:
        lines = '; '.join(f"{f['instance']}/{f['pin']} (net {f['net']}): {f['reason']}" for f in bad)
        raise pdn_bridge.PowerReachError(
            f'macro supply pin(s) will not reach the top-level PDN; the flow was not started: {lines}. '
            + _remedy(grid, bad, instances, bridges),
            bad,
        )
    pdn_bridge.check_channels(grid, instances)
    if groups['unmodelled']:
        return dict(
            record,
            status='PARTIAL',
            scope='prediction only; macro Metal5 shapes trim the straps, the bridge stage decides',
            reason=f"{len(groups['unmodelled'])} supply pin(s) of macros with Metal5 shapes are not predictable",
        )
    return dict(
        record,
        status='PASS',
        scope='predicted from LEF pin shapes and the PDN grid (direct contact, edge bridges); not a LibreLane result',
    )


def align_power_placements(checked, placements):
    """Apply placement.align_power: move y to the nearest position every supply pin reaches."""
    cfg = checked['config']
    wanted = {c['instance'] for c in cfg['children'] if c.get('placement', {}).get('align_power')}
    if not wanted:
        return placements, {}
    grid = pdn_grid_for(cfg, checked['nets'])
    bridges = bridge_settings(cfg)
    moved = {}
    updated = {k: dict(v) for k, v in placements.items()}
    with pdn_context(cfg['pdk']):
        for inst in power_instances(checked, placements):
            if inst['name'] not in wanted:
                continue
            where = pdn_bridge.align_location(grid, inst, bridges=bridges)
            moved[inst['name']] = dict(requested=inst['location'], aligned=where)
            updated[inst['name']]['location'] = where
    return updated, moved


def resolve_floorplan(checked):
    """Resolve power alignment and verify the fixed outline without writing views."""
    cfg = checked["config"]
    # Validate all placements and file inputs before making the destination.
    from mg.integrate import _macro_placements

    placements = {
        c['instance']: {k: v for k, v in c['placement'].items() if k != 'align_power'}
        for c in cfg['children']
        if 'manifest' in c and 'placement' in c
    }
    resolved, _ = _macro_placements(checked['modules'], placements, 20)
    resolved, aligned = align_power_placements(checked, resolved)
    for inst, item in aligned.items():
        placements.setdefault(inst, {})['location'] = item['aligned']
    resolved, occupied = _macro_placements(checked['modules'], placements, 20)
    outline = cfg.get('die_area', [0, 0, 1000, 1000])
    # _macro_placements includes a trailing margin in its auto-sized area;
    # the fixed outline must contain the physical macro extents themselves.
    if occupied[2] - 20 > outline[2] or occupied[3] - 20 > outline[3]:
        raise ValueError('macro placement extends outside the fixed integration outline')
    return placements, resolved, aligned


def prepare_composition(config, *, root, outdir, output_root=None):
    checked = validate_composition(config, root=root, output_root=output_root)
    root = Path(root).resolve()
    outdir = Path(outdir).resolve()
    cfg = checked['config']
    name = cfg['name']
    placements, resolved, aligned = resolve_floorplan(checked)
    # Last gate before any file is written: will every supply pin reach the PDN?
    power = check_power_reach(checked, resolved, enforce=not cfg.get('macro_power_bridges'))
    outdir.mkdir(parents=True, exist_ok=True)
    verilog = ['`default_nettype none', f'module {name} (', ',\n'.join(checked['ports']), ');']
    for n, p in checked['nets'].items():
        width = f'[{p["width"] - 1}:0] ' if p['width'] > 1 else ''
        direction = p.get('direction', 'inout') if n in checked['ports'] else ''
        attribute = '(* keep = 1, dont_touch = 1 *) ' if p['kind'] == 'analog' else ''
        verilog.append(attribute + f'{direction} wire {width}{n};'.strip())
    for c in checked['children']:
        pairs = ', '.join(f'.{p}({net})' for p, net in c['connections'].items())
        verilog.append(f'{c["cell"]} {c["instance"]} ({pairs});')
    verilog += ['endmodule', '`default_nettype wire', '']
    rtl = outdir / f'{name}.v'
    rtl.write_text('\n'.join(verilog))
    path = Path(
        write_librelane_config(
            name,
            checked['modules'],
            str(outdir),
            supply_map=checked['supply_map'],
            placements=placements,
            pdk=cfg['pdk'],
            std_cell_library=cfg.get('std_cell_library', integration_profile(cfg['pdk']).std_cell_library),
        )
    )
    ll = json.loads(path.read_text())
    ll['VERILOG_FILES'] += [
        'dir::' + str(Path(__import__('os').path.relpath(root / s['rtl'], outdir)))
        for s in checked['sources']
        if 'rtl' in s
    ]
    powers = power_nets(checked['nets'])
    ll.update(
        VDD_NETS=powers,
        GND_NETS=['vss'] * len(powers),
        DIE_AREA=cfg.get('die_area', [0, 0, 1000, 1000]),
        RUN_LINTER=True,
        CLOCK_PORT=(cfg.get('clock') or {}).get('port'),
        CLOCK_PERIOD=(cfg.get('clock') or {}).get('period_ns', 1000),
    )
    ll['TIMING_VIOLATION_CORNERS'] = [ll['DEFAULT_CORNER']]
    if cfg.get('clock'):
        ll['CTS_OBSTRUCTION_AWARE'] = True
    # The buffer flags apply to all ports of the requested direction.
    # Never interpose digital buffers on an analog edge or bidirectional pin.
    native = bool(cfg.get("clock")) and ll["STD_CELL_LIBRARY"] == "gf180mcu_fd_sc_mcu7t5v0"

    def digital_only(direction):
        signals = [
            p
            for p in cfg["ports"]
            if p["kind"] not in ("power", "ground") and p["direction"] in (direction, "inout")
        ]
        return (
            native
            and bool(signals)
            and all(p["kind"] == "digital" and p["direction"] == direction for p in signals)
        )

    output_buffers = digital_only("output")
    # A closed loop can have exclusively digital ports and an internal
    # analog control net. Protect that net while buffering high-fanout reset.
    analog_control = any(p["kind"] == "analog" for p in cfg.get("nets", []))
    input_buffers = digital_only("input") and (not output_buffers or analog_control)
    ll.update(
        DESIGN_REPAIR_BUFFER_INPUT_PORTS=input_buffers,
        DESIGN_REPAIR_BUFFER_OUTPUT_PORTS=output_buffers,
        SYNTH_DIRECT_WIRE_BUFFERING=False,
        RSZ_DONT_TOUCH_LIST=[n for n, p in checked['nets'].items() if p['kind'] == 'analog'],
    )
    if (output_buffers or input_buffers) and (
        analog_control or any(p["kind"] == "analog" for p in cfg["ports"])
    ):
        ll.update(DESIGN_REPAIR_MAX_SLEW_PCT=50, GRT_DESIGN_REPAIR_MAX_SLEW_PCT=50)
    if output_buffers or input_buffers:
        # The minimum-drive delay cell fails at SS/125 C on native pad loads.
        ll['EXTRA_EXCLUDED_CELLS'] = list(ll.get('EXTRA_EXCLUDED_CELLS') or []) + [
            'gf180mcu_fd_sc_mcu7t5v0__dly*',
            'gf180mcu_fd_sc_mcu7t5v0__buf_1',
        ]
    if ll['STD_CELL_LIBRARY'] == 'gf180mcu_as_sc_mcu7t3v3':
        ll['EXTRA_EXCLUDED_CELLS'] = ['gf180mcu_as_sc_mcu7t3v3__dyn_*', 'gf180mcu_as_sc_mcu7t3v3__hcf_*']
    if cfg.get('analog_routes'):
        metals = integration_profile(cfg['pdk']).integration['pdn_layers']['metals']
        ll['NON_DEFAULT_RULES'] = {}
        ll['DRT_ASSIGN_NDR'] = {}
        for i, (net, rule) in enumerate(cfg['analog_routes'].items()):
            name = f'mg_analog_{i}'
            ll['NON_DEFAULT_RULES'][name] = dict(
                width=[v for layer in metals for v in (layer, str(float(rule['width_um'])))],
                spacing=[v for layer in metals for v in (layer, str(float(rule['spacing_um'])))],
                via=None,
            )
            ll['DRT_ASSIGN_NDR']['^' + __import__('re').escape(net) + '$'] = name
    if cfg.get('core_area') is not None:
        ll['CORE_AREA'] = list(cfg['core_area'])
    # Fence every macro with a Metal4 PDN obstruction: no strap piece survives inside a macro, which removes the partial-Via4 (XOR sliver) hazard (see pdn_bridge).
    ll['PDN_OBSTRUCTIONS'] = macro_pdn_obstructions(checked, resolved)
    ll.update(pdn_overrides(cfg))
    if cfg.get('macro_power_bridges'):
        from importlib.resources import files

        script = outdir / 'composite_pdn.tcl'
        script.write_text(files('mg').joinpath('templates/composite_pdn.tcl').read_text())
        (outdir / 'edge_bridge.py').write_text(files('mg').joinpath('pdn_bridge.py').read_text())
        ll['PDN_CFG'] = 'dir::' + script.name
    path.write_text(json.dumps(ll, indent=2) + '\n')
    result = dict(
        schema='mg.composition-result/1',
        status='NOT RUN',
        rtl=str(rtl),
        config=str(path),
        sources=checked['sources'],
        power_reach=power,
        reason='prepared recipe; physical, timing and extracted functional checks have not run',
    )
    if aligned:
        result['power_alignment'] = aligned
    if cfg.get('pdk_extension'):
        result['pdk_extension'] = cfg['pdk_extension']
    (outdir / 'composition.json').write_text(json.dumps(result, indent=2) + '\n')
    return result
