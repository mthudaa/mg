"""Expose analog feedback while preserving a source-bound mapped MCU netlist.

Derivation proves source identity, not physical qualification or routed timing.
The caller must separately qualify the parent and supply the matching ADC child.
"""

from pathlib import Path
import json
import re

from mg.composition import digest
from mg.output_paths import _artifact_path, _artifact_view, _output_destination, _display_path
from mg.routed_sar import derive_routed_sar


def derive_routed_mcu(
    parent_pnl, parent_sha256, controller_manifest, functional_library, *, root, outdir, output_root=None
):
    root = Path(root).resolve()
    pnl = _artifact_path(parent_pnl, repository=root, authorized_root=output_root)
    outdir = _output_destination(outdir, repository=root)
    if digest(pnl) != parent_sha256:
        raise ValueError('parent powered netlist hash differs')
    source = pnl.read_text()
    macro_pattern = r'(?m)^ (\w+)\s+(u_adc|u_dac|u_reference)\s*\(([\s\S]*?)\);\n'
    matches = list(re.finditer(macro_pattern, source))
    if len(matches) != 3 or {m[2] for m in matches} != {'u_adc', 'u_dac', 'u_reference'}:
        raise ValueError('complete three-macro analog boundary missing')
    adc = next(m for m in matches if m[2] == 'u_adc')

    def port_map(match):
        pairs = re.findall(r'\.(\w+)\s*\(\s*([^()]*)\)', match[3])
        ports = dict(pairs)
        if len(pairs) != len(ports) or not all(n.strip() for n in ports.values()):
            raise ValueError('duplicate or empty macro boundary port')
        return ports

    adc_ports = port_map(adc)
    dac_ports = port_map(next(m for m in matches if m[2] == 'u_dac'))
    if not {f'code{i}' for i in range(4)} <= dac_ports.keys():
        raise ValueError('DAC boundary code pins missing')
    expected = {
        'clk',
        'rst_n',
        'start',
        'busy',
        'done',
        'ready',
        'ain',
        'vref',
        'avdd',
        'dvdd',
        'vss',
        *[f'data{i}' for i in range(4)],
    }
    if set(adc_ports) != expected or not all(n.strip() for n in adc_ports.values()):
        raise ValueError('ADC boundary port contract differs')
    child = _artifact_path(controller_manifest, repository=root, authorized_root=output_root)
    child_data = json.loads(child.read_text())
    if adc[1] != child_data['cell']:
        raise ValueError('parent ADC cell differs from controller source')
    sar = derive_routed_sar(
        child, functional_library, root=root, outdir=outdir / 'controller', output_root=output_root
    )
    bindings = {p: adc_ports[p] for p in ('clk', 'rst_n', 'start', 'busy', 'done', 'ready')}
    bindings.update(cmp='cmp', sample='sample', trial='trial', data='adc_data')
    replacement = ' post_sar u_adc (' + ', '.join(f'.{p}({n})' for p, n in bindings.items()) + ');\n'
    body = re.sub(macro_pattern, lambda m: replacement if m[2] == 'u_adc' else '', source)
    body = body[body.index(');') + 2 :]
    if len(re.findall(r'\bendmodule\b', body)) != 1:
        raise ValueError('expected one mapped MCU module')
    # Retain scalar digital top ports. Analog and physical supply ports become
    # defined constants only in this functional model; no analog behavior claimed.
    for name, value, direction in [
        ('ain', 0, 'input'),
        ('vref', 0, 'output'),
        ('dac_out', 0, 'output'),
        ('avdd', 1, 'inout'),
        ('dvdd', 1, 'inout'),
        ('vss', 0, 'inout'),
    ]:
        body, count = re.subn(r'(?m)^ ' + direction + ' ' + name + r';$', f" wire {name} = 1'b{value};", body)
        if count != 1:
            raise ValueError('unexpected mapped MCU port ' + name)
    declarations = re.findall(r'(?m)^ (input|output) (\w+);$', body)
    original_ports = [name for _, name in declarations]
    for name in ('adc_start', 'adc_ready', 'adc_busy', 'adc_done'):
        body, count = re.subn(r'(?m)^ wire ' + name + r';\n', '', body)
        if count != 1:
            raise ValueError('unexpected MCU feedback net ' + name)
    extra = [
        'cmp',
        'sample',
        'trial',
        'dac_code',
        'adc_data',
        'adc_start',
        'adc_ready',
        'adc_busy',
        'adc_done',
    ]
    header = 'module post_mcu(' + ','.join(original_ports + extra) + ');\n'
    header += ' input cmp;\n output sample;\n output [3:0] trial,dac_code,adc_data;\n output adc_start,adc_ready,adc_busy,adc_done;\n'
    header += ' assign dac_code={' + ','.join(dac_ports[f'code{i}'] for i in range(3, -1, -1)) + '};\n'
    for i in range(4):
        header += f' assign {adc_ports[f"data{i}"]}=adc_data[{i}];\n'
    derived = header + body
    cells = r'(?m)^ (gf180mcu_as_sc_mcu7t3v3__\w+)\s+(\S+)\s*\(([\s\S]*?)\);'
    original = list(re.finditer(cells, source))
    retained = list(re.finditer(cells, derived))
    if not original or [m[0] for m in original] != [m[0] for m in retained]:
        raise ValueError('mapped parent standard-cell instances changed')
    library = Path(sar['library'])
    models = {m[1]: m[2] for m in re.finditer(r'\bmodule\s+(\w+)\s*\((.*?)\);', library.read_text(), re.S)}
    for m in retained:
        cell, name, ports = m.groups()
        if cell not in models:
            raise ValueError('functional model missing for ' + cell)
        expected = set(re.findall(r'\b(?:input|output|inout)\s+(\w+)', models[cell]))
        actual = {p for p, n in re.findall(r'\.(\w+)\s*\(\s*([^()]*)\)', ports) if n.strip()}
        missing = expected - actual
        if missing and not (
            (name.startswith('clkload') and missing == {'Y'})
            or (cell.endswith('__tap_2') and missing == {'VNW', 'VPW'})
        ):
            raise ValueError(f'unconnected functional model ports: {name}: {sorted(missing)}')
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / 'post_mcu.sv'
    path.write_text(derived)
    metadata = dict(
        source_pnl=_display_path(pnl, root),
        source_pnl_sha256=parent_sha256,
        derived_sha256=digest(path),
        controller=sar['metadata'],
        preserved_parent_standard_cells=len(retained),
        removed_macros=[m[2] for m in matches],
        physical_status='NOT RUN',
        timing='zero-delay functional GLS; no SDF',
        limitations=[
            'Ideal comparator and sample/hold model required',
            'No analog or physical qualification implied',
        ],
    )
    (outdir / 'derivation.json').write_text(json.dumps(metadata, indent=2) + '\n')
    return dict(
        source=str(path), controller=sar['source'], library=str(library), top='post_mcu', metadata=metadata
    )


def qualify_mapped_firmware(
    parent_pnl, parent_sha256, controller_manifest, functional_library, *, root, outdir, output_root=None
):
    """Execute the actual mapped firmware/SAR with an explicitly ideal analog loop."""
    import subprocess

    root = Path(root).resolve()
    outdir = _output_destination(outdir, repository=root)
    derived = derive_routed_mcu(
        parent_pnl,
        parent_sha256,
        controller_manifest,
        functional_library,
        root=root,
        outdir=outdir / 'derived',
        output_root=output_root,
    )
    gpio_inputs = ',\n'.join(f'.gpio_in{i}(1\'b{int(i % 2 == 1)})' for i in range(8))
    gpio_outputs = ',\n'.join(
        f'.gpio_{group}{i}(gpio_{group}[{i}])' for group in ('out', 'oe') for i in range(8)
    )
    bench = (
        '''`timescale 1ns/1ps
module mapped_system_tb;
 reg clk=0,rst_n=0;
 always #500 clk=~clk;
 wire fault,halted,sample,adc_start,adc_busy,adc_done,adc_ready;
 wire [3:0] trial,dac_code,adc_data;
 wire [7:0] gpio_out,gpio_oe;
 reg [3:0] held=0;
 wire cmp=held>=trial;
 post_mcu dut(.clk(clk),.rst_n(rst_n),.fault(fault),.halted(halted),
 .cmp(cmp),.sample(sample),.trial(trial),.dac_code(dac_code),.adc_data(adc_data),
 .adc_start(adc_start),.adc_busy(adc_busy),.adc_done(adc_done),.adc_ready(adc_ready),
'''
        + gpio_inputs
        + ',\n'
        + gpio_outputs
        + ''');
 always @(negedge sample) if(rst_n)held=dac_code;
 integer cycles=0,expected=0;
 reg [7:0] previous=0;
 initial begin #100;rst_n=1;end
 always @(negedge clk) if(rst_n)begin
   cycles=cycles+1;
   assert(!fault && !halted)else $fatal(1,"mapped firmware trapped");
   if(gpio_out!=previous && gpio_out[7])begin
     assert(gpio_oe==8'hff && gpio_out[3:0]==4'(expected))
       else $fatal(1,"mapped loopback expected%0d got%0d",expected,gpio_out[3:0]);
     $display("CODE %0d GPIO %0h CYCLES %0d",expected,gpio_out,cycles);
     previous=gpio_out;expected=expected+1;
     if(expected==16)begin $display("Mapped firmware16codes PASS; ideal analog loopback");$finish;end
   end
   if(cycles>50000)$fatal(1,"mapped firmware timeout");
 end
endmodule
'''
    )
    tb = outdir / 'mapped_system_tb.sv'
    tb.write_text(bench)
    command = [
        'verilator',
        '--binary',
        '--timing',
        '--assert',
        '-Wno-fatal',
        '--top-module',
        'mapped_system_tb',
        '--Mdir',
        str(outdir / 'obj'),
        derived['source'],
        derived['controller'],
        derived['library'],
        str(tb),
    ]
    build = subprocess.run(command, capture_output=True, text=True, timeout=300)
    (outdir / 'build.log').write_text(build.stdout + build.stderr)
    if build.returncode:
        raise RuntimeError('mapped MCU compilation failed: ' + build.stderr[-1500:])
    run = subprocess.run([str(outdir / 'obj/Vmapped_system_tb')], capture_output=True, text=True, timeout=120)
    (outdir / 'run.log').write_text(run.stdout + run.stderr)
    codes = [int(n) for n in re.findall(r'^CODE (\d+) ', run.stdout, re.M)]
    passed = run.returncode == 0 and codes == list(range(16)) and 'firmware16codes PASS' in run.stdout
    result = dict(
        status='PASS' if passed else 'FAIL',
        code_count=len(codes),
        codes=codes,
        scope='mapped MCU and mapped SAR; ideal analog loopback; zero-delay GLS',
        pdk='gf180mcuD',
        clock_hz=1000000,
        testbench_sha256=digest(tb),
        derivation=derived['metadata'],
        limitations=[
            'No analog transient qualification',
            'No SDF or extracted timing qualification',
            'Parent physical status qualified separately',
        ],
    )
    (outdir / 'qualification.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def qualify_mcu_bundle(manifest, functional_library, *, root, outdir, output_root=None):
    """Run mapped firmware only after validating the actual parent/child views."""
    from mg.composite_bundle import validate_composite_bundle

    root = Path(root).resolve()
    outdir = _output_destination(outdir, repository=root)
    manifest = _artifact_path(manifest, repository=root, authorized_root=output_root)
    data = json.loads(manifest.read_text())
    if data.get('cell') != 'ams_mcu8':
        raise ValueError('expected ams_mcu8 MCU bundle')
    check = validate_composite_bundle(manifest, root=root, output_root=output_root)
    if check['status'] != 'PASS':
        raise ValueError('MCU bundle failed revalidation: ' + str(check['issues']))
    controllers = []
    for child in data.get('children', []):
        path = _artifact_path(child['manifest'], repository=root, authorized_root=output_root)
        d = json.loads(path.read_text())
        if d.get('cell') == 'ams_adc4':
            controllers.append(path)
    if len(controllers) != 1:
        raise ValueError('MCU requires one source-bound ADC controller')
    pnl = _artifact_view(manifest, data['files']['pnl'])
    result = qualify_mapped_firmware(
        pnl,
        data['hashes']['pnl'],
        controllers[0],
        functional_library,
        root=root,
        outdir=outdir,
        output_root=output_root,
    )
    result['physical_source'] = dict(
        manifest=_display_path(manifest, root), sha256=digest(manifest), status='PASS'
    )
    (Path(outdir) / 'qualification.json').write_text(json.dumps(result, indent=2) + '\n')
    return result
