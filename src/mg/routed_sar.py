"""Expose analog boundaries of the exact mapped four-bit SAR controller."""

from pathlib import Path
import collections
import json
import re

from mg.composition import digest
from mg.output_paths import _artifact_path, _artifact_view, _output_destination, _display_path


def derive_routed_sar(manifest, functional_library, *, root, outdir, output_root=None):
    root = Path(root).resolve()
    manifest = _artifact_path(manifest, repository=root, authorized_root=output_root)
    library = _artifact_path(functional_library, repository=root, authorized_root=output_root)
    outdir = _output_destination(outdir, repository=root)
    data = json.loads(manifest.read_text())
    if data.get('pdk') != 'gf180mcuD' or data.get('kind') != 'composite':
        raise ValueError('expected GF180 composite manifest')
    pnl = _artifact_view(manifest, data['files']['pnl'])
    if digest(pnl) != data['hashes']['pnl']:
        raise ValueError('powered netlist hash differs from manifest')
    source = pnl.read_text()
    pattern = r'(?m)^ (ams_\w+)\s+(u_(?:cmp|hold|slice[0-3]))\s*\(([\s\S]*?)\);\n'
    removed = []
    portmaps = {}
    for match in re.finditer(pattern, source):
        cell, name, body = match.groups()
        if name in portmaps:
            raise ValueError('duplicate analog boundary instance')
        ports = dict(re.findall(r'\.(\w+)\s*\(\s*([^()]*)\)', body))
        removed.append(dict(cell=cell, instance=name, ports=ports))
        portmaps[name] = ports
    if set(portmaps) != {'u_cmp', 'u_hold', *[f'u_slice{i}' for i in range(4)]}:
        raise ValueError('complete six-instance analog boundary missing')
    if (
        portmaps['u_cmp'].get('out') != 'cmp'
        or portmaps['u_hold'].get('sample') != 'sample'
        or any(portmaps[f'u_slice{i}'].get('code') != f'trial{i}' for i in range(4))
    ):
        raise ValueError('analog feedback boundary differs from qualified interface')
    body = re.sub(pattern, '', source)
    body = body[body.index(');') + 2 :]
    if len(re.findall(r'\bendmodule\b', body)) != 1:
        raise ValueError('expected one mapped controller module')

    def replace(pattern, replacement):
        nonlocal body
        body, count = re.subn(pattern, replacement, body)
        if count != 1:
            raise ValueError('unexpected mapped controller boundary declaration')

    for name in ('ain', 'vref'):
        replace(r'(?m)^ input ' + name + r';$', f" wire {name} = 1'b0;")
    for name, value in (('avdd', 1), ('dvdd', 1), ('vss', 0)):
        replace(r'(?m)^ inout ' + name + r';$', f" wire {name} = 1'b{value};")
    for i in range(4):
        replace(r'(?m)^ output data' + str(i) + r';$', f' wire data{i};')
    for name in ('cmp', 'sample'):
        replace(r'(?m)^ wire ' + name + r';\n', '')
    head = '''// Exact mapped controller, with explicit analog feedback boundary.
module post_sar(clk,rst_n,start,cmp,busy,done,ready,sample,trial,data);
 input cmp;
 output sample;
 output [3:0] trial,data;
 assign trial={trial3,trial2,trial1,trial0};
 assign data={data3,data2,data1,data0};
'''
    derived = head + body
    cells = r'(?m)^ (gf180mcu_as_sc_mcu7t3v3__\w+)\s+(\S+)\s*\(([\s\S]*?)\);'
    original = list(re.finditer(cells, source))
    retained = list(re.finditer(cells, derived))
    if not retained or [m[0] for m in original] != [m[0] for m in retained]:
        raise ValueError('mapped digital instance blocks changed or missing')
    models = {m[1]: m[2] for m in re.finditer(r'\bmodule\s+(\w+)\s*\((.*?)\);', library.read_text(), re.S)}
    intentional = []
    for m in retained:
        cell, name, ports = m.groups()
        if cell not in models:
            raise ValueError('functional model missing for ' + cell)
        expected = set(re.findall(r'\b(?:input|output|inout)\s+(\w+)', models[cell]))
        actual = {pin for pin, net in re.findall(r'\.(\w+)\s*\(\s*([^()]*)\)', ports) if net.strip()}
        missing = expected - actual
        if not missing:
            continue
        if (name.startswith('clkload') and missing == {'Y'}) or (
            cell.endswith('__tap_2') and missing == {'VNW', 'VPW'}
        ):
            intentional.append(dict(instance=name, cell=cell, missing_ports=sorted(missing)))
        else:
            raise ValueError(f'unconnected functional model ports: {name}: {sorted(missing)}')
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / 'post_sar.sv'
    path.write_text(derived)
    metadata = dict(
        source_pnl=_display_path(pnl, root),
        source_pnl_sha256=digest(pnl),
        functional_library=_display_path(library, root),
        functional_library_sha256=digest(library),
        derived_sha256=digest(path),
        removed_analog_instances=removed,
        preserved_standard_cell_instances=len(retained),
        intentional_unused_ports=intentional,
        cell_classes=dict(collections.Counter(m[1] for m in retained)),
        timing='zero-delay functional GLS; no SDF',
    )
    (outdir / 'derivation.json').write_text(json.dumps(metadata, indent=2) + '\n')
    return dict(source=str(path), library=str(library), top='post_sar', metadata=metadata)
