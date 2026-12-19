"""Version 2 AMS projects bind checked full-RC views to RTL through a typed composition."""

from mg.compat import schema_id
import json
import subprocess
import shutil

from mg.composition import local_path, validate_composition, resolve_floorplan
from mg.agent.handlers.benchmark import views, sha
from mg.agent.handlers.ip import physical


def validate(config, root):
    if schema_id(config.get("schema")) != "mg.ams/2" or config.get("pdk") != "gf180mcuD":
        raise ValueError("expected GF180 mg.ams/2")
    path = local_path(root, config["composition"])
    composition = json.loads(path.read_text())
    if composition["pdk"] != config["pdk"]:
        raise ValueError("mixed project technologies")
    checked = validate_composition(composition, root=root)
    resolve_floorplan(checked)
    if composition.get("std_cell_library") != "gf180mcu_fd_sc_mcu7t5v0":
        raise ValueError("explicit native GF180 7-track library required")
    leaves = {}
    for child in composition["children"]:
        if "manifest" in child:
            m, files = views(child["manifest"])
            physical(m, files)
            leaves[child["instance"]] = {
                "cell": m["cell"],
                "source": sha(files["dut_spice"]),
                "pex": sha(files["pex_spice"]),
            }
    if type(config.get("pvt", False)) is not bool or (config.get("pvt") and not config.get("bench")):
        raise ValueError("pvt requires a named electrical bench and a boolean value")
    if not leaves or not any("rtl" in c for c in composition["children"]):
        raise ValueError("at least one macro and one RTL child required")
    if "pll_solver" in config and (
        config.get("bench") != "pll" or config["pll_solver"] not in ("relaxation", "verilator")
    ):
        raise ValueError("pll_solver requires the PLL bench and relaxation or verilator")
    if config.get("bench") not in (None, "serdes8", "dac8", "sar8", "pll"):
        raise ValueError("unsupported electrical bench")
    if config.get("bench"):
        from mg.ams_examples import serdes8, dac8, sar8, pll, hybrid_composition

        template = {"serdes8": serdes8, "dac8": dac8, "sar8": sar8, "pll": pll}[config["bench"]]
        manifests = [c["manifest"] for c in composition["children"] if "manifest" in c]
        if config["bench"] == "serdes8":
            manifests = manifests[:1]
        expected = template(*manifests)
        if composition != expected and composition != hybrid_composition(expected):
            raise ValueError("bench topology, RTL, clock or connections differ from the tested composition")
    if "sweep" in config and (
        config.get("bench") != "sar8"
        or type(config["sweep"]) is not bool
        or config.get("pvt")
        or config.get("extended")
    ):
        raise ValueError("sweep is a separate nominal SAR analysis")
    if "substeps" in config and (
        not config.get("sweep") or type(config["substeps"]) is not int or not 1 <= config["substeps"] <= 10
    ):
        raise ValueError("substeps requires a nominal SAR sweep and 1 to 10 samples per LSB")
    if "extended" in config and (config.get("bench") != "sar8" or type(config["extended"]) is not bool):
        raise ValueError("extended requires a SAR project and a boolean flag")
    if "reset_lsb" in config:
        trim = config["reset_lsb"]
        if config.get("bench") != "sar8" or type(trim) not in (int, float) or not 0 <= trim <= 4:
            raise ValueError("SAR reset bias must be in 0..4 LSB")
    if config.get("bench") == "dac8" and leaves["u_ladder"]["cell"] != "r2r8":
        raise ValueError("expected R-2R ladder")
    if config.get("bench") == "serdes8":
        if leaves["u_driver"]["cell"] != "inverter":
            raise ValueError("expected the inverter line interface")
        if type(config.get("words", 16)) is not int or not 1 <= config.get("words", 16) <= 12500:
            raise ValueError("words must be in 1..12500")
    return dict(
        name=composition["name"],
        sources=checked["sources"],
        leaves=leaves,
        composition_sha256=sha(path),
        physical="NOT RUN",
        timing="NOT RUN",
    )


def _run_rtl(source, directory):
    """Run only the built-in RTL benches. A local, network-isolated container is optional."""
    import os
    import re

    directory.mkdir()
    (directory / "bench.sv").write_text(source)
    if shutil.which("iverilog") and shutil.which("vvp"):
        subprocess.run(
            ["iverilog", "-g2012", "-s", "bridge", "-o", "sim", "bench.sv"],
            cwd=directory,
            check=True,
            timeout=60,
            capture_output=True,
        )
        cmd = ["vvp", "sim"]
    else:
        image = os.environ.get("MG_LIBRELANE_IMAGE_ID", "")
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
            raise ValueError("need iverilog/vvp or MG_LIBRELANE_IMAGE_ID")
        endpoint = (
            os.environ.get("DOCKER_HOST")
            or subprocess.check_output(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                text=True,
                timeout=10,
            ).strip()
        )
        if not endpoint.startswith("unix://"):
            raise ValueError("local Docker socket required")
        cmd = [
            "docker",
            "--host",
            endpoint,
            "run",
            "--pull=never",
            "--rm",
            "--network",
            "none",
            "-i",
            "--entrypoint",
            "sh",
            image,
            "-c",
            "cd /tmp && cat > bench.sv && iverilog -g2012 -s bridge -o sim bench.sv && vvp sim",
        ]
    proc = subprocess.run(cmd, cwd=directory, input=source, text=True, capture_output=True, timeout=120)
    (directory / "simulation.log").write_text(proc.stdout + proc.stderr)
    proc.check_returncode()
    return [s[4:] for s in proc.stdout.splitlines() if s.startswith("MG ")]


def serdes(config, root, outdir, point=("typical", 3.3, 27)):
    """Serialize in RTL, drive two actual RC decks, sample and deserialize with the forwarded clock."""
    corner, supply, temp = point
    from mg.analysis import Testbench
    from bisect import bisect_left
    import math

    cfg = json.loads(local_path(root, config["composition"]).read_text())
    m, files = views(next(c["manifest"] for c in cfg["children"] if "manifest" in c))
    deck = files["pex_spice"].read_text()
    deck = _bind_pex_ports(deck, m["cell"], "vdd vss in out")
    rtl = (root / "projects/ams8/rtl/serdes.sv").read_text()
    words = config.get("words", 16)
    stimulus = []
    state = 0x53AB
    for _ in range(words):
        value = 0
        for _ in range(8):
            value = (value << 1) | (state >> 14)
            state = ((state << 1) & 0x7FFF) | (((state >> 14) ^ (state >> 13)) & 1)
        stimulus.append(value)
    data = "".join(f"{v:08b}" for v in stimulus)

    def memory(stream):
        return "\n".join(f"bits[{i // 8}]=8'b{stream[i : i + 8]};" for i in range(0, len(stream), 8))

    tx = _run_rtl(
        rtl
        + f"""
module bridge;
  reg clk=0, rst_n=1; wire tx,ready; integer i;
  reg [7:0] bits [0:{words - 1}];
  serializer8 dut(clk,rst_n,bits[i/8],tx,ready);
  initial begin
    {memory(data)}
    #1 rst_n=0; #2 rst_n=1;
    for (i=0;i<{len(data)};i=i+1) begin
      #50 clk=1; #1 $display("MG %b",tx); #49 clk=0;

    end
    $finish;
  end
endmodule
""",
        outdir / "tx",
    )
    if "".join(tx) != data:
        raise ValueError("serializer bit stream differs from PRBS")
    link = (
        deck
        + "\n.subckt channel vdd vss tx rx\nXdriver vdd vss tx link inverter\nXreceiver vdd vss link rx inverter\n.ends channel\n"
    )
    samples = []
    # One continuous PWL preserves channel history across word boundaries.
    pwl = ["0 0"]
    last = 0
    for i, bit in enumerate(tx):
        start = 10 + i * 100
        value = supply * int(bit)
        if value != last:
            pwl.extend([f"{start}n {last}", f"{start + 1}n {value}"])
        last = value
    end = len(tx) * 100 + 10
    pwl.append(f"{end}n {last}")
    waveform = "\n+ ".join(" ".join(pwl[i : i + 32]) for i in range(0, len(pwl), 32))
    tb = Testbench(
        link,
        "channel",
        pdk="gf180mcuD",
        corner=corner,
        supplies={"vdd": supply, "vss": 0},
        sources={"tx": "PWL(" + waveform + ")"},
        loads={"rx": "50f"},
        probes=["rx"],
        extra_lines=(".save v(rx)",),
        temp=temp,
        timeout=3600,
        workdir=str(outdir / "line"),
    )
    result = tb.run(
        ["set num_threads=1", f"tran 5n {end}n", "wrdata tran.dat v(rx)"],
        analysis="tran",
        x_name="time",
        probes=["rx"],
        datfile="tran.dat",
    )
    if not result.ok or not result.x or result.x[-1] < end * 1e-9 * 0.999999:
        raise ValueError("incomplete line simulation")
    values = result.get("rx")
    for i in range(len(tx)):
        t = (60 + 100 * i) * 1e-9
        k = bisect_left(result.x, t)
        a, b = result.x[k - 1 : k + 1]
        v = values[k - 1] + (values[k] - values[k - 1]) * (t - a) / (b - a)
        if not math.isfinite(v) or 0.3 * supply < v < 0.7 * supply:
            raise ValueError(f"indeterminate RX at bit {i}")
        samples.append("1" if v >= 0.7 * supply else "0")
    rx = _run_rtl(
        rtl
        + f"""
module bridge;
  reg clk=0, rst_n=1; wire [7:0] data; wire valid; integer i;
  reg [7:0] bits [0:{words - 1}];
  deserializer8 dut(clk,rst_n,bits[i/8][7-(i%8)],data,valid);
  initial begin
    {memory("".join(samples))}
    #1 rst_n=0; #2 rst_n=1;
    for(i=0;i<{len(data)};i=i+1) begin
      #49 clk=1; #50 clk=0; #1 if(valid) $display("MG %b",data);

    end
    $finish;
  end
endmodule
""",
        outdir / "rx",
    )
    if len(rx) != words or any(set(word) - set("01") or len(word) != 8 for word in rx):
        raise ValueError("invalid receiver output")
    errors = sum(a != b for a, b in zip(data, "".join(rx)))
    return dict(
        status="FAIL" if errors else "PASS" if words == 12500 else "PARTIAL",
        bits=len(data),
        errors=errors,
        corner=corner,
        vdd=supply,
        temp=temp,
        pex_sha256=sha(files["pex_spice"]),
        load_ff=50,
    )


def dac(config, root, outdir, point=("typical", 3.3, 27)):
    """Drive the ladder from the registered RTL sequence at 10 kS/s with 1 pF loading."""
    from bisect import bisect_left

    corner, supply, temp = point
    from mg.analysis import Testbench
    from mg.converters import dac_metrics

    cfg = json.loads(local_path(root, config["composition"]).read_text())
    _, files = views(next(c["manifest"] for c in cfg["children"] if "manifest" in c))
    rtl = (root / "projects/ams8/rtl/converters.sv").read_text()
    sequence = _run_rtl(
        rtl
        + """
module bridge;
  reg clk=0, rst_n=1, load=0; reg [7:0] data; wire [7:0] code; integer i;
  always #500 clk=~clk;
  dac8 dut(clk,rst_n,load,data,code);
  initial begin
    #1 rst_n=0; #2 rst_n=1;
    for(i=0;i<256;i=i+1) begin
      data=i; load=1; @(posedge clk); #1 load=0; $display("MG %0d",code);
      repeat(99) @(posedge clk);
    end
    $finish;
  end
endmodule
""",
        outdir / "codes",
    )
    if sequence != list(map(str, range(256))):
        raise ValueError("DAC code register skipped or changed input codes")
    stages = {}
    for stage, key in (("schematic", "dut_spice"), ("extracted", "pex_spice")):
        text = files[key].read_text()
        supplies = {"vss": 0}
        if "vdd" in Testbench._ports_from_netlist(text, "r2r8"):
            supplies["vdd"] = supply
        sources = {}
        for bit in range(8):
            points = ["0 0"]
            last = 0
            for i, word in enumerate(sequence):
                voltage = supply * ((int(word) >> bit) & 1)
                if last != voltage:
                    points.extend([f"{i * 100}u {last}", f"{i * 100 + 0.001}u {voltage}"])
                    last = voltage
            sources[f"d{bit}"] = "PWL(" + " ".join(points) + ")"
        tb = Testbench(
            text,
            "r2r8",
            pdk="gf180mcuD",
            corner=corner,
            supplies=supplies,
            sources=sources,
            probes=["out"],
            loads={"out": "1p"},
            temp=temp,
            extra_lines=(".save v(out)",),
            workdir=str(outdir / stage),
        )
        result = tb.run(
            ["set num_threads=1", "tran 5u 25.6m", "wrdata tran.dat v(out)"],
            analysis="tran",
            x_name="time",
            probes=["out"],
            datfile="tran.dat",
        )
        if not result.ok or not result.x or result.x[-1] < 0.025599:
            raise ValueError("incomplete 256-code sweep")
        data = result.get("out")
        volts = [data[bisect_left(result.x, (100 * i + 90) * 1e-6)] for i in range(256)]
        metrics = dac_metrics(range(256), volts, vref=supply, bits=8, limit_lsb=1)
        (outdir / stage / "accuracy.json").write_text(json.dumps(dict(metrics, volts=volts), indent=2))
        stages[stage] = {k: v for k, v in metrics.items() if k not in ("inl_lsb", "dnl_lsb")}
        stages[stage]["netlist_sha256"] = sha(files[key])
    return dict(
        status="PASS" if all(r["status"] == "PASS" for r in stages.values()) else "FAIL",
        samples_per_second=10000,
        load_pf=1,
        vdd=supply,
        corner=corner,
        temp=temp,
        **stages,
    )


def _bind_pex_ports(text, cell, expected):
    """Bind an extracted leaf by name in memory, preserving the original package."""
    from mg.checks import parse_subckt_headers

    matches = [h for h in parse_subckt_headers(text) if h["name"].lower() == cell.lower()]
    want = expected.lower().split()
    if len(matches) != 1 or sorted(p.lower() for p in matches[0]["ports"]) != sorted(want):
        raise ValueError(f"unexpected PEX ports for {cell}")
    head = matches[0]
    lines = text.split("\n")
    start, end = head["start"], head["end"]
    # The qualification leaves have fixed geometry, not parameterized headers.
    if any("=" in line or "params:" in line.lower() for line in lines[start:end]):
        raise ValueError(f"parameterized PEX header for {cell}")
    lines[start:end] = [f".subckt {cell} {expected}"]
    return "\n".join(lines)


def _pex_chain(config, root, ports):
    """Bind positional SPICE instances to the checked composition in the expected order."""

    cfg = json.loads(local_path(root, config["composition"]).read_text())
    decks = []
    for child in cfg["children"]:
        if "manifest" not in child:
            continue
        manifest, files = views(child["manifest"])
        name = manifest["cell"]
        text = files["pex_spice"].read_text()
        if name not in ports:
            raise ValueError(f"unexpected PEX cell {name}")
        decks.append(_bind_pex_ports(text, name, ports[name]))
    return "\n".join(decks)


def _wave(events, supply):
    points = ["0 0"]
    last = 0
    for ns, bit in events:
        if bit != last:
            points += [f"{ns}n {last * supply}", f"{ns + 0.2}n {bit * supply}"]
            last = bit
    return "PWL(" + " ".join(points) + ")" if last or len(points) > 1 else 0


def _sar_waveform(deck, point, trim, vin, history, directory):
    from mg.analysis import Testbench

    corner, supply, temp = point
    sources = {
        "vcm": supply * (0.5 + trim / 256),
        "vin": vin,
        "sample": f"PWL(0 {supply} 1000n {supply} 1000.2n 0)",
        "sampleb": _wave([(1000, 1)], supply),
        "evaluate": f"PULSE(0 {supply} 1500n .2n .2n 499.6n 1u)",
    }
    for bit in range(8):
        sources[f"d{bit}"] = _wave([(ns, (word >> bit) & 1) for ns, word in history], supply)
    end = 990 + len(history) * 1000
    tb = Testbench(
        deck,
        "sar_path",
        pdk="gf180mcuD",
        corner=corner,
        supplies={"vdd": supply, "vss": 0},
        sources=sources,
        loads={"cmp": "10f"},
        probes=["cmp"],
        temp=temp,
        extra_lines=(".options method=gear", ".save v(cmp)"),
        workdir=str(directory),
    )
    r = tb.run(
        ["set num_threads=1", f"tran 5n {end}n", "wrdata tran.dat v(cmp)"],
        analysis="tran",
        x_name="time",
        probes=["cmp"],
        datfile="tran.dat",
    )
    if not r.ok or not r.x or r.x[-1] < end * 1e-9 * 0.99999:
        raise ValueError("incomplete SAR decision")
    return r


def _sar_conversion(job):
    """Replay full conversions. The prediction only selects the initial RTL path."""
    from bisect import bisect_left
    from math import isfinite

    deck, point, trim, records, vin, directory = job
    supply = point[1]
    guess = min(255, int(256 * vin / supply))
    for iteration in range(9):
        history = [(1001 + i * 1000, int(records[8 * guess + i])) for i in range(8)]
        result = _sar_waveform(deck, point, trim, vin, history, directory / str(iteration))
        y = result.get("cmp")
        observed = 0
        for i in range(8):
            # Never use a decision after a divergent prefix.
            if int(records[8 * observed + i]) != history[i][1]:
                guess = observed | (guess & ((1 << (8 - i)) - 1))
                break
            t = (1990 + i * 1000) * 1e-9
            j = min(bisect_left(result.x, t), len(y) - 1)
            voltage = y[j]
            if not isfinite(voltage) or 0.3 * supply < voltage < 0.7 * supply:
                return dict(vin=vin, code=None, bit=7 - i, reason="ambiguous latch output")
            if voltage >= 0.7 * supply:
                observed |= 1 << (7 - i)
        else:
            return dict(vin=vin, code=observed, iterations=iteration + 1, trials=history)
    raise ValueError("SAR replay did not reach a consistent RTL path")


def _sar_refine(rows, vref):
    """Bisect changing intervals wider than 0.1 LSB on a 1/20 LSB grid."""
    pending = []
    for a, b in zip(rows, rows[1:]):
        lo, hi = (round(r["vin"] * 5120 / vref) for r in (a, b))
        if a["code"] != b["code"] and hi - lo > 2:
            pending.append((lo + hi) // 2)
    return pending


def _sar_sweep(deck, point, trim, records, outdir, substeps):
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    source = outdir / "sar_path.spice"
    source.write_text(deck)
    import os

    workers = min(4 if substeps == 1 else 8, os.cpu_count() or 1)
    rows = []
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn")) as pool:

        def measure(volts):
            jobs = [
                (deck, point, trim, records, v, outdir / f"conversion{i}")
                for i, v in enumerate(volts, start=len(rows))
            ]
            rows.extend(pool.map(_sar_conversion, jobs))
            rows.sort(key=lambda r: r["vin"])

        if substeps is not None:
            size = 256 * substeps
            measure([0.0, *[point[1] * (i + 0.5) / size for i in range(size)], point[1]])
        else:
            # Bracket all ideal boundaries and sample the endpoints. Never
            # interpolate a code. Refine *measured* crossings, including jumps.
            ticks = [0, *(20 * k + d for k in range(1, 256) for d in (-1, 1)), 5120]
            for _ in range(6):
                measure([point[1] * t / 5120 for t in ticks])
                if any(r["code"] is None for r in rows):
                    break
                ticks = _sar_refine(rows, point[1])
                if not ticks:
                    break
    return _sar_results(rows, point, trim, outdir)


def _sar_results(rows, point, trim, outdir):
    """Use measured input voltages in sorted order for both sampling modes."""
    from mg.converters import adc_metrics

    source = outdir / "sar_path.spice"
    (outdir / "conversions.json").write_text(json.dumps(rows, indent=2))
    if any(r["code"] is None for r in rows):
        return dict(status="FAIL", reason="ambiguous conversion", points=rows)
    volts = [r["vin"] for r in rows]
    codes = [r["code"] for r in rows]
    (outdir / "sweep.csv").write_text("vin,code\n" + "".join(f"{v},{c}\n" for v, c in zip(volts, codes)))
    (outdir / "sweep.meta.json").write_text(json.dumps(dict(scope="extracted", netlist_sha256=sha(source))))
    metrics = adc_metrics(volts, codes, vref=point[1], bits=8)
    metrics.update(conversions=len(rows), reset_lsb=trim, corner=point[0], vdd=point[1], temp=point[2])
    return metrics


def sar(config, root, outdir, point=("typical", 3.3, 27)):
    """Replay every decision prefix from reset to preserve charge history across trials."""
    import math

    corner, supply, temp = point
    deck = _pex_chain(
        config,
        root,
        {
            "sample_hold": "vdd vss vin sample sampleb held",
            "cdac8": "vdd vss reset resetb vcm top d0 d1 d2 d3 d4 d5 d6 d7",
            "strongarm": "vdd vss clk inn inp outn outp",
        },
    )
    deck += """
.subckt sar_path vdd vss vin vcm sample sampleb evaluate d0 d1 d2 d3 d4 d5 d6 d7 cmp
Xsample vdd vss vin sample sampleb top sample_hold
Xarray vdd vss sample sampleb vcm top d0 d1 d2 d3 d4 d5 d6 d7 cdac8
Xcmp vdd vss evaluate top vcm cmp lt strongarm
Clt lt vss 10f
.ends sar_path
"""
    source = "\n".join(
        (root / "projects/ams8/rtl" / f).read_text() for f in ("converters.sv", "sar_control.sv")
    )
    records = _run_rtl(
        source
        + """
module bridge;
  reg clk=0, rst_n=1, start=0, cmp=0;
  wire [7:0] code, result; wire busy, done, sample, sampleb, evaluate;
  sar_control dut(clk,rst_n,start,cmp,code,result,busy,done,sample,sampleb,evaluate);
  integer i,j;
  initial begin
    for (i=0;i<256;i=i+1) begin
      #1 rst_n=0; #1 rst_n=1; start=1; #1;
      if (sample!==1 || sampleb!==0) $fatal;
      clk=1; #1 start=0;
      for(j=7;j>=0;j=j-1) begin
        #1 clk=0; cmp=i[j]; #1;
        if(evaluate!==1 || sample!==0) $fatal;
        $display("MG %0d",code);
        clk=1; #1;
      end
      if(done!==1 || result!==i[7:0]) $fatal;
      clk=0;
    end
    $finish;
  end
endmodule
""",
        outdir / "decision_tree",
    )
    if len(records) != 2048:
        raise ValueError("incomplete RTL decisions")
    rows = []
    trim = config.get("reset_lsb", 0)
    if config.get("sweep"):
        return _sar_sweep(deck, point, trim, records, outdir, config.get("substeps"))
    # The focus points are always run. A bias experiment also checks
    # independent lower/upper input points and both ends of the range.
    points = (
        (96, 128, 160, 64, 80, 144, 176, 192, 0, 255) if trim or config.get("extended") else (96, 128, 160)
    )
    for expected in points:
        history = []
        prefix = 0
        for step in range(8):
            code = int(records[8 * prefix + step])
            history.append((1001 + step * 1000, code))
            r = _sar_waveform(
                deck,
                point,
                trim,
                supply * (expected + 0.5) / 256,
                history,
                outdir / f"input{expected}_bit{7 - step}",
            )
            voltage = r.get("cmp")[-1]
            if not math.isfinite(voltage) or 0.3 * supply < voltage < 0.7 * supply:
                rows.append(
                    dict(
                        expected=expected,
                        result=None,
                        trials=history,
                        bit=7 - step,
                        reason="ambiguous latch output",
                        error_lsb=None,
                    )
                )
                break
            if voltage >= 0.7 * supply:
                prefix |= 1 << (7 - step)
        else:
            rows.append(dict(expected=expected, result=prefix, trials=history, error_lsb=prefix - expected))

    def within_limit(row):
        return row["error_lsb"] is not None and abs(row["error_lsb"]) <= 1

    return dict(
        status="PASS" if all(map(within_limit, rows)) else "FAIL",
        focus_status="PASS" if all(map(within_limit, rows[:3])) else "FAIL",
        points=rows,
        reset_lsb=trim,
        corner=corner,
        vdd=supply,
        temp=temp,
    )


def pll(config, root, outdir, point=("typical", 3.3, 27)):
    """Bounded waveform relaxation between the RTL PFD/divider and extracted loop."""
    import math

    corner, supply, temp = point
    from mg.analysis import Testbench

    deck = _pex_chain(config, root, {"charge_pump": "vdd vss upb down ctrl", "loop_vco": "vdd vss ctrl out"})
    deck += """
.subckt pll_path vdd vss upb down osc
Xp vdd vss upb down ctrl charge_pump
Xv vdd vss ctrl osc loop_vco
.ends pll_path
"""
    if config.get("pll_solver") == "verilator":
        from mg.pll_cosim import transient

        return transient(deck, point, outdir)
    rtl = (root / "projects/ams8/rtl/pll.sv").read_text()
    edges = []
    previous = None
    # Times are quantized to 100 ps. A stable control waveform is required
    # before checking the final frequency and phase against a 1 MHz reference.
    for iteration in range(20):
        stimulus = []
        last = 0
        for tick in edges:
            if tick <= last:
                raise ValueError("VCO edges exceed RTL resolution")
            stimulus.append(f"#{tick - last} vco=1; #1 vco=0;")
            last = tick + 1
        events = _run_rtl(
            rtl
            + """
module bridge;
  reg ref_clk=0, rst_n=1, vco=0;
  wire upb, down;
  pll_control dut(ref_clk,rst_n,vco,5'd8,upb,down);
  always #5000 ref_clk=~ref_clk;
  initial begin #1 rst_n=0; #99 rst_n=1; #79900 $finish; end
  always @(upb or down) if (rst_n && $time>=100) $strobe("MG %0d %b %b",$time,upb,down);
  initial begin
"""
            + "\n".join(stimulus)
            + "\nend\nendmodule\n",
            outdir / f"control{iteration}",
        )
        pulses = {0: (1, 0)}
        for event in events:
            tick, upb, down = map(int, event.split())
            pulses[tick] = upb, down
        if pulses == previous:
            break
        previous = pulses
        sources = {}
        for index, pin in enumerate(("upb", "down")):
            last = pulses[0][index]
            points = [f"0 {last * supply}"]
            for tick, bits in sorted(pulses.items()):
                if bits[index] != last:
                    points.extend(
                        [f"{tick * 100}p {last * supply}", f"{tick * 100 + 50}p {bits[index] * supply}"]
                    )
                    last = bits[index]
            sources[pin] = "PWL(" + " ".join(points) + ")" if len(points) > 1 else last * supply
        tb = Testbench(
            deck,
            "pll_path",
            pdk="gf180mcuD",
            corner=corner,
            supplies={"vss": 0},
            sources=dict(sources, vdd=f"PWL(0 0 5n {supply})"),
            loads={"osc": "10f"},
            probes=["osc"],
            temp=temp,
            extra_lines=(".options method=gear", ".save v(osc)"),
            workdir=str(outdir / f"loop{iteration}"),
        )
        r = tb.run(
            ["set num_threads=1", "tran 1n 8u", "wrdata tran.dat v(osc)"],
            analysis="tran",
            x_name="time",
            probes=["osc"],
            datfile="tran.dat",
        )
        if not r.ok or not r.x or r.x[-1] < 7.99999e-6:
            raise ValueError("truncated PLL transient")
        v = r.get("osc")
        if not all(map(math.isfinite, v)):
            raise ValueError("non-finite VCO output")
        edges = []
        for i in range(1, len(v)):
            if v[i - 1] < (supply / 2) <= v[i]:
                t = r.x[i - 1] + ((supply / 2) - v[i - 1]) * (r.x[i] - r.x[i - 1]) / (v[i] - v[i - 1])
                if t > 10e-9:
                    edges.append(round(t * 1e10))
    else:
        return dict(status="FAIL", reason="RTL and PEX waveforms did not converge", iterations=20)
    feedback = edges[7::8]
    error_ns = [min((abs(e - t) for e in feedback), default=80000) / 10 for t in (55000, 65000, 75000)]
    final = [e for e in edges if e >= 50000]
    hz = (len(final) - 1) * 1e10 / (final[-1] - final[0]) if len(final) > 1 else 0
    ok = abs(hz - 8e6) <= 8e4 and max(error_ns) <= 50
    return dict(
        status="PASS" if ok else "FAIL",
        iterations=iteration + 1,
        reference_hz=1e6,
        frequency_hz=hz,
        divisor=8,
        phase_error_ns=error_ns,
        corner=corner,
        temp=temp,
        vdd=supply,
    )


def _electrical_point(job):
    config, root, directory, point = job
    bench = {"serdes8": serdes, "dac8": dac, "sar8": sar, "pll": pll}[config["bench"]]
    directory.mkdir()
    try:
        data = bench(config, root, directory, point)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        data = {"status": "FAIL", "reason": str(exc)[:240]}
    data.update(corner=point[0], vdd=point[1], temp=point[2])
    (directory / "measurement.json").write_text(json.dumps(data, indent=2, allow_nan=False))
    return data


def electrical(config, root, outdir):
    """Nominal first, then the supported process/temperature/supply product."""
    from mg.agent.handlers.benchmark import conditions
    from concurrent.futures import ProcessPoolExecutor
    import multiprocessing

    points = conditions(config.get("pvt", False), config["bench"] != "serdes8")
    jobs = [(config, root, outdir / f"point{i}", p) for i, p in enumerate(points)]
    if config.get("bench") == "pll" and config.get("pll_solver") == "verilator":
        from mg.pll_cosim import compile_controller

        compile_controller(root, outdir)
    nominal = _electrical_point(jobs[0])
    if len(jobs) == 1:
        return nominal
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
        runs = [nominal, *pool.map(_electrical_point, jobs[1:])]
    counts = {s: sum(r["status"] == s for r in runs) for s in ("PASS", "FAIL", "PARTIAL")}
    status = "FAIL" if counts["FAIL"] else "PASS" if counts["PASS"] == len(jobs) else "PARTIAL"
    return dict(status=status, counts=counts, runs=runs)
