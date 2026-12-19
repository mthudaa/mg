"""Closed-loop GF180 PLL bench using ngspice XSPICE and the project RTL."""

import math
import shutil
import subprocess


def lock_window(edges_ns, stop_us):
    """Score three complete reference periods with one feedback edge each."""
    start = (stop_us - 3) * 1000
    stop = stop_us * 1000
    edges = [e for e in edges_ns if start <= e < stop]
    feedback = [e for e in edges_ns[7::8] if start <= e < stop]
    offsets = [e - start - 500 - i * 1000 for i, e in enumerate(feedback)]
    frequency = (len(edges) - 1) * 1e9 / (edges[-1] - edges[0]) if len(edges) > 1 else 0
    ok = len(offsets) == 3 and max(map(abs, offsets)) <= 50 and abs(frequency - 8e6) <= 8e4
    return dict(
        status="PASS" if ok else "FAIL",
        frequency_hz=frequency,
        phase_error_ns=list(map(abs, offsets)),
        signed_phase_ns=offsets,
        feedback_edges=len(feedback),
        stop_us=stop_us,
    )


def compile_controller(root, directory):
    """Use packed vectors so C++ port sorting cannot swap UPB and DOWN."""
    rtl = (root / "projects/ams8/rtl/pll.sv").read_text()
    wrapper = """`timescale 1ps/1ps
module loopctrl(input wire [2:0] stim, output wire [1:0] drive);
  pll_control dut(stim[2],stim[1],stim[0],5'd8,drive[1],drive[0]);
endmodule
"""
    (directory / "loopctrl.v").write_text(wrapper + rtl)
    with (directory / "compile.log").open("w") as log:
        build = subprocess.run(
            ["ngspice", "vlnggen", "--", "--top-module", "loopctrl", "loopctrl.v"],
            cwd=directory,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=120,
        )
    library = directory / "loopctrl.so"
    if build.returncode or not library.is_file():
        raise RuntimeError("ngspice vlnggen failed, see compile.log")
    return library


def transient(deck, point, outdir):
    from mg.analysis import Testbench

    corner, supply, temp = point
    directory = outdir / "loop"
    directory.mkdir()
    shutil.copyfile(outdir.parent / "loopctrl.so", directory / "loopctrl.so")
    threshold = supply / 2
    bridge = f"""
Vref ref 0 PULSE(0 {supply} 499.975n 50p 50p 499.95n 1u)
Vreset rst 0 PWL(0 0 9.975n 0 10.025n {supply})
.model sense adc_bridge(in_low={threshold} in_high={threshold} rise_delay=1p fall_delay=1p)
Asense [ref rst osc] [reference reset clk] sense
.model control d_cosim simulation="./loopctrl"
Actrl [reference reset clk] [incb dec] control
.model drive dac_bridge(out_low=0 out_high={supply} t_rise=50p t_fall=50p)
Adrive [incb dec] [upb down] drive
.options method=gear
.save v(osc) v(upb) v(down)
"""
    probes = ["osc", "upb", "down"]
    tb = Testbench(
        deck,
        "pll_path",
        pdk="gf180mcuD",
        corner=corner,
        supplies={"vss": 0},
        sources={"vdd": f"PWL(0 0 5n {supply})"},
        loads={"osc": "10f"},
        probes=probes,
        temp=temp,
        extra_lines=bridge.splitlines(),
        workdir=str(directory),
    )
    result = tb.run(
        ["set num_threads=1", "tran 1n 24u", "wrdata tran.dat v(osc) v(upb) v(down)"],
        analysis="tran",
        x_name="time",
        probes=probes,
        datfile="tran.dat",
    )
    if not result.ok or not result.x or result.x[-1] < 23.99999e-6:
        raise ValueError("truncated PLL transient")
    t = [x * 1e9 for x in result.x]
    v, upb, down = map(result.get, probes)
    if any(len(col) != len(t) or not all(map(math.isfinite, col)) for col in (t, v, upb, down)):
        raise ValueError("invalid PLL waveform")
    reset = [i for i, x in enumerate(t) if 5 <= x <= 9.9]
    if not reset or any(upb[i] < threshold or down[i] >= threshold for i in reset):
        raise ValueError("invalid charge pump polarity during reset")
    edges = []
    for i in range(1, len(t)):
        if v[i - 1] < threshold <= v[i]:
            edge = t[i - 1] + (threshold - v[i - 1]) * (t[i] - t[i - 1]) / (v[i] - v[i - 1])
            if edge > 10:
                edges.append(edge)
    early = lock_window(edges, 8)
    windows = [lock_window(edges, stop) for stop in range(20, 25)]
    sustained = all(w["status"] == "PASS" for w in windows)
    return dict(
        windows[-1],
        status="PASS" if sustained and early["status"] == "PASS" else "FAIL",
        solver="verilator",
        reference_hz=1e6,
        divisor=8,
        acquisition=early,
        sustained="PASS" if sustained else "FAIL",
        windows=windows,
    )
