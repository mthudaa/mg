"""Nominal static PEX truth tables linked to self-checking RTL and gate simulations."""

import itertools
import json
import math
from pathlib import Path
import re
import subprocess

from mg.composition import digest, local_path
from mg.macro import validate_identifier
from mg.pdk_profile import by_name


def bench_path(root, cfg):
    rel = cfg.get("testbench")
    if not isinstance(rel, str) or not re.fullmatch(r"[a-zA-Z0-9_./-]+\.s?v", rel):
        raise ValueError("expected repository-relative Verilog testbench")
    return local_path(root, rel)


def logic_model(profile, meta, pex, out):
    from mg.analysis import Testbench

    if digest(pex) != meta["hashes"]["pex_spice"] or profile.name != meta["pdk"]:
        raise ValueError("PEX identity mismatch")
    cell = validate_identifier(meta["cell"])
    pins = {validate_identifier(p["name"], "pin"): p["direction"] for p in meta["ports"]}
    inputs = [p for p, d in pins.items() if d == "input"]
    outputs = [p for p, d in pins.items() if d == "output"]
    vdd = profile.supply_v
    supply = {p: vdd if d == "power" else 0 for p, d in pins.items() if d in ("power", "ground")}
    if not (
        1 <= len(inputs) <= 6 and outputs and len(supply) == 2 and len(inputs) + len(outputs) + 2 == len(pins)
    ):
        raise ValueError("static PEX interface needs 1 to 6 inputs, outputs and two supplies")
    lines = [
        f"module {cell}(input {', '.join(inputs)}, output reg {', '.join(outputs)});",
        "always @* case ({" + ", ".join(inputs) + "})",
    ]
    target = "{" + ", ".join(outputs) + "}"
    table = []
    for vector in itertools.product("01", repeat=len(inputs)):
        bits = "".join(vector)
        tb = Testbench(
            pex.read_text(),
            cell,
            pdk=profile.name,
            corner=profile.default_corner,
            supplies=supply,
            sources={p: int(b) * vdd for p, b in zip(inputs, vector)},
            probes=outputs,
            temp=27,
            workdir=str(out / cell / bits),
        )
        op = tb.op()
        voltages = [op.value(p) for p in outputs]
        if not op.ok or any(
            not math.isfinite(v) or v < -0.1 * vdd or v > 1.1 * vdd or 0.2 * vdd < v < 0.8 * vdd
            for v in voltages
        ):
            raise ValueError(f"ambiguous PEX logic levels for {cell} at {bits}")
        result = "".join("1" if v >= 0.8 * vdd else "0" for v in voltages)
        table.append(dict(input=bits, output=result, voltages=voltages))
        lines.append(f"  {len(inputs)}'b{bits}: {target} = {len(outputs)}'b{result};")
    lines.extend([f"  default: {target} = {len(outputs)}'bx;", "endcase", "endmodule"])
    return "\n".join(lines), dict(inputs=inputs, outputs=outputs, table=table, pex_sha256=digest(pex))


def simulate(root, cfg, work, image, *, gates=True):
    """Compile only local snapshots and run with no network or writable host mount."""
    profile = by_name(cfg["pdk"])
    folder = work / "simulation"
    folder.mkdir()
    testbench = bench_path(root, cfg)
    (folder / "tb.v").write_bytes(testbench.read_bytes())
    config = json.loads((work / "config.json").read_text())
    models, tables = [], {}
    for name in config["MACROS"]:
        macro = work / "macros" / name
        meta = json.loads((macro / "verification.json").read_text())
        model, tables[name] = logic_model(profile, meta, macro / f"{name}.pex.spice", folder)
        models.append(model)
    (folder / "models.v").write_text("\n".join(models) + "\n")
    report = dict(
        scope="nominal static PEX logic and zero-delay simulation",
        pdk=profile.name,
        vdd=profile.supply_v,
        temperature_c=27,
        corner=profile.default_corner,
        macros=tables,
        testbench_sha256=digest(folder / "tb.v"),
        model_sha256=digest(folder / "models.v"),
        simulations={},
    )
    lib = profile.std_cell_library
    base = (profile.path() / "libs.ref" / lib / "verilog").resolve()
    primitives = f"{lib.removesuffix('_stdcell')}_udp.v" if profile.is_ihp else "primitives.v"
    runs = {"rtl": [work / "rtl" / Path(src).name for src in cfg["sources"]]}
    if gates:
        runs["gates"] = [
            base / primitives,
            base / (lib + ".v"),
            work / f"runs/mg/final/nl/{cfg['top']}.nl.v",
        ]
    for mode, paths in runs.items():
        cmd = [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network",
            "none",
            "--security-opt",
            "label=disable",
            "--read-only",
            "--tmpfs",
            "/tmp:exec,size=256m",
            "--cap-drop=ALL",
            "--user",
            "65534:65534",
            "--entrypoint",
            "/bin/sh",
        ]
        sources = []
        for i, path in enumerate([*paths, folder / "models.v", folder / "tb.v"]):
            if not path.is_file():
                raise ValueError(f"missing simulation input {path.name}")
            sources.append(f"/input{i}.v")
            cmd.extend(["-v", f"{path.resolve()}:{sources[-1]}:ro"])
        cmd += [
            image,
            "-c",
            "iverilog -g2012 -DFUNCTIONAL -DUNIT_DELAY= -s tb -o /tmp/test "
            + " ".join(sources)
            + " && vvp /tmp/test",
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=90)
        log = folder / (mode + ".log")
        log.write_text(proc.stdout)
        if (
            proc.returncode
            or not re.search(r"(?m)^PASS(?:\s|$)", proc.stdout)
            or re.search(r"(?mi)^(FAIL|ERROR|FATAL)\b", proc.stdout)
        ):
            raise ValueError(f"{mode} functional simulation failed, inspect {log.name}")
        report["simulations"][mode] = dict(
            status="PASS", log_sha256=digest(log), sources={p.name: digest(p) for p in paths}
        )
    (folder / "functional.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    return report
