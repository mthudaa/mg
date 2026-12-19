#!/usr/bin/env python3
"""Reproducible two-domain macro integration (GF180MCU D, sky130A via --pdk), with explicit evidence.

Uses LibreLane 3.0.17 by immutable OCI digest. The checkout and installed PDK
are mounted read-only, with only the selected qualification directory writable.
A successful process exit alone never establishes physical sign-off.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / 'src'))
IMAGE = 'ghcr.io/librelane/librelane@sha256:24640bd645ae992fa22d4a3e18fde10d728763c78fb140184f9975aa6c7d3e5e'
# An explicitly selected local build can provide a newer Magic for a newer PDK.
# Record the immutable image ID in every qualification report, never a moving tag.
if os.environ.get("MG_LIBRELANE_IMAGE_ID"):
    IMAGE = os.environ["MG_LIBRELANE_IMAGE_ID"]
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", IMAGE):
        raise ValueError("MG_LIBRELANE_IMAGE_ID must be a local Docker sha256 image ID")
_BIND_AVAILABLE = None


from mg.compat import schema_id  # noqa: E402
from mg.container_workspace import container_path  # noqa: E402 - repository imports need the source root above
from mg.output_paths import output_root, new_run_directory, _contained_path, _output_destination  # noqa: E402 - repository imports need the source root above
from mg import pdk_profile  # noqa: E402 - repository imports need the source root above

DEFAULT_PDK = 'gf180mcuD'
SUPPORTED_PDKS = ('gf180mcuD', 'sky130A')


def integration_profile(pdk=DEFAULT_PDK):
    """Profile of a supported integration PDK (canonical name only)."""
    if pdk not in SUPPORTED_PDKS:
        raise ValueError(f'pdk must be one of {", ".join(SUPPORTED_PDKS)}, not {pdk!r}')
    return pdk_profile.by_name(pdk)


def _inverter_values(pdk=DEFAULT_PDK):
    """The `integration.inverter` block of a PDK profile (fixture values of the regression suite)."""
    return integration_profile(pdk).integration_section('inverter')


def pdk_install_path(pdk=DEFAULT_PDK):
    """Installed PDK directory. GF180 keeps its historical lookup (PDKPATH wins whatever its name);
    any other PDK honours PDKPATH only when its directory carries that PDK's name."""
    explicit = os.environ.get('PDKPATH')
    if explicit and (pdk == DEFAULT_PDK or Path(explicit).name == pdk):
        return Path(explicit).resolve()
    return (Path(os.environ.get('PDK_ROOT', Path.home() / '.volare')) / pdk).resolve()


def inside_root(root: Path, value: str | Path) -> Path:
    """Keep source inputs relative to their explicitly selected boundary."""
    root = root.resolve()
    value = Path(value)
    return _contained_path(root, value if value.is_absolute() else root / value)


def artifact_input(root, value):
    """Generated artifacts may use the authorized output tree; source trust stays local."""
    value = Path(value).expanduser()
    if value.is_absolute() and not value.is_relative_to(root):
        return _contained_path(output_root(), value)
    return inside_root(root, value)


def display_path(path, root=None):
    root = Path(root or REPO).resolve()
    path = Path(path)
    return str(path.relative_to(root)) if path.is_relative_to(root) else str(path)


def container_output_path(value, outdir, *, root=None):
    """Resolve a container state reference only inside this run's generated tree."""
    root = Path(root or REPO).resolve()
    outdir = Path(outdir).resolve()
    prefix = container_path(outdir, root=root, outdir=outdir).rstrip('/') + '/'
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError('container state path is outside this generated run')
    return _contained_path(outdir, outdir / value[len(prefix) :])


def _published_result(manifest: Path):
    from mg.outputs import OutputSet

    data = json.loads(manifest.read_text())
    if schema_id(data.get('schema')) != 'mg.views/2':
        raise ValueError('qualification requires an mg.views/2 macro manifest')
    files = {key: str(inside_root(manifest.parent, value)) for key, value in data['files'].items() if value}
    files['manifest'] = str(manifest)
    iface = data['interface']
    context = SimpleNamespace(top_ports=[p['name'] for p in iface['pins']], macro_interface=iface, pdk=None)
    result = dict(data.get('provenance', {}))
    result.update(
        cell_name=data['cell'],
        pdk=data['pdk'],
        macro_interface=iface,
        macro_config=iface.get('config') or {'enabled': True},
        context=context,
        gds_path=files['gds'],
        outdir=str(manifest.parent),
        macro_wrapper=data.get('wrapper', {}),
        svg_path=files.get('svg'),
    )
    result['verified_gds_sha256'] = result.get('verified_gds_sha256') or data.get('hashes', {}).get('gds')
    result['pex'] = {**(result.get('pex') or {}), 'pex_path': files.get('pex_spice')}
    if files.get('lvs_report'):
        result['lvs'] = {**(result.get('lvs') or {}), 'report_path': files['lvs_report']}
    if files.get('drc_report'):
        result['drc'] = {**(result.get('drc') or {}), 'report_path': files['drc_report']}
    for key, name in [('dut_spice', 'original_netlist'), ('sch_spice', 'macro_netlist')]:
        if files.get(key):
            result[name] = Path(files[key]).read_text()
    return result, OutputSet(data['cell'], str(manifest.parent), files)


def revalidate_manifest(manifest: Path) -> dict:
    """Recheck published views and recorded verification without rerunning EDA."""
    data = json.loads(manifest.read_text())
    if schema_id(data.get('package_schema')) == 'mg.ip/2':
        from mg.ip_package import validate_structure

        validate_structure(manifest.parent / 'manifest.json', data)
    if data.get('kind') == 'rtl':
        from mg.rtl import verify_manifest

        return verify_manifest(manifest)
    if data.get('kind') == 'composite':
        from mg.composite_bundle import validate_composite_bundle

        return validate_composite_bundle(manifest, root=REPO)
    from mg.outputs import validate_macro_bundle

    result, out = _published_result(manifest)
    return validate_macro_bundle(result, out, persist=False)


def refresh_views(manifest: Path) -> dict:
    """Refresh interface sidecars while preserving the exact checked GDS."""
    import hashlib
    from mg.outputs import write_all, validate_macro_bundle

    result, _ = _published_result(manifest)
    original = hashlib.sha256(Path(result['gds_path']).read_bytes()).hexdigest()
    out = write_all(result, verbosity=0)
    if hashlib.sha256(Path(result['gds_path']).read_bytes()).hexdigest() != original:
        raise ValueError('view refresh changed the checked GDS')
    return validate_macro_bundle(result, out)


def manifest_power_reach(config, modules, supply_map):
    """Supply-reach prediction for a prepare_case configuration (see mg.pdn_bridge).

    Returns the prediction record; `unreached` is non-empty when some supply pin
    will not contact a same-net strap, and `status` NOT AVAILABLE when the
    prediction basis (site size, LEF geometry) cannot be established.
    """
    from mg import pdn_bridge
    from mg.composition import SITE_UM, pdn_context

    cfg = json.loads(Path(config).read_text()) if not isinstance(config, dict) else config
    pdk = cfg.get('PDK', DEFAULT_PDK)
    library = cfg.get('STD_CELL_LIBRARY', integration_profile(pdk).std_cell_library)
    with pdn_context(pdk):
        return _manifest_power_reach(cfg, modules, supply_map, library, pdn_bridge, SITE_UM)


def _manifest_power_reach(cfg, modules, supply_map, library, pdn_bridge, SITE_UM):
    try:
        if cfg.get('CORE_AREA'):
            core = list(cfg['CORE_AREA'])
        elif library in SITE_UM:
            core = pdn_bridge.core_area(cfg['DIE_AREA'], SITE_UM[library])
        else:
            raise ValueError(f'core area of {library} is unknown')
        grid = pdn_bridge.PdnGrid.from_config(cfg, core)
        placed = {name: item for entry in cfg['MACROS'].values() for name, item in entry['instances'].items()}
        instances = []
        for module in modules:
            lef = module.path('lef')
            if not lef:
                raise ValueError(f'macro {module.cell} has no LEF')
            nets = {
                p['name']: supply_map[module.instance_name][p['name']]
                for p in module.ports
                if p.get('direction') in ('power', 'ground')
            }
            instances.append(
                dict(
                    name=module.instance_name,
                    lef=pdn_bridge.parse_lef(Path(lef).read_text()),
                    location=list(placed[module.instance_name]['location']),
                    orientation=placed[module.instance_name]['orientation'],
                    nets=nets,
                )
            )
        findings = pdn_bridge.predict_supply_reach(grid, instances)
        if not findings:
            raise ValueError('no supply pin geometry found in the macro LEFs')
    except (ValueError, KeyError, OSError) as exc:
        return {'status': 'NOT AVAILABLE', 'reason': str(exc), 'unreached': []}
    bad = [f for f in findings if not f['reached']]
    channels = pdn_bridge.channel_findings(grid, instances)
    return {
        'status': 'PARTIAL' if bad or channels else 'PASS',
        'core_area': list(grid.core),
        'nets': list(grid.nets),
        'warnings': [w['message'] for w in channels],
        'channels': [
            {k: v for k, v in f.items() if k in ('instance', 'edge', 'gap_um', 'shape', 'message')}
            for f in channels
        ],
        'scope': 'predicted from LEF pin shapes and the PDN grid; not a LibreLane result',
        'unreached': [
            {
                k: v
                for k, v in f.items()
                if k in ('instance', 'pin', 'net', 'reason', 'gap_um', 'nearest_strap')
            }
            for f in bad
        ],
    }


def prepare_case(
    manifests,
    outdir: Path,
    root: Path = REPO,
    orientations=None,
    top_verilog: Path | None = None,
    supply_map: dict | None = None,
    pdk: str = DEFAULT_PDK,
) -> dict:
    from mg.integrate import Module, write_top_verilog, write_librelane_config

    outdir = _output_destination(outdir, repository=root)
    outdir.mkdir(parents=True, exist_ok=True)
    paths = [artifact_input(root, p) for p in manifests]
    if not paths:
        raise ValueError('provide at least one macro manifest')
    if len(paths) == 1:
        paths = paths * 2
    profile = integration_profile(pdk)
    modules, mappings, sources = [], {}, []
    for i, path in enumerate(paths):
        if not path.name.endswith('.views.json'):
            raise ValueError('input must be a .views.json manifest')
        data = json.loads(path.read_text())
        if schema_id(data.get('schema')) != 'mg.views/2' or data.get('pdk') != pdk:
            raise ValueError(
                'only qualified-interface GF180 macro manifests are supported'
                if pdk == DEFAULT_PDK
                else f'only qualified-interface {pdk} macro manifests are supported'
            )
        instance = f'u_macro_{i}'
        module = Module(
            data['cell'],
            str(path.parent),
            data['files'],
            data['ports'],
            schema=data['schema'],
            pdk=data['pdk'],
            interface=data['interface'],
            instance=instance,
        )
        modules.append(module)
        mapping = {}
        for port in module.ports:
            if port['direction'] == 'power':
                mapping[port['name']] = f'avdd_{i}'
            elif port['direction'] == 'ground':
                mapping[port['name']] = 'vss'
        if not any(p['direction'] == 'power' for p in module.ports) or not any(
            p['direction'] == 'ground' for p in module.ports
        ):
            raise ValueError('macro must declare power and ground ports')
        mappings[instance] = mapping
        sources.append(
            {
                'manifest': display_path(path, root),
                'status': data.get('validation', {}).get('status', 'NOT RUN'),
            }
        )
    top = 'macro_qualification'
    custom_text = None
    if supply_map is not None:
        if not isinstance(supply_map, dict):
            raise ValueError('supply map must be an instance-to-port mapping')
        mappings = supply_map
    if top_verilog is not None:
        if supply_map is None:
            raise ValueError('custom top Verilog requires an explicit supply map')
        top_verilog = inside_root(root, top_verilog)
        custom_text = top_verilog.read_text()
        without_comments = re.sub(r'/\*.*?\*/|//[^\n]*', '', custom_text, flags=re.S)
        declarations = re.findall(r'\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\s*\(', without_comments)
        if len(declarations) != 1:
            raise ValueError('custom top must declare exactly one Verilog module')
        top = declarations[0]
        if top_verilog.resolve() == (outdir / f'{top}.v').resolve():
            raise ValueError('custom top source must differ from the generated RTL path')
    rtl = write_top_verilog(top, modules, str(outdir), supply_map=mappings)
    if custom_text is not None:
        Path(rtl).write_text(custom_text)

    orientations = orientations or ['N'] * len(modules)
    if len(orientations) != len(modules) or any(o not in ('N', 'S', 'FN', 'FS') for o in orientations):
        raise ValueError('one qualified orientation per macro instance is required')
    placements = {f'u_macro_{i}': {'orientation': o} for i, o in enumerate(orientations)}
    config = write_librelane_config(
        top,
        modules,
        str(outdir),
        supply_map=mappings,
        die_margin=40,
        placements=placements,
        pdk=pdk,
        std_cell_library=profile.std_cell_library,
    )
    cfg = json.loads(Path(config).read_text())
    # GF180 digital library has explicit 3.3V corners. Do not inherit its
    # open_pdks 5V defaults for the repository's 3.3V-only experiment; sky130A
    # selects its 1.8V tt corner. Both come from the PDK profile.
    librelane = profile.integration['librelane']
    cfg.update(
        KLAYOUT_CONFLICT_RESOLUTION='OverwriteCell',
        VDD_PIN_VOLTAGE=librelane['voltage_v'],
        DEFAULT_CORNER=librelane['corner'],
        STA_CORNERS=[librelane['corner']],
    )
    Path(config).write_text(json.dumps(cfg, indent=2, sort_keys=True) + '\n')
    case = {
        'config': str(config),
        'rtl': rtl,
        'sources': sources,
        'supply_map': mappings,
        'image': IMAGE,
        'orientations': orientations,
    }
    case['power_reach'] = manifest_power_reach(cfg, modules, mappings)
    if custom_text is not None:
        import hashlib

        case['rtl_source'] = str(top_verilog.relative_to(root))
        case['rtl_source_sha256'] = hashlib.sha256(custom_text.encode()).hexdigest()
    return case


def _metrics_evidence(outdir, run_tags):
    """Read only the explicitly executed routing/stream-out runs.

    State files may inherit counters from the current route phase. No metric
    from any unrelated historical attempt is eligible to fill a missing check.
    """
    if not run_tags or any(
        not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", tag) or tag in ('.', '..')
        for tag in run_tags
    ):
        raise ValueError('explicit current run tags are required for metric evidence')
    values, sources, final = {}, {}, []
    for tag in dict.fromkeys(run_tags):
        directory = inside_root(outdir, outdir / 'runs' / tag)
        files = list(directory.glob('**/metrics.json')) + list(directory.glob('**/state_out.json'))
        for path in sorted(files, key=lambda p: (p.stat().st_mtime, p.as_posix())):
            try:
                data = json.loads(path.read_text())
            except (ValueError, OSError):
                continue
            metrics = data.get('metrics', {}) if path.name == 'state_out.json' else data
            for key, value in metrics.items():
                values[key] = value
                sources[key] = str(path.relative_to(outdir))
        if (directory / 'final').is_dir():
            final.append(str((directory / 'final').relative_to(outdir)))
    relevant = {
        k: v
        for k, v in values.items()
        if any(x in k.lower() for x in ('drc', 'lvs', 'unconnected', 'power_grid', 'antenna', 'xor'))
    }
    return {
        'run_tags': list(dict.fromkeys(run_tags)),
        'metrics': relevant,
        'metric_sources': {k: sources[k] for k in relevant},
        'final_directories': final,
    }


def normalize_special_pin_origins(text: str):
    """Losslessly express SPECIAL pin boxes in absolute integer DEF units.

    Both origin and relative box coordinates may sit on half manufacturing
    grid while their sums are legal. Importers that round the two separately
    create slivers. Only N-oriented rectangular SPECIAL ports are transformed;
    unsupported forms fail explicitly instead of changing their geometry.
    """
    import hashlib

    start = re.search(r"^PINS\s+\d+\s*;", text, re.M)
    if not start:
        raise ValueError('DEF has no PINS section')
    end = text.find('END PINS', start.end())
    if end < 0:
        raise ValueError('DEF PINS section is incomplete')
    section = text[start.start() : end]
    record_pattern = r"(?ms)^\s*-\s+(\S+)\s+.*?;"
    placement_pattern = r"\+\s+(?:FIXED|PLACED)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s+(\S+)"
    rectangle_pattern = r"\+\s+LAYER\s+(\S+)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)"
    before = []
    after = []
    count = 0

    def change(match):
        nonlocal count
        block = match.group(0)
        if not re.search(r"\+\s+SPECIAL\b", block):
            return block
        placements = list(re.finditer(placement_pattern, block))
        if len(placements) != 1 or placements[0][3] != 'N':
            raise ValueError('SPECIAL pin requires one N-oriented placement for exact normalization')
        if re.search(r"\+\s+(?:POLYGON|VIA)\b", block):
            raise ValueError('nonrectangular SPECIAL pin normalization is unsupported')
        boxes = list(re.finditer(rectangle_pattern, block))
        if not boxes or len(boxes) != len(re.findall(r"\+\s+LAYER\b", block)):
            raise ValueError('SPECIAL pin rectangle syntax is unsupported')
        ox, oy = map(int, placements[0].groups()[:2])

        def rectangle(rect):
            x0, y0, x1, y1 = map(int, rect.groups()[1:])
            values = (match[1], rect[1], x0 + ox, y0 + oy, x1 + ox, y1 + oy)
            before.append(values)
            return f'+ LAYER {rect[1]} ( {x0 + ox} {y0 + oy} ) ( {x1 + ox} {y1 + oy} )'

        block = re.sub(rectangle_pattern, rectangle, block)
        block = re.sub(placement_pattern, '+ FIXED ( 0 0 ) N', block)
        for rect in re.finditer(rectangle_pattern, block):
            after.append((match[1], rect[1], *map(int, rect.groups()[1:])))
        count += 1
        return block

    normalized = text[: start.start()] + re.sub(record_pattern, change, section) + text[end:]
    if before != after:
        raise ValueError('SPECIAL pin normalization changed global geometry')

    def digest(value):
        return hashlib.sha256(value.encode()).hexdigest()

    geometry_before = digest(json.dumps(before, separators=(',', ':')))
    geometry_after = digest(json.dumps(after, separators=(',', ':')))
    evidence = {
        'special_pins': count,
        'source_sha256': digest(text),
        'normalized_sha256': digest(normalized),
        'global_geometry_sha256_before': geometry_before,
        'global_geometry_sha256_after': geometry_after,
        'operation': 'integer translation of rectangular SPECIAL ports to FIXED(0,0)N; no geometry moved',
    }
    return normalized, evidence


def _pdk_adapter_config(pdk, name=DEFAULT_PDK):
    """Namespace the Magic compatibility adapters read; they act on gf180mcuD only and are no-ops for other PDKs."""
    return SimpleNamespace(
        pdk=name,
        path=str(pdk),
        magic_techfile=str(pdk / f'libs.tech/magic/{name}.tech'),
        magicrc=str(pdk / f'libs.tech/magic/{name}.magicrc'),
    )


def prepare_container_magic(outdir: Path, pdk: Path, root: Path = REPO, name: str = DEFAULT_PDK):
    """Use the audited native-nbase adapter with container-resolved RC paths (GF180 only; None elsewhere)."""
    import hashlib
    from mg.magic_compat import prepare_magic_technology

    record = prepare_magic_technology(outdir, _pdk_adapter_config(pdk, name))
    if record is None:
        return None
    patched = inside_root(outdir, Path(record['patched_tech']))
    container_tech = container_path(patched, root=root, outdir=outdir)
    if any(c in container_tech for c in '{}\n\r'):
        raise ValueError('unsupported Tcl path in container Magic adapter')
    rc = Path(record['rcfile'])
    rc.write_text(
        'source {/pdk/' + name + '/libs.tech/magic/' + name + '.magicrc}\n'
        'tech load {' + container_tech + '}\n'
    )
    record['container_rcfile'] = container_path(inside_root(outdir, rc), root=root, outdir=outdir)
    record['container_techfile'] = container_tech
    record['rcfile_sha256'] = hashlib.sha256(rc.read_bytes()).hexdigest()
    Path(record['manifest']).write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
    return record


def normalize_container_pnp(source: Path, outdir: Path, pdk: Path, tag: str, name: str = DEFAULT_PDK):
    """Normalize a copy of an extracted deck; retain the original raw output."""
    import hashlib
    from mg.magic_compat import normalize_pnp_file

    original = source.read_bytes()
    normalized = outdir / f'{tag}-normalized.spice'
    normalized.write_bytes(original)
    record = normalize_pnp_file(normalized, cfg=_pdk_adapter_config(pdk, name))
    record.update(
        source_path=str(source),
        source_sha256=hashlib.sha256(original).hexdigest(),
        normalized_path=str(normalized),
    )
    if hashlib.sha256(source.read_bytes()).hexdigest() != record['source_sha256']:
        raise ValueError('native extracted deck changed during normalization')
    manifest = outdir / f'{tag}-pnp-normalization.json'
    record['manifest'] = str(manifest)
    manifest.write_text(json.dumps(record, indent=2, sort_keys=True) + '\n')
    return record


def _execute(command, log: Path, timeout: int):
    global _BIND_AVAILABLE
    if command[:2] == ['docker', 'run'] and IMAGE in command:
        transport = os.environ.get('MG_CONTAINER_TRANSPORT', 'auto')
        if _BIND_AVAILABLE is None and transport == 'auto':
            probe = subprocess.run(
                [
                    'docker',
                    'run',
                    '--rm',
                    '--network',
                    'none',
                    '--mount',
                    f'type=bind,src={REPO},dst=/probe,readonly',
                    IMAGE,
                    'test',
                    '-f',
                    '/probe/pyproject.toml',
                ],
                capture_output=True,
                timeout=60,
            )
            _BIND_AVAILABLE = probe.returncode == 0
        if transport == 'stream' or (transport == 'auto' and not _BIND_AVAILABLE):
            from mg.container_workspace import execute_streamed

            name = command[command.index('--pdk') + 1] if '--pdk' in command else DEFAULT_PDK
            pdk = pdk_install_path(name)
            return execute_streamed(
                command[command.index(IMAGE) + 1 :],
                root=REPO,
                outdir=log.parent,
                pdk=pdk,
                image=IMAGE,
                log=log,
                timeout=timeout,
                pdk_name=name,
            )
    original_config = None
    config = log.parent / 'config.json'
    if command[:2] == ['docker', 'run'] and config.is_file():
        from mg.container_workspace import _mapped_config

        original_config = config.read_bytes()
        mapped = _mapped_config(json.loads(original_config), REPO, log.parent)
        config.write_text(json.dumps(mapped, indent=2) + '\n')
    try:
        with log.open('w') as stream:
            try:
                process = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout)
                return {
                    'status': 'PASS' if process.returncode == 0 else 'FAIL',
                    'returncode': process.returncode,
                    'log': display_path(log),
                }
            except (subprocess.SubprocessError, OSError) as exc:
                return {'status': 'FAIL', 'reason': str(exc), 'log': display_path(log)}
    finally:
        if original_config is not None:
            from mg.experiment_manifest import atomic_write_text

            atomic_write_text(config, original_config.decode('utf-8'))


def verify_power_prediction(outdir, run_tags, prediction):
    """Compare the core area the supply prediction assumed with the floorplan's actual one.

    The prediction is only evidence if its PDN basis matches the executed flow;
    a different core shifts every strap.
    """
    if not isinstance(prediction, dict) or 'core_area' not in prediction:
        return {'status': 'NOT RUN', 'reason': 'no power prediction recorded'}
    for tag in dict.fromkeys(run_tags):
        for path in sorted(
            inside_root(outdir, outdir / 'runs' / tag).glob('*-openroad-floorplan/state_out.json')
        ):
            bbox = json.loads(path.read_text()).get('metrics', {}).get('design__core__bbox')
            if not bbox:
                continue
            actual = [float(v) for v in str(bbox).split()]
            predicted = [float(v) for v in prediction['core_area']]
            match = len(actual) == 4 and all(abs(a - b) <= 1e-3 for a, b in zip(actual, predicted))
            return {
                'status': 'PASS' if match else 'FAIL',
                'predicted_core': predicted,
                'actual_core': actual,
                'source': str(path.relative_to(outdir)),
            }
    return {'status': 'NOT RUN', 'reason': 'floorplan state not found in the executed runs'}


def overlapping_via_hazards(def_text, via_prefix='via4_5_'):
    """Pairs of generated PDN Via4 instances (pdngen names them `via4_5_` on GF180, `via5_6_` on sky130A: `via_prefix`) of one net that overlap but are not identical.

    pdngen can emit two partial Via4 arrays of different height and a 20 nm offset at the end of a Metal4
    strap piece that a macro-internal Metal4 gap leaves over a Metal5 strap (seen with quarter-turn macros).
    Magic merges them while KLayout keeps both cut rows, which shows up as `design__xor_difference__count`
    (slivers on layer 41/0) although both DRC engines are clean. Identical duplicates are harmless and ignored.
    """
    units = re.search(r'UNITS\s+DISTANCE\s+MICRONS\s+(\d+)', def_text)
    dbu = int(units[1]) if units else 1000
    if 'SPECIALNETS' not in def_text:
        return []
    section = def_text[def_text.index('SPECIALNETS') : def_text.index('END SPECIALNETS')]
    vias, net = [], None
    for line in section.splitlines():
        head = re.match(r'\s+- (\S+) ', line)
        if head:
            net = head[1]
        via = re.search(r'\( (\d+) (\d+) \) ' + re.escape(via_prefix) + r'(\d+)_(\d+)_', line)
        if via:
            vias.append((net, int(via[1]) / dbu, int(via[2]) / dbu, int(via[3]) / dbu, int(via[4]) / dbu))
    return [
        (a, b)
        for i, a in enumerate(vias)
        for b in vias[i + 1 :]
        if a[0] == b[0] and abs(a[1] - b[1]) < 0.1 and abs(a[2] - b[2]) < 0.1 and a != b
    ]


def verify_macro_placement(def_text, placements):
    """Compare macro instances in a DEF (location of the placed bbox lower-left, orientation) with the composition.

    `placements`: instance -> dict(location=[x,y] um, orientation). Anything missing or different is a FAIL.
    """
    units = re.search(r'UNITS\s+DISTANCE\s+MICRONS\s+(\d+)', def_text)
    dbu = int(units[1]) if units else 1000
    found = {
        m[1]: (int(m[2]) / dbu, int(m[3]) / dbu, m[4])
        for m in re.finditer(
            r'-\s+(\S+)\s+\S+[^;]*?\+\s+(?:FIXED|PLACED)\s*\(\s*(-?\d+)\s+(-?\d+)\s*\)\s+(\w+)\s*;',
            def_text,
            re.S,
        )
    }
    mismatches = []
    for name, want in placements.items():
        got = found.get(name)
        if got is None:
            mismatches.append({'instance': name, 'reason': 'instance not in DEF'})
        elif (
            abs(got[0] - want['location'][0]) > 1e-3
            or abs(got[1] - want['location'][1]) > 1e-3
            or got[2] != want['orientation']
        ):
            mismatches.append(
                {
                    'instance': name,
                    'reason': 'location/orientation differs',
                    'expected': [*want['location'], want['orientation']],
                    'actual': [got[0], got[1], got[2]],
                }
            )
    return {
        'status': 'FAIL' if mismatches or not placements else 'PASS',
        'checked': len(placements),
        'mismatches': mismatches,
    }


def qualification_status(result):
    """Require the final named checks, never arbitrary historical counters."""
    if result.get('integration', {}).get('status') == 'NOT AVAILABLE':
        return 'NOT AVAILABLE'  # the container transport cannot run this PDK: nothing was executed, nothing failed
    if (
        result.get('integration', {}).get('status') == 'FAIL'
        or result.get('dual_drc', {}).get('status') == 'FAIL'
    ):
        return 'FAIL'
    if (
        result.get('power_prediction_check', {}).get('status') == 'FAIL'
        or result.get('macro_placement_check', {}).get('status') == 'FAIL'
    ):
        return 'FAIL'
    metrics = result.get('evidence', {}).get('metrics', {})
    required = (
        'route__drc_errors',
        'magic__drc_error__count',
        'design__lvs_error__count',
        'design__power_grid_violation__count',
        'design__xor_difference__count',
    )
    final_counts = [metrics[k] for k in required if k in metrics]
    final_counts += [
        v for k, v in metrics.items() if k.startswith('design__power_grid_violation__count__net:')
    ]
    final_counts += [
        v for k, v in metrics.items() if 'lvs' in k.lower() and ('count' in k.lower() or 'error' in k.lower())
    ]
    if any(isinstance(v, (int, float)) and v > 0 for v in final_counts):
        return 'FAIL'
    sources = result.get('source_validation', [])
    if any(check.get('status') == 'FAIL' for check in sources):
        return 'FAIL'
    if (
        result.get('integration', {}).get('status') == 'PASS'
        and result.get('dual_drc', {}).get('status') == 'PASS'
        and all(k in metrics and metrics[k] == 0 for k in required)
        and all(v == 0 for v in final_counts)
        and sources
        and all(c.get('status') == 'PASS' for c in sources)
    ):
        return 'PASS'
    return 'PARTIAL'


def run_final_drc(gds, *, root, timeout, output_root=None, pdk=DEFAULT_PDK):
    """Give the real checker the requested budget; running work cannot pass."""
    from mg.output_paths import _artifact_path

    root = Path(root).resolve()
    gds = _artifact_path(gds, repository=root, authorized_root=output_root)
    if not isinstance(timeout, int) or timeout <= 0:
        raise ValueError('positive DRC timeout required')
    env = os.environ.copy()
    # Preserve an explicit operator override; otherwise large compositions get
    # the same engine budget as the containing qualification stage.
    env.setdefault('MG_KLAYOUT_TIMEOUT', str(timeout))
    command = [
        str(root / 'scripts/mg'),
        'verify',
        'drc',
        display_path(gds, root),
        '--pdk',
        pdk,
        '--wait-s',
        str(timeout),
    ]
    process = subprocess.run(command, capture_output=True, text=True, cwd=root, env=env, timeout=timeout + 30)
    result = json.loads(process.stdout)
    if result.get('status') == 'PASS' and process.returncode != 0:
        raise ValueError('checker exit code contradicts PASS')
    return result


def route_with_edge_bridges(command, outdir, run_tag, composition, timeout):
    """Generate PDN, apply checked edge geometry, then resume the normal flow."""
    commands = []
    prefix = container_path(outdir, root=REPO, outdir=outdir)
    pdn_tag = run_tag + '-pdn'
    index = 1
    while (outdir / 'runs' / pdn_tag).exists():
        index += 1
        pdn_tag = f'{run_tag}-pdn-{index}'
    pre = list(command)
    pre[pre.index('--to') + 1] = 'OpenROAD.GeneratePDN'
    pre[pre.index('--run-tag') + 1] = pdn_tag
    commands.append(pre)
    stage = _execute(pre, outdir / f'{pdn_tag}.log', timeout)
    if stage['status'] != 'PASS':
        return {**stage, 'commands': commands}
    state_path = next((outdir / 'runs' / pdn_tag).glob('*-openroad-generatepdn/state_out.json'))
    state = json.loads(state_path.read_text())
    source = state.get('odb')
    if not isinstance(source, str) or not source.startswith(prefix + '/'):
        raise ValueError('generated PDN database lies outside this run')
    local = container_output_path(source, outdir)
    if not local.is_file():
        raise ValueError('generated PDN database is missing')
    from mg.composition import pdn_settings

    config = dict(
        input_odb=source,
        output_odb=prefix + '/edge-bridged.odb',
        output_def=prefix + '/edge-bridged.def',
        report=prefix + '/edge-bridge-report.json',
        instances=[c['instance'] for c in composition['children'] if 'manifest' in c],
        settings=pdn_settings(composition.get('pdk', DEFAULT_PDK)),
        **{
            k: v
            for k, v in (composition.get('power_bridge') or {}).items()
            if k in ('min_column_um', 'edge_um')
        },
    )
    (outdir / 'edge_bridge.json').write_text(json.dumps(config, indent=2) + '\n')
    patch = command[: command.index(IMAGE) + 1] + ['openroad', '-exit', '-python', prefix + '/edge_bridge.py']
    commands.append(patch)
    checked = _execute(patch, outdir / f'{run_tag}-edge-bridge.log', min(timeout, 600))
    if checked['status'] != 'PASS':
        return {**checked, 'commands': commands}
    report = json.loads((outdir / 'edge-bridge-report.json').read_text())
    if report['status'] != 'PASS':
        return dict(status='FAIL', commands=commands, power_bridge=report)
    # Replace pre-bridge counters only after the actual patched DB was checked.
    # Carrying these stale counters makes LibreLane's checker fail even when
    # subsequent PSM reports every post-placement supply connected.
    previous = {
        k: v
        for k, v in state.get('metrics', {}).items()
        if k.startswith('design__power_grid_violation__count')
    }
    checked_nets = set(report.get('checked_nets', []))
    expected = {k.split('__net:', 1)[1] for k in previous if '__net:' in k}
    if not checked_nets or not expected <= checked_nets or report.get('failures'):
        raise ValueError('cannot refresh power metrics without complete actual network checks')
    report['previous_power_metrics'] = previous
    for key in previous:
        state['metrics'][key] = 0
    (outdir / 'edge-bridge-report.json').write_text(json.dumps(report, indent=2) + '\n')
    state.update(odb=config['output_odb'], **{'def': config['output_def']})
    initial = outdir / 'edge-bridge-state.json'
    initial.write_text(json.dumps(state, indent=2) + '\n')
    resumed = list(command)
    # Insert before the positional config; keep the original route endpoint.
    resumed = resumed[:-1] + [
        '--from',
        'Odb.RemovePDNObstructions',
        '--with-initial-state',
        prefix + '/' + initial.name,
        resumed[-1],
    ]
    commands.append(resumed)
    result = _execute(resumed, outdir / f'{run_tag}-route.log', timeout)
    return {**result, 'commands': commands, 'power_bridge': report}


# Supply geometry (size, Metal4 supply pins, Metal4 extent) of the two fixture
# macros as the generator emits it for the configurations below. Placement is
# NOT tabulated: every location is derived from the PDN grid and these pins by
# mg.pdn_bridge.align_location. A real run derives from the generated LEF
# instead and records whether this stand-in still agrees with it.
_COLUMN_LEF = """MACRO inverter
  SIZE 60.27 BY 83.01 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 1.695 2.345 3.695 81.365 ;
      POLYGON 3.815 81.965 1.575 81.965 1.575 1.745 3.815 1.745 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 10 1.705 56 3.705 ;
      POLYGON 56.015 3.825 30.815 3.825 30.815 4.305 30.255 4.305 30.255 3.825 9.405 3.825 9.405 1.585 56.015 1.585 ;
    END
  END vss
  OBS
    LAYER Metal4 ;
      RECT 4 4.4 56 82.125 ;
  END
END inverter
"""
_BAND_LEF = """MACRO inverter
  SIZE 60.27 BY 86.28 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 0.655 82.61 56.935 84.61 ;
      POLYGON 34.295 82.49 57.535 82.49 57.535 84.73 0.055 84.73 0.055 82.49 33.735 82.49 33.735 82.01 34.295 82.01 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 2.395 1.7 58.675 3.7 ;
      POLYGON 59.275 3.82 1.795 3.82 1.795 1.58 59.275 1.58 ;
    END
  END vss
  OBS
    LAYER Metal4 ;
      RECT 0 5 59.495 81 ;
  END
END inverter
"""
# Short VDD column (8 um, starts 8 um above the macro bottom) and a tall VSS column on the
# east edge, as `inverter_short_macro_config` generates them. The VDD column is too short to
# be sure of a same-net strap, so it is the pin the edge bridge exists for; VSS reaches a
# strap by itself. The Metal4 obstruction stands in for the macro's internal routing.
_SHORT_LEF = """MACRO inverter
  SIZE 60.27 BY 83.01 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER Metal4 ;
      RECT 1.695 8 3.695 16 ;
      POLYGON 3.815 16.005 1.575 16.005 1.575 7.675 3.815 7.675 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER Metal4 ;
      RECT 56.505 0.605 58.505 79.625 ;
      POLYGON 58.625 80.225 56.385 80.225 56.385 0.005 58.625 0.005 ;
    END
  END vss
  OBS
    LAYER Metal4 ;
      RECT 7.635 4.165 41.225 81.255 ;
  END
END inverter
"""
# Band spacing that fits no domain directly: the 86.28 um band macro made 9.1 um taller moves the VDD band
# up by 9.1 um, a 90 um band spacing (6 um modulo the 12 um strap pitch, between the avdd/vss strap offsets).
_FAR_LEF = (
    _BAND_LEF.replace('SIZE 60.27 BY 86.28', 'SIZE 60.27 BY 95.38')
    .replace('0.655 82.61 56.935 84.61', '0.655 91.31 56.935 93.31')
    .replace(
        '34.295 82.49 57.535 82.49 57.535 84.73 0.055 84.73 0.055 82.49 33.735 82.49 33.735 82.01 34.295 82.01',
        '30.815 91.19 57.535 91.19 57.535 93.43 0.055 93.43 0.055 91.19 30.255 91.19 30.255 90.71 30.815 90.71',
    )
    .replace('RECT 0 5 59.495 81 ;', 'RECT 0 5 59.495 90.1 ;')
)
# The short VDD column on Metal3: the supply pin is tied up through a Via3/Via4 stack.
_M3SHORT_LEF = _SHORT_LEF.replace(
    'LAYER Metal4 ;\n      RECT 1.695 8 3.695 16 ;\n      POLYGON 3.815 16.005 1.575 16.005 1.575 7.675 3.815 7.675 ;',
    'LAYER Metal3 ;\n      RECT 1.695 8 3.695 16 ;\n      POLYGON 3.815 11.995 4.295 11.995 4.295 12.555 3.815 12.555 3.815 16.005 1.575 16.005 1.575 7.675 3.815 7.675 ;',
)
# The column macro with its `in` signal pin on Metal5: macro Metal5 shapes trim the PDN straps.
_M5COL_LEF = _COLUMN_LEF.replace(
    '  OBS\n',
    '  PIN in\n    DIRECTION INPUT ;\n    PORT\n      LAYER Metal5 ;\n        RECT 29.245 79.385 30.745 80.885 ;\n    END\n  END in\n  OBS\n',
)
INVERTER_FIXTURE_LEFS = {
    'column': _COLUMN_LEF,
    'bands': _BAND_LEF,
    'short': _SHORT_LEF,
    'far': _FAR_LEF,
    'm3short': _M3SHORT_LEF,
    'm5col': _M5COL_LEF,
}
#: Stand-in supply geometry per PDK (GF180 above; sky130A below).
# sky130A stand-ins: the supply pins, size and PDN-pin-layer (physical met4) obstructions of the six macro variants as the
# generator emitted them for the sky130A macro configurations (ordinary guard ring, `integration.inverter` pin values) in
# outputs/sky130-port/librelane/cases/sky130-prepare. Layer names are physical (met4 = PDN pin layer = glayer met5, met3 = the layer
# below it). A real run derives from the generated LEF and records whether this stand-in still agrees with it.
_SKY130_COLUMN_LEF = """MACRO inverter
  SIZE 45.38 BY 59.1 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER met4 ;
      RECT 2.35 2.55 4.65 57.65 ;
      POLYGON 6.15 59.1 0.85 59.1 0.85 0.85 6.15 0.85 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER met4 ;
      RECT 7.5 2.35 37.5 4.65 ;
      POLYGON 38.45 6.15 6.55 6.15 6.55 0.85 38.45 0.85 ;
    END
  END vss
  OBS
    LAYER met4 ;
      POLYGON 27.71 42.5 17.67 42.5 17.67 40.5 27.71 40.5 ;
      POLYGON 27.71 17.8 17.67 17.8 17.67 15.8 27.71 15.8 ;
  END
END inverter
"""
_SKY130_BAND_LEF = """MACRO inverter
  SIZE 50 BY 64.2 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER met4 ;
      RECT 1.4 59.35 47.4 61.65 ;
      POLYGON 47.95 63.15 0.85 63.15 0.85 57.85 47.95 57.85 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER met4 ;
      RECT 1.4 2.35 47.4 4.65 ;
      POLYGON 47.95 6.15 0.85 6.15 0.85 0.85 47.95 0.85 ;
    END
  END vss
  OBS
    LAYER met4 ;
      POLYGON 30.02 44.4 19.98 44.4 19.98 42.4 30.02 42.4 ;
      POLYGON 30.02 21.6 19.98 21.6 19.98 19.6 30.02 19.6 ;
  END
END inverter
"""
_SKY130_SHORT_LEF = """MACRO inverter
  SIZE 45.38 BY 59.1 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER met4 ;
      RECT 2.5 8 4.5 16 ;
      POLYGON 6.15 17.55 0.85 17.55 0.85 6.55 6.15 6.55 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER met4 ;
      RECT 40.35 0.65 42.65 55.75 ;
      POLYGON 44.15 57.45 38.85 57.45 38.85 0 44.15 0 ;
    END
  END vss
  OBS
    LAYER met4 ;
      POLYGON 27.71 42.5 17.67 42.5 17.67 40.5 27.71 40.5 ;
      POLYGON 27.71 17.8 17.67 17.8 17.67 15.8 27.71 15.8 ;
  END
END inverter
"""
_SKY130_FAR_LEF = """MACRO inverter
  SIZE 50 BY 73.5 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER met4 ;
      RECT 1.4 68.85 47.4 71.15 ;
      POLYGON 47.95 72.65 0.85 72.65 0.85 67.35 47.95 67.35 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER met4 ;
      RECT 1.4 2.35 47.4 4.65 ;
      POLYGON 47.95 6.15 0.85 6.15 0.85 0.85 47.95 0.85 ;
    END
  END vss
  OBS
    LAYER met4 ;
      POLYGON 30.02 50.1 19.98 50.1 19.98 48.1 30.02 48.1 ;
      POLYGON 30.02 25.4 19.98 25.4 19.98 23.4 30.02 23.4 ;
  END
END inverter
"""
_SKY130_M3SHORT_LEF = """MACRO inverter
  SIZE 45.38 BY 59.1 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER met3 ;
      RECT 2.5 8 4.5 16 ;
      POLYGON 6.15 17.55 0.85 17.55 0.85 6.55 6.15 6.55 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER met4 ;
      RECT 40.35 0.65 42.65 55.75 ;
      POLYGON 44.15 57.45 38.85 57.45 38.85 0 44.15 0 ;
    END
  END vss
  OBS
    LAYER met4 ;
      POLYGON 27.71 42.5 17.67 42.5 17.67 40.5 27.71 40.5 ;
      POLYGON 27.71 17.8 17.67 17.8 17.67 15.8 27.71 15.8 ;
  END
END inverter
"""
_SKY130_M5COL_LEF = """MACRO inverter
  SIZE 45.38 BY 59.1 ;
  PIN vdd
    USE POWER ;
    PORT
      LAYER met4 ;
      RECT 2.35 2.55 4.65 57.65 ;
      POLYGON 6.15 59.1 0.85 59.1 0.85 0.85 6.15 0.85 ;
    END
  END vdd
  PIN vss
    USE GROUND ;
    PORT
      LAYER met4 ;
      RECT 7.5 2.35 37.5 4.65 ;
      POLYGON 38.45 6.15 6.55 6.15 6.55 0.85 38.45 0.85 ;
    END
  END vss
  PIN in
    DIRECTION INPUT ;
    PORT
      LAYER met4 ;
      RECT 27.05 53.85 28.95 55.75 ;
      POLYGON 26.45 56.35 26.45 53.25 28.95 53.25 28.95 56.35 ;
    END
  END in
  OBS
    LAYER met4 ;
      POLYGON 28.95 53.25 26.45 53.25 26.45 56.35 28.95 56.35 28.95 57.45 25.55 57.45 25.55 52.15 28.95 52.15 ;
      POLYGON 27.71 42.5 17.67 42.5 17.67 40.5 27.71 40.5 ;
      POLYGON 27.71 17.8 17.67 17.8 17.67 15.8 27.71 15.8 ;
  END
END inverter
"""
INVERTER_FIXTURE_LEFS_SKY130 = {
    'column': _SKY130_COLUMN_LEF,
    'bands': _SKY130_BAND_LEF,
    'short': _SKY130_SHORT_LEF,
    'far': _SKY130_FAR_LEF,
    'm3short': _SKY130_M3SHORT_LEF,
    'm5col': _SKY130_M5COL_LEF,
}
INVERTER_FIXTURE_LEFS_BY_PDK = {DEFAULT_PDK: INVERTER_FIXTURE_LEFS, 'sky130A': INVERTER_FIXTURE_LEFS_SKY130}


def inverter_fixture_lefs(pdk=DEFAULT_PDK):
    """The stand-in LEFs of the six macro variants for `pdk` (supply pins, size, Metal4-equivalent obstruction)."""
    integration_profile(pdk)
    if pdk not in INVERTER_FIXTURE_LEFS_BY_PDK:
        raise ValueError(f'no fixture LEFs recorded for {pdk}')
    return INVERTER_FIXTURE_LEFS_BY_PDK[pdk]


#: Edge-bridge selection used by the `short` macro: its 8 um VDD column counts as a bridgeable column.
INVERTER_BRIDGE_OPTIONS = {'min_column_um': 6.0, 'edge_um': 25.0}
#: Where the placement search starts: roughly core-centred. The aligner moves y
#: to the nearest position at which every supply pin contacts a same-net strap.
INVERTER_REQUEST_Y = 78.0
#: name -> (macro variant, orientations, x of u0/u1). `bands` has horizontal
#: Metal4 bands for BOTH supplies (the generator's default) and instances at
#: x positions no earlier fixture used; its y positions are derived like all others.
INVERTER_CASES = {
    'normal': ('column', ('N', 'N'), (50.0, 220.0)),
    'transformed': ('column', ('S', 'FS'), (50.0, 220.0)),
    'bands': ('bands', ('FN', 'S'), (47.3, 213.9)),
    # macro_power_bridges: the VDD column reaches no strap by itself and is extended to a
    # same-net Metal5 rail in the macro's edge band. N/FN bridge at the bottom edge,
    # S/FS (rotated, mirrored in y) at the top edge.
    'bridge': ('short', ('N', 'FN'), (50.0, 220.0)),
    'bridge_t': ('short', ('S', 'FS'), (50.0, 220.0)),
}


#: Cases added for the PDN generalisation (quarter turns, band spacing that needs bridging, Metal3 supply pins,
#: macro Metal5 shapes, other die sizes and strap pitches). name -> macro variant, orientations, x of u0/u1, die [w,h]
#: and composition `pdn` parameters. The original five stay in INVERTER_CASES (tuples) for their readers.
# Quarter-turn cases use x positions that were never scanned (the pdngen-only scans covered x = 41.5 .. 64): the partial-Via4 hazard
# that used to make some x positions fail the Magic/KLayout XOR (6 slivers, layer 41/0) is removed by the macro fence
# (pdn_bridge.macro_obstructions, PDN_OBSTRUCTIONS), not avoided by choosing x.
INVERTER_EXTRA_CASES = {
    'quarter': dict(macro='column', orientations=('W', 'E'), x=(81.7, 227.3)),
    'quarter_f': dict(macro='column', orientations=('FW', 'FE'), x=(88.4, 231.9)),
    'quarter_bridge': dict(macro='short', orientations=('W', 'FE'), x=(70.0, 222.0), bridges=True),
    'band_far': dict(macro='far', orientations=('N', 'FS'), x=(47.3, 213.9), bridges=True),
    'm3_short': dict(macro='m3short', orientations=('N', 'FN'), x=(50.0, 220.0), bridges=True),
    'm5_obs': dict(macro='m5col', orientations=('N', 'S'), x=(50.0, 220.0)),
    'alt_die': dict(macro='column', orientations=('N', 'FS'), x=(50.0, 200.0), die=(346.64, 325.36)),
    'alt_pitch': dict(
        macro='column',
        orientations=('S', 'N'),
        x=(60.0, 330.0),
        die=(520.0, 300.0),
        pdn=dict(
            hpitch=16.0,
            vpitch=16.0,
            hoffset=5.0,
            voffset=5.0,
            hwidth=2.0,
            vwidth=2.0,
            hspacing=2.0,
            vspacing=2.0,
            halo=1.5,
        ),
    ),
}
INVERTER_DEFAULT_DIE = (400.0, 240.0)


def inverter_case_specs(pdk=DEFAULT_PDK):
    """Every regression case as a dict: macro, orientations, x, die, pdn, bridges.

    The case table is one table for every PDK; only the die of `alt_die` is read from the PDK profile
    (`integration.inverter.alt_die_um`).
    """
    inverter = _inverter_values(pdk)
    specs = {
        n: dict(macro=v, orientations=o, x=x, die=INVERTER_DEFAULT_DIE, pdn=None, bridges=v == 'short')
        for n, (v, o, x) in INVERTER_CASES.items()
    }
    for name, spec in INVERTER_EXTRA_CASES.items():
        specs[name] = dict(dict(die=INVERTER_DEFAULT_DIE, pdn=None, bridges=False), **spec)
    specs['alt_die']['die'] = tuple(inverter['alt_die_um'])
    return specs


def _inverter_composition_skeleton(die=INVERTER_DEFAULT_DIE, pdk=DEFAULT_PDK):
    return dict(
        schema='mg.composition/1',
        name='inverter_regression',
        pdk=pdk,
        die_area=[0, 0, die[0], die[1]],
        ports=[
            dict(name=n, kind=k, direction=d)
            for n, k, d in (
                ('avdd_0', 'power', 'inout'),
                ('avdd_1', 'power', 'inout'),
                ('vss', 'ground', 'inout'),
                ('a', 'analog', 'input'),
                ('z', 'analog', 'output'),
            )
        ],
        nets=[dict(name='link', kind='analog')],
    )


def _bridge_x(grid, instance, bridges, span=12.0, step=0.5):
    """x nearest the request at which the instance can be placed so its VDD pin needs and gets a bridge.

    The bridge extension must not touch another net's Metal4 strap, which makes
    x (not only y) matter. The middle of the feasible x run nearest the request
    is returned, with its y.
    """
    from mg import pdn_bridge

    x0 = instance['location'][0]
    feasible = []
    for k in range(int(round(2 * span / step)) + 1):
        x = round(x0 - span + k * step, 3)
        try:
            pdn_bridge.align_location(
                grid,
                dict(instance, location=[x, instance['location'][1]]),
                bridges=bridges,
                require_bridge=True,
                step_um=0.05,
            )
        except pdn_bridge.PowerReachError:
            continue
        feasible.append(x)
    if not feasible:
        raise pdn_bridge.PowerReachError(f"no x within {span} um of {x0} lets {instance['name']} be bridged")
    runs, run = [], [feasible[0]]
    for a, b in zip(feasible, feasible[1:]):
        if b - a <= step + 1e-9:
            run.append(b)
        else:
            runs.append(run)
            run = [b]
    runs.append(run)
    best = min(runs, key=lambda r: min(abs(v - x0) for v in r))
    return round((best[0] + best[-1]) / 2 / 0.005) * 0.005


def _has_short_column(lef, layers=('Metal3', 'Metal4')):
    """Does a supply pin consist of a pin-layer or one-layer-below column shorter than two strap pitches (needs the x search)?"""
    for data in lef['pins'].values():
        if data['use'] in ('POWER', 'GROUND'):
            for layer, r in data['shapes']:
                if layer in layers and r[3] - r[1] > 2 * (r[2] - r[0]) and r[3] - r[1] < 24:
                    return True
    return False


def derive_inverter_locations(
    lef_text,
    orientations,
    x_positions=(50.0, 220.0),
    bridges=None,
    die=INVERTER_DEFAULT_DIE,
    pdn=None,
    search_x=None,
    pdk=DEFAULT_PDK,
):
    """Placement from the PDN grid and the macro's supply pins; no tabulated y.

    With `bridges` (the bridge-stage options) a short supply column must be one the
    bridge extends, so x is derived too (`search_x`, default: when the macro has a
    column shorter than a strap pitch); for bands any x works and only y is derived,
    requiring that some pin actually needs a bridge.
    """
    from mg import composition, pdn_bridge

    skeleton = _inverter_composition_skeleton(die, pdk)
    if pdn:
        skeleton['pdn'] = dict(pdn)
    nets = composition._ports(skeleton['ports'] + skeleton['nets'])
    grid = composition.pdn_grid_for(skeleton, nets)
    with composition.pdn_context(pdk):
        lef = pdn_bridge.parse_lef(lef_text)
        layers = pdn_bridge.active_settings()
        short_layers = (layers['lower_layer'], layers['pin_layer'])
        locations = []
        for i, (orientation, x) in enumerate(zip(orientations, x_positions)):
            instance = dict(
                name=f'u{i}',
                lef=lef,
                location=[x, INVERTER_REQUEST_Y],
                orientation=orientation,
                nets={'vdd': f'avdd_{i}', 'vss': 'vss'},
            )
            if bridges is not None and (
                search_x if search_x is not None else _has_short_column(lef, short_layers)
            ):
                x = _bridge_x(grid, instance, bridges)
                instance['location'] = [x, INVERTER_REQUEST_Y]
            locations.append(
                pdn_bridge.align_location(grid, instance, bridges=bridges, require_bridge=bridges is not None)
            )
    return locations


def inverter_regression_composition(
    manifest,
    orientations,
    *,
    macro='column',
    lef_text=None,
    x_positions=None,
    die=None,
    pdn=None,
    pdk=DEFAULT_PDK,
):
    """Connected two-domain fixture; the die stays fixed per case, locations are derived."""
    orientations = tuple(orientations)
    specs = inverter_case_specs(pdk)
    match = [
        spec for spec in specs.values() if spec['macro'] == macro and spec['orientations'] == orientations
    ]
    if not match:
        raise ValueError(
            'inverter regression requires N/N or S/FS (column macro), FN/S (bands macro), N/FN, S/FS (short-column macro) '
            'or one of the extra cases '
            + ', '.join(
                f"{n}: {s['macro']} {'/'.join(s['orientations'])}" for n, s in INVERTER_EXTRA_CASES.items()
            )
        )
    spec = match[0]
    if x_positions is None:
        x_positions = spec['x']
    die = tuple(die or spec['die'])
    pdn = pdn if pdn is not None else spec['pdn']
    bridges = INVERTER_BRIDGE_OPTIONS if spec['bridges'] else None
    locations = derive_inverter_locations(
        lef_text or inverter_fixture_lefs(pdk)[macro],
        orientations,
        x_positions,
        bridges,
        die=die,
        pdn=pdn,
        pdk=pdk,
    )
    cfg = _inverter_composition_skeleton(die, pdk)
    if pdn:
        cfg['pdn'] = dict(pdn)
    if bridges:
        cfg['macro_power_bridges'] = True
        cfg['power_bridge'] = dict(bridges)
    cfg['children'] = [
        dict(
            instance=f'u{i}',
            manifest=manifest,
            connections={
                'vdd': f'avdd_{i}',
                'vss': 'vss',
                'in': 'a' if i == 0 else 'link',
                'out': 'link' if i == 0 else 'z',
            },
            # The macro manifest carries no signal kind for in/out; the
            # composition requires an explicit one (no implicit defaults).
            pin_kinds={'in': 'analog', 'out': 'analog'},
            placement={'location': locations[i], 'orientation': orientation},
        )
        for i, orientation in enumerate(orientations)
    ]
    return cfg


def inverter_regression_macro_config(pdk=DEFAULT_PDK):
    """Pad-grid pins: `in` on the non-default N edge, `out` on E (as in the fixture manifest).

    `vdd` moves to the W edge: a vertical Metal4 column spanning the macro height
    crosses every same-net Metal5 strap, so its contact does not depend on the
    strap phase. The VSS band is shortened to x 10..56 um so it does not collide
    with that column at the bottom-left corner. The VSS band is horizontal: its
    contact is what the derived placement (derive_inverter_locations) secures.
    """
    inv = _inverter_values(pdk)
    return {
        'guardring': integration_profile(pdk).integration['guardring'],
        'pin_grid': {'pitch': 2.0, 'origin': 0.0},
        'pins': {
            'in': {'direction': 'input', 'edge': 'N', 'layer': inv['signal_pin_glayer']},
            'out': {'direction': 'output', 'edge': 'E', 'layer': inv['signal_pin_glayer']},
            'vdd': {'edge': 'W'},
            'vss': dict({'edge': 'S'}, **inv['vss_pin']),
        },
    }


def inverter_short_macro_config(pdk=DEFAULT_PDK):
    """Short VDD column on the west edge (8 um, starting 8 um above the bottom) and a tall VSS column on the east edge.

    VDD cannot be sure of a same-net strap: it needs the edge bridge, whose
    rail must lie between the macro bottom (or top) and the column.
    """
    inv = _inverter_values(pdk)
    return {
        'guardring': integration_profile(pdk).integration['guardring'],
        'pin_grid': {'pitch': 2.0, 'origin': 0.0},
        'pins': {
            'in': {'direction': 'input', 'edge': 'N', 'layer': inv['signal_pin_glayer']},
            'out': {'direction': 'output', 'edge': 'E', 'layer': inv['signal_pin_glayer']},
            'vdd': {'edge': 'W', 'offset': 12.0, 'height': 8.0, 'width': 2.0},
            'vss': {'edge': 'E'},
        },
    }


def inverter_far_macro_config(pdk=DEFAULT_PDK):
    """The band macro 9.1 um taller: a 90 um VDD/VSS band spacing, 6 um modulo the 12 um strap pitch.

    No strap phase reaches both bands directly (avdd_0 and vss straps are 3.3 um apart, avdd_1 and vss
    -3.3 um), so one band of each instance is tied to a rail by a band bridge.
    """
    cfg = inverter_band_macro_config(pdk)
    cfg['outline'] = inverter_band_outline(pdk, far=True)
    return cfg


def inverter_m3short_macro_config(pdk=DEFAULT_PDK):
    """The short VDD column of `short`, but one layer below the PDN pin layer (Metal3 on GF180): contacted through a via stack bridge."""
    cfg = inverter_short_macro_config(pdk)
    cfg['pins']['vdd']['layer'] = _inverter_values(pdk)['lower_pin_glayer']
    return cfg


def inverter_m5col_macro_config(pdk=DEFAULT_PDK):
    """The column macro with its `in` signal pin on the PDN strap layer (Metal5 on GF180): macro shapes there trim the PDN straps.

    gLayout cannot draw physical met5 on sky130A, so there the pin sits on the PDN pin layer (physical met4,
    `integration.inverter.strap_pin_adapted`): an adapted case that still puts macro metal on a PDN layer.
    """
    cfg = inverter_regression_macro_config(pdk)
    cfg['pins']['in'] = dict(cfg['pins']['in'], layer=_inverter_values(pdk)['strap_pin_glayer'])
    return cfg


def inverter_band_outline(pdk=DEFAULT_PDK, far=False):
    """Fixed macro outline [width, height] of the band macro (or the `far` band macro) for `pdk`.

    GF180 pins the tuned heights (86.28 / 95.38 um) in its profile. A PDK without them derives the height from
    the same congruence rule: the VDD band centre sits `S` above the VSS band centre; an upright macro reaches
    avdd_0 + vss when S is congruent to -(strap width + spacing) modulo the strap pitch, and `far` uses S congruent
    to half a pitch, which fits no domain for both bands. The height is S plus the generator's band-to-edge margin
    (`band_margin_um`), at least `band_min_height_um`.
    """
    inv = _inverter_values(pdk)
    explicit = inv['far_outline_um' if far else 'band_outline_um']
    if explicit:
        return list(explicit)
    pdn = integration_profile(pdk).integration['librelane']['views2_pdn']
    pitch = float(pdn['PDN_HPITCH'])
    step = float(pdn.get('PDN_HWIDTH', 1.6)) + float(pdn.get('PDN_HSPACING', 1.7))
    margin, floor = float(inv['band_margin_um']), float(inv['band_min_height_um'])
    n = 1
    while True:
        spacing = (n + 0.5) * pitch if far else n * pitch - step
        height = spacing + margin
        if height >= floor:
            return [float(inv['band_width_um']), round(height, 2)]
        n += 1


def inverter_band_macro_config(pdk=DEFAULT_PDK):
    """Horizontal Metal4 bands for BOTH supplies (the generator's default VDD north, VSS south).

    The fixed outline height 86.28 um puts the VDD band 80.9 um above the VSS
    band: congruent to -3.3 um modulo the 12 um PDN pitch, the offset between an
    avdd_0 strap and its neighbouring vss strap. An upright macro then reaches
    avdd_0 + vss, a rotated or mirrored-in-y one avdd_1 + vss (two domains need
    mirrored instances); a band spacing that fits neither is rejected up front.
    """
    inv = _inverter_values(pdk)
    return {
        'guardring': integration_profile(pdk).integration['guardring'],
        'pin_grid': {'pitch': 2.0, 'origin': 0.0},
        'outline': inverter_band_outline(pdk),
        'pins': {
            'in': {'direction': 'input', 'edge': 'N', 'layer': inv['signal_pin_glayer']},
            'out': {'direction': 'output', 'edge': 'E', 'layer': inv['signal_pin_glayer']},
        },
    }


def inverter_regression_router_config(pdk=DEFAULT_PDK):
    """GF180: Metal1-Metal4 policy of examples/configs/routing-m4.json, Metal4 rails. sky130A: the profile policy
    (glayer met2..met5, rails on glayer met5 = physical met4, the PDN pin layer). Layer names are glayer names."""
    from mg.router import RouterConfig

    router = _inverter_values(pdk)['router']
    return RouterConfig(
        device_connection_layers=list(router['device_connection_layers']),
        routing_layers=list(router['routing_layers']),
        access_layer=router['access_layer'],
        supply_rail_layer=router['supply_rail_layer'],
        verbosity=0,
    )


def _local_container_available():
    """Never pull an image or send project data to a remote Docker endpoint.

    Returns (available, reason); the reason names the missing piece.
    """
    try:
        endpoint = subprocess.run(
            ['docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}'],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout.strip()
    except FileNotFoundError:
        return False, 'container runtime not found: docker is not installed'
    except subprocess.CalledProcessError:
        return False, 'container runtime not usable: docker context inspect failed'
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f'container runtime unavailable: {exc}'
    endpoint = os.environ.get('DOCKER_HOST', endpoint)
    if not endpoint.startswith('unix://'):
        return False, 'qualification requires a local Unix Docker endpoint'
    try:
        subprocess.run(['docker', 'image', 'inspect', IMAGE], capture_output=True, timeout=15, check=True)
    except subprocess.CalledProcessError:
        return False, f'LibreLane image {IMAGE} is not present locally; it is not pulled automatically'
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f'LibreLane image check failed: {exc}'
    return True, ''


REQUIRED_PDK_FILES = (
    'libs.tech/magic/gf180mcuD.tech',
    'libs.tech/magic/gf180mcuD.magicrc',
    'libs.tech/netgen/gf180mcuD_setup.tcl',
)


def required_pdk_files(pdk=DEFAULT_PDK):
    """The Magic/netgen files of `pdk` the integration legs read."""
    profile = integration_profile(pdk)
    return (profile.tech_file_rel, profile.extraction_file_rel, profile.lvs_file_rel)


def _pdk_available(pdk_name=DEFAULT_PDK):
    """Report the PDK files the Magic/netgen legs read (read-only check)."""
    pdk = pdk_install_path(pdk_name)
    label = 'GF180' if pdk_name == DEFAULT_PDK else pdk_name
    if not pdk.is_dir():
        return False, f'{label} PDK directory is missing: {pdk.name}'
    missing = [rel for rel in required_pdk_files(pdk_name) if not (pdk / rel).is_file()]
    if missing:
        return False, f'{label} PDK files missing: {", ".join(missing)}'
    return True, ''


def inverter_regression_availability(pdk=DEFAULT_PDK):
    available, reason = _local_container_available()
    if available:
        available, reason = _pdk_available(pdk)
    return {'status': 'PASS' if available else 'NOT AVAILABLE', 'reason': reason, 'image': IMAGE}


def _macro_lef_text(macro_files, variant, pdk=DEFAULT_PDK):
    """(LEF text, source): the generated LEF; the fixture stand-in only for stubbed macros without views."""
    lef = macro_files.get('lef')
    if lef and Path(lef).is_file():
        return Path(lef).read_text(), 'generated'
    return inverter_fixture_lefs(pdk)[variant], 'fixture'


def _macro_lef_agrees_with_fixture(lef_text, variant, pdk=DEFAULT_PDK):
    """Does the generated LEF still have the supply geometry the unit-test stand-in encodes?"""
    from mg import pdn_bridge
    from mg.composition import pdn_context

    with pdn_context(pdk):  # parsing honours the PDK's polygon rules
        lef = pdn_bridge.parse_lef(lef_text)
        fixture = pdn_bridge.parse_lef(inverter_fixture_lefs(pdk)[variant])

    def pins(parsed):
        return {
            n: sorted((layer, [round(v, 3) for v in rect]) for layer, rect in p['shapes'])
            for n, p in parsed['pins'].items()
            if p['use'] in ('POWER', 'GROUND')
        }

    return lef['size'] == fixture['size'] and pins(lef) == pins(fixture)


def run_inverter_regression(outdir, timeout=7200, prepare_only=False, cases=None, pdk=DEFAULT_PDK):
    """Generate fresh checked macros and run the pinned native integrations.

    `cases` selects from the case table (default: all) and `pdk` selects the technology
    (the same 13 cases on gf180mcuD and sky130A). prepare_only stops after
    macro generation and composition validation; it never executes LibreLane and
    its status can only be NOT RUN.
    """
    import hashlib
    from mg.pipeline import spice_to_gds_with_checks

    integration_profile(pdk)
    specs = inverter_case_specs(pdk)
    names = list(cases or specs)
    if not names or any(n not in specs for n in names):
        raise ValueError(f'cases must be chosen from {sorted(specs)}')
    outdir = _output_destination(outdir, repository=REPO)
    outdir.mkdir(parents=True, exist_ok=True)
    result = (
        inverter_regression_availability() if pdk == DEFAULT_PDK else inverter_regression_availability(pdk)
    )
    result.update(cases={}, analog_timing='NOT RUN', prepare_only=bool(prepare_only), pdk=pdk)
    report = outdir / 'inverter-regression.json'
    if result['status'] == 'NOT AVAILABLE' and not prepare_only:
        report.write_text(json.dumps(result, indent=2) + '\n')
        return result
    source = (REPO / _inverter_values(pdk)['netlist']).read_text()
    result['source_sha256'] = hashlib.sha256(source.encode()).hexdigest()
    macro_configs = {
        'column': inverter_regression_macro_config,
        'bands': inverter_band_macro_config,
        'short': inverter_short_macro_config,
        'far': inverter_far_macro_config,
        'm3short': inverter_m3short_macro_config,
        'm5col': inverter_m5col_macro_config,
    }
    macro_configs = {variant: (lambda make=make: make(pdk)) for variant, make in macro_configs.items()}
    macros = {}
    result['macro'] = {}
    for variant in dict.fromkeys(specs[n]['macro'] for n in names):
        macro = spice_to_gds_with_checks(
            source,
            outdir=str(outdir / ('macro' if variant == 'column' else f'macro-{variant}')),
            pdk=pdk,
            router_config=inverter_regression_router_config(pdk),
            macro_config=macro_configs[variant](),
        )
        macros[variant] = macro
        result['macro'][variant] = {'all_pass': macro.get('all_pass'), 'validation': macro.get('macro')}
    # Single-macro layout kept at the legacy key for report readers.
    result['macro_all_pass'] = all(
        m.get('all_pass') and (m.get('macro') or {}).get('status') == 'PASS' for m in macros.values()
    )
    if not result['macro_all_pass']:
        result['status'] = 'FAIL'
        report.write_text(json.dumps(result, indent=2, default=str) + '\n')
        return result
    manifests = {v: Path(m['views'].files['manifest']) for v, m in macros.items()}
    result['manifest_sha256'] = {v: hashlib.sha256(p.read_bytes()).hexdigest() for v, p in manifests.items()}

    def case_composition(name):
        spec = specs[name]
        variant, orientations, x_positions = spec['macro'], spec['orientations'], spec['x']
        lef_text, lef_source = _macro_lef_text(macros[variant]['views'].files, variant, pdk)
        composition = inverter_regression_composition(
            display_path(manifests[variant]),
            orientations,
            macro=variant,
            lef_text=lef_text,
            x_positions=x_positions,
            die=spec['die'],
            pdn=spec['pdn'],
            pdk=pdk,
        )
        info = {
            'macro': variant,
            'orientations': list(orientations),
            'die': list(spec['die']),
            'pdn': spec['pdn'],
            'derived_locations': [c['placement']['location'] for c in composition['children']],
            'lef_source': lef_source,
            'fixture_lef_matches': _macro_lef_agrees_with_fixture(lef_text, variant, pdk),
        }
        if variant == 'm5col' and _inverter_values(pdk)['strap_pin_adapted']:
            info['adapted'] = (
                'signal pin on the PDN pin layer, not the strap layer: gLayout cannot draw physical met5; '
                'macro metal on a PDN layer still trims the straps'
            )
        return composition, info

    if prepare_only:
        from mg.composition import validate_composition

        for name in names:
            composition, info = case_composition(name)
            cfg = outdir / (name + '-composition.json')
            cfg.write_text(json.dumps(composition, indent=2) + '\n')
            validate_composition(composition, root=REPO)
            result['cases'][name] = {
                'status': 'NOT RUN',
                'composition': display_path(cfg),
                'validated': True,
                **info,
            }
        result['status'] = 'NOT RUN'
        result['issue'] = 'configuration prepared and validated; the LibreLane flow was not executed'
    else:
        # The fixture requires local, read-only bind mounts; no streamed transport.
        previous = os.environ.get('MG_CONTAINER_TRANSPORT')
        os.environ['MG_CONTAINER_TRANSPORT'] = 'bind'
        try:
            for name in names:
                case_dir = outdir / name
                composition, info = case_composition(name)
                cfg = outdir / (name + '-composition.json')
                cfg.write_text(json.dumps(composition, indent=2) + '\n')
                try:
                    main(
                        [
                            '--composition',
                            display_path(cfg),
                            '--outdir',
                            str(case_dir),
                            '--timeout',
                            str(timeout),
                        ]
                        + (['--pdk', pdk] if pdk != DEFAULT_PDK else [])
                    )
                except ValueError as exc:
                    # A refused configuration (e.g. unreachable supply) is a FAIL with its message.
                    case_dir.mkdir(parents=True, exist_ok=True)
                    (case_dir / 'qualification.json').write_text(
                        json.dumps(
                            {'status': 'FAIL', 'issue': f'composition refused before the flow: {exc}'},
                            indent=2,
                        )
                        + '\n'
                    )
                report_path = case_dir / 'qualification.json'
                if report_path.is_file():
                    case = json.loads(report_path.read_text())
                else:
                    # A native run that writes no report is a failure, never a pass.
                    case = {'status': 'FAIL', 'issue': 'qualification report missing after native run'}
                final = case.get('final_gds', {}).get('path')
                if final:
                    import gdstk

                    library = gdstk.read_gds(str(artifact_input(REPO, final)))
                    bounds = [cell.bounding_box() for cell in library.top_level()]
                    die = specs[name]['die']
                    inside = bool(bounds) and all(
                        b is not None
                        and b[0][0] >= -1e-6
                        and b[0][1] >= -1e-6
                        and b[1][0] <= die[0] + 1e-6
                        and b[1][1] <= die[1] + 1e-6
                        for b in bounds
                    )
                    case['outline'] = {'status': 'PASS' if inside else 'FAIL', 'bounds': bounds}
                    if not inside:
                        case['status'] = 'FAIL'
                else:
                    case['outline'] = {'status': 'NOT RUN'}
                    if case['status'] == 'PASS':
                        case['status'] = 'FAIL'
                case_dir.mkdir(parents=True, exist_ok=True)
                report_path.write_text(json.dumps(case, indent=2) + '\n')
                result['cases'][name] = {
                    'status': case['status'],
                    'report': display_path(case_dir / 'qualification.json'),
                    'outline': case['outline'],
                    **info,
                }
            statuses = {c['status'] for c in result['cases'].values()}
            result['status'] = (
                'PASS'
                if statuses == {'PASS'}
                else 'NOT AVAILABLE'
                if statuses == {'NOT AVAILABLE'}
                else 'FAIL'
            )
        finally:
            if previous is None:
                os.environ.pop('MG_CONTAINER_TRANSPORT', None)
            else:
                os.environ['MG_CONTAINER_TRANSPORT'] = previous
    report.write_text(json.dumps(result, indent=2, default=str) + '\n')
    return result


def _qualification_parser():
    """Describe the mutually exclusive qualification inputs and execution options."""
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument(
        '--manifest', action='append', help='repository-relative .views.json path; repeat for N macros'
    )
    inputs.add_argument(
        '--inverter-regression',
        action='store_true',
        help='fresh checked inverter native integrations (13 cases: column, bands, bridges, quarter turns, Metal3 pin, PDN-layer pin, other die and pitch) on the selected --pdk',
    )
    inputs.add_argument('--rtl-config', help='repository-relative mg.rtl/1 clocked RTL design')
    inputs.add_argument('--composition', help='repository-relative mg.composition/1 JSON')
    parser.add_argument(
        '--outdir', help='explicit output destination; default is a unique run under output_root'
    )
    parser.add_argument('--top-verilog', help='repository-relative connected top Verilog')
    parser.add_argument(
        '--supply-map', help='repository-relative JSON mapping instances/supply pins to top nets'
    )
    parser.add_argument(
        '--inverter-cases',
        nargs='+',
        choices=sorted(inverter_case_specs()),
        help='with --inverter-regression: run only these cases (default all)',
    )
    parser.add_argument(
        '--pdk',
        choices=SUPPORTED_PDKS,
        help='technology (default: gf180mcuD, or the composition\'s own pdk); a composition must name the same PDK',
    )
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument(
        '--refresh-only',
        action='store_true',
        help='refresh views from recorded evidence without rerunning EDA',
    )
    parser.add_argument(
        '--to', dest='to_step', help='stop at a LibreLane step; partial runs never pass qualification'
    )
    parser.add_argument('--orientations', nargs='+', choices=['N', 'S', 'FN', 'FS'])
    parser.add_argument('--timeout', type=int, default=7200)
    return parser


def _resolve_inputs(args, parser):
    """Validate source paths and resolve the child manifests before touching outputs."""
    from mg.composition import local_path

    extra_paths = [value for value in (args.top_verilog, args.supply_map) if value]
    if any(Path(value).is_absolute() for value in extra_paths):
        parser.error('source RTL and supply-map paths must be repository-relative')
    manifests = [local_path(REPO, value, generated_root=output_root()) for value in (args.manifest or [])]
    composition = None
    if args.composition:
        from mg.composition import validate_composition

        if args.top_verilog or args.supply_map or args.orientations or args.refresh_only:
            parser.error('composition owns RTL, supplies and placement; separate overrides are forbidden')
        composition = json.loads(local_path(REPO, args.composition, generated_root=output_root()).read_text())
        if args.pdk and composition.get('pdk') != args.pdk:
            parser.error(f"--pdk {args.pdk} differs from the composition's pdk {composition.get('pdk')}")
        validate_composition(composition, root=REPO)
        manifests = [
            local_path(REPO, c['manifest'], generated_root=output_root())
            for c in composition['children']
            if 'manifest' in c
        ]
    if args.refresh_only and args.rtl_config:
        parser.error('RTL requires a fresh implementation')
    return manifests, composition


def _librelane_command(outdir, pdk, pdk_name, case, to_step):
    """Build an isolated invocation with a fresh run tag and one writable output mount."""
    # Repo is read-only; nested bind gives only this output subtree writes.
    prefix = container_path(outdir, root=REPO, outdir=outdir)
    run_tag = 'qualification'
    attempt = 1
    while (outdir / 'runs' / run_tag).exists():
        attempt += 1
        run_tag = f'qualification-{attempt}'
    mounts = ['-v', f'{REPO}:/work:ro']
    if not outdir.is_relative_to(REPO) and outdir.is_relative_to(output_root()):
        mounts += ['-v', f'{output_root()}:/generated:ro']
    mounts += ['-v', f'{outdir}:{prefix}:rw', '-v', f'{pdk}:/pdk/{pdk_name}:ro']
    # Nix's librelane launcher prepends its bundled Magic to PATH even
    # when the selected local image supplies a PDK-compatible build.
    launcher = ['python3', '-m', 'librelane'] if IMAGE.startswith('sha256:') else ['librelane']
    command = [
        'docker',
        'run',
        '--rm',
        '--security-opt',
        'label=disable',
        '--network',
        'none',
        '--user',
        f'{os.getuid()}:{os.getgid()}',
        *mounts,
        '-w',
        prefix,
        '-e',
        'HOME=/tmp',
        IMAGE,
        *launcher,
        '--manual-pdk',
        '--pdk-root',
        '/pdk',
        '--pdk',
        pdk_name,
        '--scl',
        json.loads(Path(case['config']).read_text())['STD_CELL_LIBRARY'],
        '--jobs',
        '2',
        '--run-tag',
        run_tag,
        '--condensed',
    ]
    if to_step:
        command += ['--to', to_step]
    command += [prefix + '/config.json']
    return command, prefix, run_tag, attempt


def _implement_case(result, args, outdir, pdk_name, profile, composition):
    """Run LibreLane and retain the commands for all implementation and LVS stages."""
    case = result["case"]
    pdk = pdk_install_path(pdk_name)
    if not pdk.is_dir():
        name = "GF180" if pdk_name == DEFAULT_PDK else pdk_name
        raise ValueError(f"{name} PDK directory is unavailable")
    compatibility = prepare_container_magic(outdir, pdk, name=pdk_name)
    if compatibility:
        cfg_path = Path(case['config'])
        cfg = json.loads(cfg_path.read_text())
        cfg.update(MAGICRC=compatibility['container_rcfile'], MAGIC_TECH=compatibility['container_techfile'])
        cfg_path.write_text(json.dumps(cfg, indent=2, sort_keys=True) + '\n')
        result['magic_compatibility'] = compatibility
    command, prefix, run_tag, attempt = _librelane_command(outdir, pdk, pdk_name, case, args.to_step)
    result['run_tag'] = run_tag
    # Run physical implementation first, then normalize only the DEF
    # representation before both stream-out engines read it. Source PDK,
    # macro GDS and routed OpenDB remain immutable.
    result['commands'] = []
    config_path = prefix + '/config.json'
    # The command prefix is complete except its optional stage/config.
    if args.to_step:
        execution = _execute(
            command,
            outdir / ('librelane.log' if attempt == 1 else f'librelane-{attempt}.log'),
            args.timeout,
        )
        result['commands'].append(command)
        result['integration'] = {
            **execution,
            'status': 'PARTIAL'
            if execution['status'] == 'PASS'
            else 'NOT AVAILABLE'
            if execution['status'] == 'NOT AVAILABLE'
            else 'FAIL',
        }
    else:
        route_command = command[:-1] + ['--to', 'OpenROAD.IRDropReport', config_path]
        if composition is not None and composition.get('macro_power_bridges'):
            route = route_with_edge_bridges(route_command, outdir, run_tag, composition, args.timeout)
            result['commands'] += route.pop('commands')
            result['power_bridge'] = route.pop('power_bridge', {'status': 'FAIL'})
        else:
            route = _execute(route_command, outdir / f'{run_tag}-route.log', args.timeout)
            result['commands'].append(route_command)
        result['integration'] = route
        if route['status'] == 'PASS':
            try:
                state_path = next((outdir / 'runs' / run_tag).glob('*-openroad-irdropreport/state_out.json'))
                state = json.loads(state_path.read_text())
                source_path = state['def']
                source_def = container_output_path(source_path, outdir)
                normalized, evidence = normalize_special_pin_origins(source_def.read_text())
                normalized_path = outdir / f'{run_tag}-absolute-pins.def'
                normalized_path.write_text(normalized)
                evidence['source_def'] = display_path(source_def)
                evidence['normalized_def'] = display_path(normalized_path)
                evidence_path = outdir / f'{run_tag}-def-normalization.json'
                evidence_path.write_text(json.dumps(evidence, indent=2, sort_keys=True) + '\n')
                result['def_normalization'] = {**evidence, 'report': display_path(evidence_path)}
                pairs = overlapping_via_hazards(
                    source_def.read_text(), profile.integration['pdn_layers']['via_prefix']
                )
                result['pdn_via_hazard'] = {
                    'status': 'FAIL' if pairs else 'PASS',
                    'pairs': [list(map(list, p)) for p in pairs[:5]],
                    'count': len(pairs),
                    'scope': 'diagnostic: non-identical overlapping PDN Via4 pairs explain Magic/KLayout XOR slivers on layer 41/0',
                }
                if composition is not None:
                    configured = json.loads(Path(case['config']).read_text())['MACROS']
                    result['macro_placement_check'] = verify_macro_placement(
                        source_def.read_text(),
                        {
                            name: dict(location=item['location'], orientation=item['orientation'])
                            for entry in configured.values()
                            for name, item in entry['instances'].items()
                        },
                    )
                state['def'] = container_path(normalized_path, root=REPO, outdir=outdir)
                resumed_state = outdir / f'{run_tag}-streamout-state.json'
                resumed_state.write_text(json.dumps(state, indent=2) + '\n')
                resumed_command = list(command[:-1])
                run_tag = run_tag + '-streamout'
                resumed_command[resumed_command.index('--run-tag') + 1] = run_tag
                resumed_command += [
                    '--from',
                    'Magic.StreamOut',
                    '--to',
                    'Magic.SpiceExtraction',
                    '--with-initial-state',
                    container_path(resumed_state, root=REPO, outdir=outdir),
                    config_path,
                ]
                result['run_tag'] = run_tag
                result['commands'].append(resumed_command)
                result['integration'] = _execute(resumed_command, outdir / f'{run_tag}.log', args.timeout)
                if result['integration']['status'] == 'PASS':
                    extraction_state_path = next(
                        (outdir / 'runs' / run_tag).glob('*-magic-spiceextraction/state_out.json')
                    )
                    extraction_state = json.loads(extraction_state_path.read_text())
                    native_spice = extraction_state.get('spice')
                    raw_spice = container_output_path(native_spice, outdir)
                    normalization = normalize_container_pnp(raw_spice, outdir, pdk, run_tag, pdk_name)
                    result['pnp_normalization'] = normalization
                    normalized_spice = Path(normalization['normalized_path'])
                    extraction_state['spice'] = container_path(normalized_spice, root=REPO, outdir=outdir)
                    extracted_state_path = outdir / f'{run_tag}-lvs-state.json'
                    extracted_state_path.write_text(json.dumps(extraction_state, indent=2) + '\n')
                    lvs_command = list(command[:-1])
                    run_tag = run_tag + '-lvs'
                    lvs_command[lvs_command.index('--run-tag') + 1] = run_tag
                    lvs_command += [
                        '--from',
                        'Checker.IllegalOverlap',
                        '--with-initial-state',
                        container_path(extracted_state_path, root=REPO, outdir=outdir),
                        config_path,
                    ]
                    result['commands'].append(lvs_command)
                    result['run_tag'] = run_tag
                    result['integration'] = _execute(lvs_command, outdir / f'{run_tag}.log', args.timeout)
            except (ValueError, KeyError, StopIteration, OSError) as exc:
                result['integration'] = {'status': 'FAIL', 'reason': f'DEF normalization failed: {exc}'}


def _collect_evidence(result, args, outdir, pdk_name, composition):
    """Check the final stream-out, timing and analog connectivity for this run only."""
    run_tag = result['run_tag']
    current_tags = [cmd[cmd.index('--run-tag') + 1] for cmd in result['commands'] if '--run-tag' in cmd]
    result['run_tags'] = current_tags
    result['evidence'] = _metrics_evidence(outdir, current_tags)
    result['power_prediction_check'] = verify_power_prediction(
        outdir, current_tags, result.get('power_prediction')
    )
    # Preserve and independently check the actual primary stream-out.
    # Some open_pdks builds provide no LibreLane KLayout runset, so MG's
    # installed foundry deck supplies the independent KLayout sign-off.
    final_gds = list((outdir / 'runs' / run_tag / 'final' / 'gds').glob('*.gds'))
    if not args.to_step and len(final_gds) == 1:
        import hashlib

        final_hash = hashlib.sha256(final_gds[0].read_bytes()).hexdigest()
        result['final_gds'] = {'path': display_path(final_gds[0]), 'sha256': final_hash}
        try:
            dual = run_final_drc(
                final_gds[0], root=REPO, timeout=args.timeout, output_root=outdir, pdk=pdk_name
            )
            (outdir / 'dual_drc.json').write_text(json.dumps(dual, indent=2, sort_keys=True) + '\n')
            result['dual_drc'] = {
                'status': dual['status'],
                'metrics': dual.get('metrics', {}),
                'artifacts': dual.get('artifacts', {}),
                'report': display_path(outdir / 'dual_drc.json'),
            }
            if hashlib.sha256(final_gds[0].read_bytes()).hexdigest() != final_hash:
                result['dual_drc']['status'] = 'FAIL'
                result['dual_drc']['reason'] = 'GDS changed during sign-off'
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            result['dual_drc'] = {'status': 'FAIL', 'reason': str(exc)}
    else:
        result['dual_drc'] = {'status': 'NOT RUN', 'reason': 'complete primary stream-out is absent'}
    result['status'] = qualification_status(result)
    if args.rtl_config:
        from mg.agent.handlers.ams import sta_report

        result['physical_status'] = result['status']
        sta = sta_report(outdir / 'runs' / run_tag / 'final' / 'metrics.json')
        result['digital_sta'] = sta
        if result['status'] == 'PASS' and sta['status'] != 'PASS':
            result['status'] = 'FAIL'
    if composition is not None and result['status'] == 'PASS':
        from mg.composite_bundle import publish_composite

        try:
            manifest = publish_composite(
                composition,
                result,
                root=REPO,
                outdir=outdir / (result['run_tag'] + '-macro-bundle'),
                output_root=outdir,
            )
            result['macro_manifest'] = display_path(manifest)
            result['analog_policy'] = {
                'status': 'PASS',
                'scope': 'post-route analog and supply edges preserved',
            }
        except ValueError as exc:
            result['analog_policy'] = {'status': 'FAIL', 'reason': str(exc)}
            result['status'] = 'FAIL'


def main(argv=None):
    """Validate inputs, prepare the case, and optionally run physical qualification."""
    parser = _qualification_parser()
    args = parser.parse_args(argv)
    if args.inverter_regression:
        destination = args.outdir or new_run_directory('inverter-integration', 'qualification')
        result = run_inverter_regression(
            destination,
            args.timeout,
            prepare_only=args.prepare_only,
            cases=args.inverter_cases,
            pdk=args.pdk or DEFAULT_PDK,
        )
        print(json.dumps(result, default=str))
        return (
            0 if result['status'] == 'PASS' else 3 if result['status'] in ('NOT AVAILABLE', 'NOT RUN') else 1
        )
    manifests, composition = _resolve_inputs(args, parser)
    if args.refresh_only:
        verdicts = [refresh_views(p) for p in manifests]
        status = 'PASS' if all(v['status'] == 'PASS' for v in verdicts) else 'FAIL'
        print(
            json.dumps(
                {'status': status, 'manifests': [display_path(p) for p in manifests], 'validation': verdicts}
            )
        )
        return 0 if status == 'PASS' else 1
    # Record revalidation independently; stale views cannot obtain PASS merely
    # because a later top-level process accepted their file paths.
    pdk_name = composition['pdk'] if composition is not None else (args.pdk or DEFAULT_PDK)
    profile = integration_profile(pdk_name)
    source_checks = [revalidate_manifest(p) for p in manifests]
    top_verilog = inside_root(REPO, args.top_verilog) if args.top_verilog else None
    supply_map = json.loads(inside_root(REPO, args.supply_map).read_text()) if args.supply_map else None
    outdir = (
        _output_destination(args.outdir, repository=REPO)
        if args.outdir is not None
        else new_run_directory('macro-integration', 'qualification')
    )
    if args.rtl_config:
        from mg.rtl import prepare_rtl, read_design, PDK

        if args.top_verilog or args.supply_map or args.orientations or pdk_name != PDK:
            parser.error('RTL configuration owns the top, supplies, PDK and floorplan')
        if read_design(REPO, args.rtl_config)[0]["pdk"] != PDK:
            parser.error("Use scripts/mg rtl generate for IHP RTL configurations")
        case = prepare_rtl(REPO, args.rtl_config, outdir)
        source_checks = [dict(status='PASS', scope='RTL input snapshot', sha256=case['rtl_sha256'])]
    elif composition is not None:
        from mg.composition import prepare_composition
        from mg.pdn_bridge import PowerReachError

        try:
            case = prepare_composition(composition, root=REPO, outdir=outdir)
        except PowerReachError as exc:
            # Refused before any flow ran (unreachable pin or predicted PDN-0179 channel): report it, do not start LibreLane.
            outdir.mkdir(parents=True, exist_ok=True)
            refused = {
                'status': 'FAIL',
                'issue': str(exc),
                'power_reach': {
                    'status': 'FAIL',
                    'unreached': [
                        {
                            k: v
                            for k, v in f.items()
                            if k
                            in (
                                'instance',
                                'pin',
                                'net',
                                'reason',
                                'gap_um',
                                'nearest_strap',
                                'edge',
                                'shape',
                                'nearest_safe_location',
                            )
                        }
                        for f in exc.findings
                    ],
                },
                'integration': {'status': 'NOT RUN'},
            }
            (outdir / 'qualification.json').write_text(json.dumps(refused, indent=2, sort_keys=True) + '\n')
            print(
                json.dumps(
                    {
                        'status': 'FAIL',
                        'report': display_path(outdir / 'qualification.json'),
                        'issue': str(exc),
                    }
                )
            )
            return 1
    else:
        case = prepare_case(
            manifests,
            outdir,
            root=REPO,
            orientations=args.orientations,
            top_verilog=top_verilog,
            supply_map=supply_map,
            pdk=pdk_name,
        )
        unreached = case['power_reach'].get('unreached') or []
        channels = case['power_reach'].get('channels') or []
        if (unreached or channels) and not args.prepare_only:
            # Same rule as compositions: do not start LibreLane for a supply that will not connect
            # or a core-edge channel (PDN-0179) that pdngen cannot be trusted to repair.
            lines = '; '.join(
                [f"{f['instance']}/{f['pin']} (net {f['net']}): {f['reason']}" for f in unreached]
                + [f['message'] for f in channels]
            )
            refused = {
                'status': 'FAIL',
                'issue': (
                    'macro supply pin(s) will not reach the top-level PDN; '
                    if unreached
                    else 'PDN channel repair (PDN-0179) is predicted to fail; '
                )
                + 'the flow was not started: '
                + lines,
                'power_reach': case['power_reach'],
                'integration': {'status': 'NOT RUN'},
            }
            (outdir / 'qualification.json').write_text(json.dumps(refused, indent=2, sort_keys=True) + '\n')
            print(
                json.dumps(
                    {
                        'status': 'FAIL',
                        'report': display_path(outdir / 'qualification.json'),
                        'issue': refused['issue'],
                    }
                )
            )
            return 1
    result = {
        'status': 'NOT RUN',
        'case': case,
        'source_validation': source_checks,
        'integration': {'status': 'NOT RUN'},
        'image': IMAGE,
    }
    result['power_prediction'] = case.get('power_reach')
    if not args.prepare_only:
        _implement_case(result, args, outdir, pdk_name, profile, composition)
        _collect_evidence(result, args, outdir, pdk_name, composition)
    report = outdir / 'qualification.json'
    report.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    print(
        json.dumps(
            {'status': result['status'], 'report': display_path(report), 'integration': result['integration']}
        )
    )
    return (
        0
        if result['status'] == 'PASS' or args.prepare_only
        else 3
        if result['status'] == 'NOT AVAILABLE'
        else 1
    )


if __name__ == '__main__':
    raise SystemExit(main())
