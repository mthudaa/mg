"""Real RTL executes firmware; behavioral analog stimuli are explicitly scoped."""
import shutil
import subprocess
from pathlib import Path
import pytest

ROOT=Path(__file__).resolve().parents[1]


def test_assembler_labels_ranges_and_instruction_contract():
    from mg.mcu8 import assemble, OPCODES
    image=assemble('LDI 255\nSTA 0xf1\nloop: SUBI 1\nJNZ loop\nHALT')
    assert image[:5]==[0x10ff,0x30f1,0x5001,0xb002,0xe000]
    assert len(image)==256 and len(OPCODES)==15
    for bad in ('LDI 256','JMP nowhere','x: NOP\nx: HALT','BOGUS 1'):
        with pytest.raises(ValueError):assemble(bad)


def test_committed_rom_matches_firmware_source_and_scalar_interface():
    from mg.mcu8 import assemble,rom_verilog,system_wrapper
    project=ROOT/'projects/ams_mcu8'
    assert (project/'rtl/mcu8_rom.sv').read_text()==rom_verilog(assemble((project/'firmware/demo.asm').read_text()))
    assert (project/'rtl/mcu8_firmware.sv').read_text()==system_wrapper()


@pytest.mark.skipif(not shutil.which('verilator'),reason='Verilator required')
def test_sar_real_controller_all_codes_reset_busy_and_latency():
    tb=ROOT/'projects/ams_mcu8/tb/sar_tb.sv'
    assert tb.is_file(),'SAR RTL/testbench not implemented'
    out=ROOT/'outputs/ams_mcu8/digital/sar';out.mkdir(parents=True,exist_ok=True)
    cmd=['verilator','--binary','--timing','--assert','-Wno-fatal','--top-module','sar_tb',
         '--Mdir',str(out/'obj'),str(ROOT/'projects/ams_mcu8/rtl/sar4.sv'),str(tb)]
    built=subprocess.run(cmd,capture_output=True,text=True,timeout=180)
    (out/'build.log').write_text(built.stdout+built.stderr)
    assert built.returncode==0,built.stderr[-2000:]
    ran=subprocess.run([str(out/'obj/Vsar_tb')],capture_output=True,text=True,timeout=30,cwd=out)
    (out/'run.log').write_text(ran.stdout+ran.stderr)
    assert ran.returncode==0,ran.stdout+ran.stderr
    assert '16 ADC codes PASS' in ran.stdout


@pytest.mark.skipif(not shutil.which('verilator'),reason='Verilator required')
def test_cpu_instruction_and_mmio_execution():
    tb=ROOT/'projects/ams_mcu8/tb/mcu_tb.sv'
    assert tb.is_file(),'CPU RTL/testbench not implemented'
    out=ROOT/'outputs/ams_mcu8/digital/mcu';out.mkdir(parents=True,exist_ok=True)
    cmd=['verilator','--binary','--timing','--assert','-Wno-fatal','--top-module','mcu_tb',
         '--Mdir',str(out/'obj'),*[str(ROOT/'projects/ams_mcu8/rtl'/n) for n in ('cpu8.sv','mcu8.sv')],str(tb)]
    built=subprocess.run(cmd,capture_output=True,text=True,timeout=180)
    (out/'build.log').write_text(built.stdout+built.stderr)
    assert built.returncode==0,built.stderr[-2000:]
    ran=subprocess.run([str(out/'obj/Vmcu_tb')],capture_output=True,text=True,timeout=30,cwd=out)
    (out/'run.log').write_text(ran.stdout+ran.stderr)
    assert ran.returncode==0,ran.stdout+ran.stderr
    assert 'CPU and MMIO PASS' in ran.stdout


@pytest.mark.skipif(not shutil.which('verilator'),reason='Verilator required')
def test_demo_firmware_sweeps_all_codes_with_actual_cpu_and_sar():
    tb=ROOT/'projects/ams_mcu8/tb/system_tb.sv'
    assert tb.is_file(),'firmware/system testbench not implemented'
    out=ROOT/'outputs/ams_mcu8/digital/system';out.mkdir(parents=True,exist_ok=True)
    sources=[ROOT/'projects/ams_mcu8/rtl'/n for n in ('cpu8.sv','mcu8.sv','mcu8_rom.sv','sar4.sv')]
    command=['verilator','--binary','--timing','--assert','-Wno-fatal','--top-module','system_tb',
             '--Mdir',str(out/'obj'),*map(str,sources),str(tb)]
    r=subprocess.run(command,capture_output=True,text=True,timeout=180)
    (out/'build.log').write_text(r.stdout+r.stderr);assert r.returncode==0,r.stderr[-1500:]
    r=subprocess.run([str(out/'obj/Vsystem_tb')],capture_output=True,text=True,timeout=30)
    (out/'run.log').write_text(r.stdout+r.stderr)
    assert r.returncode==0,r.stdout+r.stderr
    assert 'Firmware16code loopback PASS' in r.stdout


@pytest.mark.skipif(not shutil.which('verilator'),reason='Verilator required')
def test_scalar_physical_wrapper_runs_all_firmware_codes():
    out=ROOT/'outputs/ams_mcu8/digital/scalar-system';out.mkdir(parents=True,exist_ok=True)
    tb=ROOT/'projects/ams_mcu8/tb/scalar_system_tb.sv'
    cmd=['verilator','--binary','--timing','--assert','-Wno-fatal','--top-module','scalar_system_tb',
         '--Mdir',str(out/'obj'),*[str(ROOT/'projects/ams_mcu8/rtl'/f'{n}.sv') for n in ('cpu8','mcu8','mcu8_rom','mcu8_firmware','sar4')],str(tb)]
    built=subprocess.run(cmd,capture_output=True,text=True,timeout=180)
    (out/'build.log').write_text(built.stdout+built.stderr)
    assert built.returncode==0,built.stderr[-1500:]
    ran=subprocess.run([str(out/'obj/Vscalar_system_tb')],capture_output=True,text=True,timeout=30)
    (out/'run.log').write_text(ran.stdout+ran.stderr)
    assert ran.returncode==0,ran.stdout+ran.stderr
    assert 'Scalar firmware16codes PASS' in ran.stdout
