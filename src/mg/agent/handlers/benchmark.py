"""GF180 electrical screening of fixed qualification fixtures and their extracted views."""

from mg.compat import schema_id
from hashlib import sha256
from itertools import product
import json
import math
from pathlib import Path

from mg.agent.envelope import Result
from mg.agent import runio
from mg.config import repo_root
from mg.output_paths import _artifact_path, _artifact_view

LEGACY = ("inverter", "rc_filter", "ring_osc_3", "strongarm", "vref_bgr_1v2")
CASES = LEGACY + (
    "ota_5t",
    "ota_two_stage",
    "telescopic_ota",
    "opa",
    "ldo",
    "vco",
    "esd_clamp",
    "nand2",
    "nor2",
    "xnor2",
    "transmission_gate",
    "dff",
    "level_shifter",
    "current_mirror",
    "cascode_mirror",
)
NOMINAL = ("typical", 3.3, 27)
TRUTH = {"nand2": (1, 1, 1, 0), "nor2": (1, 0, 0, 0), "xnor2": (1, 0, 0, 1)}


def fixture(cell):
    if cell not in CASES:
        raise ValueError("unknown benchmark case")
    return (
        Path(repo_root())
        / "tests"
        / ("netlists" if cell in LEGACY else "benchmarks/gf180")
        / (cell + ".spice")
    )


def conditions(full, limited):
    yield NOMINAL
    if full:
        corners = ("typical", "ff", "ss") if limited else ("typical", "ff", "ss", "fs", "sf")
        for pt in product(corners, (3.0, 3.3, 3.6), (-40, 27, 125)):
            if pt != NOMINAL:
                yield pt


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def view_path(value):
    """Accept a delivered macro from this project without trusting the entire cwd."""
    path = Path(value).absolute()
    project = Path.cwd()
    delivery = project / "result"
    if path.name.endswith(".views.json") and path.is_relative_to(delivery):
        if delivery.is_symlink() or runio.local_project(project.name) != project:
            raise ValueError("Expected the local project's result directory")
        return _artifact_path(path, repository=Path(repo_root()), authorized_root=delivery)
    return _artifact_path(value, repository=Path(repo_root()))


def views(value, *, any_pdk=False):
    path = view_path(value)
    if not path.name.endswith(".views.json"):
        raise ValueError("expected a .views.json manifest")
    m = json.loads(path.read_text())
    if schema_id(m.get("schema")) != "mg.views/2" or (not any_pdk and m.get("pdk") != "gf180mcuD"):
        raise ValueError("expected mg.views/2" if any_pdk else "expected a GF180 mg.views/2 manifest")
    files = {}
    for key, name in m["files"].items():
        if name:
            f = _artifact_view(path, name)
            if sha(f) != m["hashes"].get(key):
                raise ValueError(f"hash mismatch for {key}")
            files[key] = f
    return m, files


def screen(cell, text, point, directory, *, pdk="gf180mcuD", bias=None):
    """Run an electrical contract. This is intentionally separate from physical qualification."""
    from mg.analysis import Testbench

    corner, v, temp = point
    rows = []
    supplies = {"vdd": v, "vss": 0}

    def simulate(sources, probe, *, currents=None, tran=None, extra=()):
        tb = Testbench(
            text,
            cell,
            pdk=pdk,
            supplies=supplies,
            sources=sources,
            probes=[probe],
            temp=temp,
            corner=corner,
            extra_lines=(".option num_threads=1", *extra),
            isources=currents,
            workdir=str(directory / str(len(rows))),
        )
        if tran:
            result = tb.run(
                [
                    "set num_threads=1",
                    "tran " + " ".join(tran),
                    "wrdata tran.dat " + (probe if "(" in probe else f"v({probe})"),
                ],
                analysis="tran",
                x_name="time",
                probes=[probe],
                datfile="tran.dat",
            )
        else:
            result = tb.op()
        if not result.ok:
            raise ValueError("no simulation data")
        values = result.get(probe) if tran else [result.value(probe)]
        if not values or not all(map(math.isfinite, values)):
            raise ValueError("missing or nonfinite response")
        if tran and (len(values) != len(result.x) or result.x[-1] < float(tran[1]) * 0.999):
            raise ValueError("truncated transient")
        return result.x, values

    if cell in TRUTH or cell in ("inverter", "transmission_gate", "level_shifter"):
        expected = TRUTH.get(cell, (1, 0) if cell == "inverter" else (0, 1))
        for i, bit in enumerate(expected):
            src = {"a": v * (i // 2), "b": v * (i % 2)}
            if cell == "inverter":
                src = {"in": v * i}
            elif cell == "transmission_gate":
                src = {"a": v * i, "en": v, "enb": 0}
            elif cell == "level_shifter":
                lo = 1.8 if bias is None else 0.75 * v
                src = {"a": lo * i, "ab": lo * (1 - i)}
            _, data = simulate(src, "out" if cell == "inverter" else "y")
            rows.append(
                dict(inputs=src, expected=bit, measured_v=data[0], ok=abs(data[0] - v * bit) <= 0.1 * v)
            )
        if cell == "transmission_gate":
            # Force the output against the driven input. An enabled switch or
            # a stuck pass device must fail even when it passes the DC levels.
            for bit in (0, 1):
                src = {"a": v * bit, "en": 0, "enb": v, "y": v * (1 - bit)}
                _, data = simulate(src, "i(Vsrc0)")
                rows.append(dict(inputs=src, off_current_a=data[0], ok=abs(data[0]) < 1e-6))
    elif cell in ("current_mirror", "cascode_mirror"):
        for voltage in (0.5 * v, 0.8 * v):
            _, data = simulate({"out": voltage}, "i(Vsrc0)", currents={"ref": 10e-6})
            ratio = -data[0] / 10e-6
            rows.append(dict(out_v=voltage, ratio=ratio, ok=abs(ratio - 1) <= 0.1))
    elif cell in ("ota_5t", "ota_two_stage", "opa", "telescopic_ota"):
        src = {"inn": v / 2, "inp": v / 2, "vb": 0.8 if bias is None else bias}
        out = "y" if cell == "opa" else "out"
        if cell == "telescopic_ota":
            src.update(dict(vcn=1.85, vcp=v - 1.45) if bias is None else dict(vcn=0.75 * v, vcp=0.32 * v))
            out = "outn"
        tb = Testbench(
            text,
            cell,
            pdk=pdk,
            supplies=supplies,
            sources=src,
            probes=[out],
            temp=temp,
            corner=corner,
            loads={out: "1p"},
            extra_lines=(".options reltol=1e-6 abstol=1e-14 vntol=1e-8",),
            workdir=str(directory / "ac"),
        )
        result = tb.ac(1, 1e10, ac_node="inp")
        db = result.gain_db(out)
        if not result.ok or not db or result.x[-1] < 9.99e9 or not all(map(math.isfinite, db)):
            raise ValueError("incomplete AC sweep")
        crossing = next((i for i in range(1, len(db)) if db[i - 1] >= 0 > db[i]), None)
        rows.append(
            dict(
                gain_db=db[0],
                bandwidth_hz=result.bandwidth_3db(out),
                unity_crossing_upper_hz=result.x[crossing] if crossing else None,
                ok=db[0] >= 20 and crossing is not None,
            )
        )
    elif cell == "vref_bgr_1v2":
        supplies = {"VSS": 0}
        t, data = simulate(
            {"VDD": f"PWL(0 0 1u {v})"},
            "VREF",
            currents={"IBIAS": "PWL(0 0 1u 20u)"},
            tran=("1e-8", "3e-5"),
            extra=("Cload VREF 0 1p",),
        )
        settled = [x for time, x in zip(t, data) if time > 25e-6]
        rows.append(
            dict(
                vref_v=data[-1],
                drift_v=max(settled) - min(settled),
                ok=abs(data[-1] - 1.2) <= 0.12 and max(settled) - min(settled) < 0.01,
            )
        )
    elif cell == "ldo":
        for load in (1e-3, 1e-2):
            # Kelvin feedback at the loaded pad. Ramp the load so the solver follows
            # the regulated branch instead of the negative-voltage DC solution.
            t, data = simulate(
                {"ref": 0.6, "vb": v - 1.25 if bias is None else 0.6 * v},
                "out",
                extra=(
                    "Vsense sense out 0",
                    "Cload out 0 10n",
                    f"Iload out 0 PWL(0 10u 1u {load})",
                    ".options method=gear",
                ),
                tran=("1e-8", "1e-5"),
            )
            rows.append(
                dict(
                    vout_v=data[-1],
                    load_a=load,
                    ok=all(abs(x - 1.2) < 0.06 for t0, x in zip(t, data) if t0 > 9e-6),
                )
            )
    elif cell == "strongarm":
        for delta in (-0.1, 0.1):
            t, data = simulate(
                {
                    "inn": v / 2 - delta / 2,
                    "inp": v / 2 + delta / 2,
                    "clk": f"PULSE(0 {v} 20n .1n .1n 20n 40n)",
                },
                "outp",
                tran=("1e-10", "2e-7"),
                extra=("Cp outp 0 10f", "Cn outn 0 10f"),
            )
            for i in range(1, 4):
                val = data[min(range(len(t)), key=lambda j: abs(t[j] - (30 + i * 40) * 1e-9))]
                reset = data[min(range(len(t)), key=lambda j: abs(t[j] - (50 + i * 40) * 1e-9))]
                rows.append(
                    dict(
                        delta_v=delta,
                        outp_v=val,
                        reset_v=reset,
                        ok=abs(val - (v if delta < 0 else 0)) < 0.1 * v and reset > 0.9 * v,
                    )
                )
    elif cell == "dff":
        t, data = simulate(
            {"clk": f"PULSE(0 {v} 10n .1n .1n 10n 20n)", "d": f"PULSE(0 {v} 5n .1n .1n 12n 40n)"},
            "q",
            tran=("1e-10", "1e-7"),
        )
        for i in range(5):
            q = data[min(range(len(t)), key=lambda j: abs(t[j] - (19 + i * 20) * 1e-9))]
            rows.append(dict(cycle=i, q=q, ok=abs(q - (v if i % 2 == 0 else 0)) < 0.1 * v))
    elif cell == "rc_filter":
        if "vdd" not in [p.lower() for p in Testbench._ports_from_netlist(text, cell)]:
            supplies.pop("vdd")
        _, data = simulate({"vin": 1.0}, "vout")
        rows.append(dict(dc_gain=data[0], ok=abs(data[0] - 1) < 0.01))
        tb = Testbench(
            text,
            cell,
            pdk=pdk,
            supplies=supplies,
            sources={"vin": 0},
            probes=["vout"],
            temp=temp,
            corner=corner,
            workdir=str(directory / "ac"),
        )
        ac = tb.ac(1e5, 1e12, ac_node="vin")
        db = ac.gain_db("vout")
        if not ac.ok or not db or ac.x[-1] < 9.99e11 or not all(map(math.isfinite, db)):
            raise ValueError("truncated RC frequency response")
        fc = ac.bandwidth_3db("vout")
        rows.append(
            dict(
                cutoff_hz=fc,
                low_db=db[0],
                high_db=db[-1],
                ok=fc is not None and 1e5 < fc < 1e12 and abs(db[0]) < 0.1 and db[-1] < -20,
            )
        )
    elif cell == "esd_clamp":
        _, data = simulate({}, "i(Vsupply0)")
        rows.append(dict(leakage_a=-data[0], ok=abs(data[0]) < 1e-6))
        supplies.pop("vdd")
        t, values = simulate(
            {"vdd": f"PWL(0 0 1n {v})"},
            "i(Vsrc0)",
            tran=("1e-10", "2e-7"),
            extra=(".options method=gear reltol=1e-5",),
        )
        peak = max(-x for x, time in zip(values, t) if 1e-9 <= time < 5e-9)
        rows.append(dict(turn_on_a=peak, final_a=-values[-1], ok=peak > 1e-4 and abs(values[-1]) < 1e-6))
    elif cell in ("ring_osc_3", "vco"):
        supplies.pop("vdd")
        controls = (1.5, 2.5) if bias is None else (0.45 * v, 0.76 * v)
        for control in controls if cell == "vco" else (None,):
            src = {"vdd": f"PWL(0 0 1n {v})"}
            if control:
                src["ctrl"] = control
            t, data = simulate(src, "out", tran=("2e-11", "2e-7"), extra=(".ic v(out)=0",))
            edges = [t[i] for i in range(1, len(t)) if t[i] > 5e-8 and data[i - 1] < v / 2 <= data[i]]
            hz = (len(edges) - 1) / (edges[-1] - edges[0]) if len(edges) >= 3 else 0
            rows.append(dict(control_v=control, frequency_hz=hz, ok=hz > 0))
        if cell == "vco":
            rows[-1]["ok"] &= rows[-1]["frequency_hz"] > rows[0]["frequency_hz"]
    else:
        return {"status": "NOT RUN", "reason": "no electrical contract for this topology"}
    return {"status": "PASS" if all(r["ok"] for r in rows) else "FAIL", "measurements": rows}


def _single_thread():
    # ProcessPool worker only. Do not mutate a caller's simulation settings.
    import os

    os.environ.setdefault("MG_NGSPICE_THREADS", "1")


def _point(job):
    cell, text, point, directory, stage = job
    try:
        result = screen(cell, text, point, directory)
    except (ValueError, KeyError, RuntimeError, OSError) as exc:
        result = {"status": "FAIL", "reason": str(exc)}
    return dict(stage=stage, corner=point[0], vdd=point[1], temp=point[2], **result)


def run(args, ctx):
    cell = args["case"]
    src = fixture(cell)
    decks = {"pre": src}
    if args.get("manifest"):
        m, files = views(args["manifest"])
        if m["cell"] != cell or sha(files["dut_spice"]) != sha(src):
            raise ValueError("extraction and benchmark input differ")
        from mg.agent.handlers.ip import physical

        physical(m, files)
        decks["post"] = files["pex_spice"]
    r = Result(tool="benchmark.run")
    runs = []
    limited = cell in ("ldo", "esd_clamp", "rc_filter", "vref_bgr_1v2", "ota_two_stage", "opa")
    for stage, path in decks.items():
        text = path.read_text()
        jobs = [
            (cell, text, point, ctx.run_dir / stage / str(len(runs) + i), stage)
            for i, point in enumerate(conditions(args.get("pvt"), limited))
        ]
        ctx.stage(f"{cell} {stage} nominal")
        runs.append(_point(jobs[0]))
        if len(jobs) > 1 and runs[-1]["status"] != "NOT RUN":
            # Separate processes isolate the PDK environment and ngspice work
            # directories. map preserves the deterministic corner ordering.
            import multiprocessing
            import os
            from concurrent.futures import ProcessPoolExecutor

            ctx.stage(f"{cell} {stage} {len(jobs) - 1} additional PVT points")
            with ProcessPoolExecutor(
                max_workers=min(6, os.cpu_count() or 1),
                initializer=_single_thread,
                mp_context=multiprocessing.get_context("spawn"),
            ) as pool:
                runs.extend(pool.map(_point, jobs[1:]))
    report = ctx.run_dir / "measurements.json"
    report.write_text(
        json.dumps(
            dict(cell=cell, pdk="gf180mcuD", hashes={k: sha(p) for k, p in decks.items()}, runs=runs),
            indent=2,
            allow_nan=False,
        )
    )
    r.artifacts["measurements"] = runio.rel(report)
    r.metrics = {s: sum(row["status"] == s for row in runs) for s in ("PASS", "FAIL", "NOT RUN")}
    status = "FAIL" if r.metrics["FAIL"] else "NOT RUN" if r.metrics["NOT RUN"] else "PASS"
    return r.set(status, f"{cell} electrical screen only: {r.metrics}")
