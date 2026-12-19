"""Generate the existing 20 circuits for each PDK. Physical regression and optional nominal screening.

The native passives preserve connectivity and physical intent. They are not
value-equivalent electrical replacements across fabrication processes.
"""

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path
from mg.agent.handlers.benchmark import CASES, fixture

ROOT = Path(__file__).resolve().parents[2]
PDKS = ("gf180mcuD", "sky130A", "sg13g2", "sg13cmos5l")


def source(case, pdk):
    if case not in CASES or pdk not in PDKS:
        raise ValueError("Unknown case or process")
    if case == "ota_5t":
        key = "ihp" if pdk.startswith("sg") else pdk
        return (ROOT / "tests/netlists/unified" / f"{key}.spice").read_text()
    lines = []
    sky = pdk == "sky130A"
    for line in fixture(case).read_text().splitlines():
        words = line.split()
        if not words or words[0].startswith("*") or words[0].lower() == ".lib":
            continue
        if case == "ldo" and words[0] == "XR3":
            # Series subdivision retains the total resistor length.
            for i, (a, b) in enumerate((("amp", "r_mid"), ("r_mid", "comp"))):
                device = {
                    "gf180mcuD": "ppolyf_u_1k r_width=1u r_length=60u",
                    "sky130A": "sky130_fd_pr__res_xhigh_po_1p41 w=1.41 l=60",
                }.get(pdk, "rhigh w=1u l=60u")
                lines.append(f"XR3_{i} {a} {b} vss {device}")
            continue
        if case == "ldo" and words[0] == "XC1":
            # 5 x 5 identical 13 um squares preserve 65² um² of plate area.
            device = {
                "gf180mcuD": "cap_mim_2f0_m4m5_noshield c_width=13u c_length=13u",
                "sky130A": "sky130_fd_pr__cap_mim_m3_1 w=13 l=13",
                "sg13g2": "cap_cmim w=13u l=13u",
                "sg13cmos5l": "cap_cmomf w=13u l=13u",
            }[pdk]
            for i in range(25):
                lines.append(f"XC1_{i} comp g {device}")
            continue
        if pdk == "gf180mcuD" or words[0].startswith("."):
            lines.append(line.strip())
            continue
        kind = words[0][:2].upper()
        if kind == "XM":
            polarity = words[5][0].lower()
            words[5] = (
                f"sky130_fd_pr__{polarity}fet_01v8" if sky else f"sg13_lv_{polarity}mos"
            )
            for i in range(6, len(words)):
                words[i] = (
                    words[i].rstrip("u") if sky else words[i].replace("nf=", "ng=")
                )
        elif kind in ("XR", "XC"):
            params = dict(x.split("=") for x in words if "=" in x)
            length = next(x.rstrip("u") for k, x in params.items() if "length" in k)
            if kind == "XR":
                model = (
                    "sky130_fd_pr__res_xhigh_po_1p41"
                    if sky
                    else ("rhigh" if "1k" in words[4] else "rppd")
                )
                width = "1.41" if sky else "1"
                nodes = words[:4]
            else:
                model = (
                    "sky130_fd_pr__cap_mim_m3_1"
                    if sky
                    else ("cap_cmim" if pdk == "sg13g2" else "cap_cmomf")
                )
                width = params["c_width"].rstrip("u")
                nodes = words[:3]
            unit = "" if sky else "u"
            words = nodes + [model, f"w={width}{unit}", f"l={length}{unit}"]
        elif kind == "XQ":
            big = "10p00" in words[4]
            if sky:
                words[4] = "sky130_fd_pr__pnp_05v5_" + (
                    "W3p40L3p40" if big else "W0p68L0p68"
                )
            else:
                words = (
                    words[:4]
                    + ["pnpMPA"]
                    + (["a=2p", "p=6u"] if big else ["a=1.4p", "p=5.4u"])
                )
        else:
            raise ValueError(line)
        lines.append(" ".join(words))
    return "\n".join(lines) + "\n"


def nominal_source(case, pdk):
    """Opt-in nominal sizing for this fixture set. Keep source() reproducible."""
    deck = source(case, pdk)
    sky = pdk == "sky130A"
    if pdk == "gf180mcuD":
        return deck
    changes = {}
    if case == "vref_bgr_1v2":
        # The four equal sections form the PTAT scaling resistor.
        changes = {f"XR2{k}": {"l": 17 if sky else 60} for k in "abcd"}
    elif sky and case == "esd_clamp":
        changes["XR1"] = {"l": 45}
    elif sky and case == "telescopic_ota":
        changes["XM1"] = {"L": 4}
    elif not sky and case == "current_mirror":
        changes = {k: {"L": 2} for k in ("XM1", "XM2")}
    elif case == "ldo":
        # At 1.2 V supply the pass bank has a 60 mV dropout budget.
        width = 128 if sky else 512
        for i in range(6, 10):
            changes[f"XM{i}"] = {"L": 0.28, "W": width, "nf" if sky else "ng": width // 8}
        if sky:
            changes["XM5"] = {"L": 0.28, "W": 128, "nf": 16}
            changes["XM10"] = {"L": 0.28, "W": 48, "nf": 8}
            changes["XR4"] = {"l": 30}
    if not changes:
        return deck
    lines = []
    for line in deck.splitlines():
        parts = line.split()
        if parts and parts[0] in changes:
            for key, val in changes.pop(parts[0]).items():
                indices = [i for i, t in enumerate(parts) if t.startswith(key + "=")]
                if len(indices) != 1:
                    raise ValueError(f"Expected one {key} on {parts[0]}")
                unit = "" if sky or key == "ng" else "u"
                parts[indices[0]] = f"{key}={val}{unit}"
            line = " ".join(parts)
        lines.append(line)
    if changes:
        raise ValueError(f"Missing sizing targets {sorted(changes)}")
    return "\n".join(lines) + "\n"


def signature(snap):
    """Compare physical intent without equating process-specific dimensions."""
    if snap["backend"] != "unified" or not snap["verification"]["clean"]:
        raise ValueError("Layout has no verified unified readback")
    for route in snap["routing"]:
        level = route["layer"]
        fixed_axis = 0 if level % 2 else 1
        if (
            level not in (1, 2, 3, 4)
            or route["start_nm"][fixed_axis] != route["end_nm"][fixed_axis]
        ):
            raise ValueError(f"Wrong routing direction on {route['net']} M{level}")
    devs = snap["devices"]
    rows = []
    for index in sorted({d["row"] for d in devs.values()}):
        row = sorted(
            (d["center_nm"][0], name, d["kind"], d.get("orientation"))
            for name, d in devs.items()
            if d["row"] == index
        )
        rows.append([entry[1:] for entry in row])
    for group in snap["matching"]:
        if (
            not group["common_centroid"]
            or len({tuple(p) for p in group["centroids_nm"]}) != 1
        ):
            raise ValueError("Centroid mismatch")
    return dict(
        roles=snap["row_roles"],
        rows=rows,
        rings=[r["net"] for r in snap["guard_rings"]],
        matching=[g["pattern"] for g in snap["matching"]],
        shared=[(s["members"], s["net"]) for s in snap["shared_diffusion"]],
    )


def context_options(cell, process):
    """Reproduce routing trials without teaching the engine fixture names."""
    placement, router, macro = {}, {}, {}
    if process == "sky130A":
        if cell == "dff":
            placement.update(channel_x=4.0, channel_y=8.0, max_placement_attempts=2)
            router.update(
                grid_pitch=1.45, ripup_iterations=8, power_width_multiplier=1.5
            )
        elif cell == "level_shifter":
            placement.update(with_dummy=True, max_placement_attempts=2)
            router.update(ripup_iterations=4)
    if process in ("sg13g2", "sg13cmos5l"):
        if cell == "rc_filter":
            macro.update(enabled=False)  # Three pins. No VDD in the schematic.
        if cell == "strongarm" or (
            process == "sg13g2" and cell in ("opa", "ota_two_stage")
        ):
            comparator = cell == "strongarm"
            groups = [
                dict(
                    pins=["inn", "inp"], edge="N" if comparator else "S", symmetric=True
                )
            ]
            if comparator:
                groups.append(dict(pins=["outn", "outp"], edge="S", symmetric=True))
            else:
                placement.update(channel_x=4, channel_y=7, max_placement_attempts=1)
                router.update(
                    grid_pitch=0.82 if cell == "opa" else 0.78,
                    power_width_multiplier=1.5,
                    ripup_iterations=4,
                )
            macro.update(
                guardring="ordinary",
                pins={"vdd": {"edge": "W"}, "vss": {"edge": "E"}},
                groups=groups,
            )
    return [
        arg
        for flag, cfg in (
            ("--placement", placement),
            ("--router", router),
            ("--macro-config", macro),
        )
        if cfg
        for arg in (flag, json.dumps(cfg))
    ]


def audit_context(result, process, cell):
    """Check physical evidence separately from the professional pair limits."""
    from mg.pdk_profile import resolve
    from mg.pex_evidence import inspect_pex

    m, a = result["metrics"], result["artifacts"]
    snap = json.loads(Path(a["layout_json"]).read_text())
    if (
        m.get("engine") != "DesignContext"
        or m["pdk"] != resolve(process).name
        or snap["pdk"] != m["pdk"]
    ):
        raise ValueError("Unexpected engine or PDK")
    expected = "ota_uniform" if cell == "ota_5t" else cell
    if m["cell"] != expected or snap["cell"] != expected:
        raise ValueError("Unexpected circuit")
    if (
        m["drc_signoff"] != "PASS"
        or not all(
            m.get(k) is True
            for k in ("all_pass", "magic_clean", "lvs_match", "internal_clean", "pex")
        )
        or not m["pex_evidence"]["complete"]
        or m["pex_evidence"]["mode"] != 3
    ):
        raise ValueError("Missing physical or full-RC evidence")
    digest = hashlib.sha256(Path(a["gds"]).read_bytes()).hexdigest()
    provenance = json.loads(Path(a["pex"]).with_name("pex_provenance.json").read_text())
    if (
        snap["gds_sha256"] != digest[:16]
        or provenance["gds_sha256"] != digest
        or provenance["mode"] != "full-RC"
    ):
        raise ValueError("GDS is inconsistent with layout or extraction")
    if not inspect_pex(a["pex"], expected, 3)["valid"]:
        raise ValueError("Invalid full-RC deck")
    if cell == "ota_5t":
        arrays = m["matched_arrays"]
        rows = {"0": ["XM3", "XM4"], "1": ["XM1", "XM2"], "2": ["XM5"]}
        if (
            snap["rows"] != rows
            or set(arrays) != {"ARRAY_XM1_XM2", "ARRAY_XM3_XM4"}
            or any(
                v["grid"] != ["A B B A"] or v["centroid_error_um"] != 0
                for v in arrays.values()
            )
        ):
            raise ValueError("Unexpected OTA placement or centroid")
    return cell


def audit_channels(snapshot, generator, folder):
    """Bind each Hybrid MOS unit (including dummies) to a recorded PCell."""
    if generator.get("mos") != "mg.device_generator.pcell":
        raise ValueError("Missing PCell generator provenance")
    references = set()
    root = folder.resolve()
    for i, ch in enumerate(generator["channels"]):
        expected = Path("mos_pcells") / str(i) / "primitive.gds"
        path = root / expected
        if ch["source"] != str(expected) or path.resolve() != path:
            raise ValueError("Unexpected PCell artifact path")
        if (
            not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != ch["gds_sha256"]
        ):
            raise ValueError("Missing or changed PCell geometry")
        references.add((ch["kind"], ch["length_nm"], ch["width_nm"]))
    drawn = {
        (d["kind"], *d.get("channel_nm", []))
        for d in snapshot["devices"].values()
        if d["kind"] in ("nmos", "pmos")
    }
    if references != drawn or len(references) != len(generator["channels"]):
        raise ValueError("Mismatch between generated and placed channels")


def audit(result, process):
    from mg.pdk_profile import resolve

    m = result["metrics"]
    a = result["artifacts"]
    if (
        result["status"] != "PASS"
        or m.get("routing_style") != "unified"
        or m.get("drc_signoff") != "PASS"
        or m.get("pex_mode") != 3
        or not all(
            m.get(k) is True for k in ("all_pass", "drc", "lvs", "pex", "internal")
        )
        or not m["pex_evidence"]["complete"]
    ):
        raise ValueError("Missing physical or full-RC evidence")
    report = json.loads(Path(a["report"]).read_text())
    snap = json.loads(Path(a["layout"]).read_text())
    if snap["pdk"] != resolve(process).name or snap["pdk"] != m["pdk"]:
        raise ValueError("PDK mismatch")
    if (
        hashlib.sha256(Path(a["gds"]).read_bytes()).hexdigest()
        != report["verified_gds_sha256"]
    ):
        raise ValueError("GDS changed after verification")
    from mg.pex_evidence import inspect_layout_pex

    if not inspect_layout_pex(
        a["pex"], m["cell"], 3, report, Path(a["spice"]).read_text()
    )["valid"]:
        raise ValueError("Invalid full-RC deck")
    if m.get("placement_style") == "hybrid":
        audit_channels(snap, m["device_generator"], Path(a["layout"]).parent)
    return signature(snap)


BIAS = {"gf180mcuD": 0.951, "sky130A": 0.868, "sg13g2": 0.475, "sg13cmos5l": 0.475}


def nominal(cell, process, deck, directory, post):
    """Fixed nominal screen. An electrical failure is independent of the layout score."""
    from mg.agent.handlers.benchmark import screen
    from mg.pdk_profile import resolve

    directory.mkdir(parents=True)
    profile = resolve(process)
    voltage = profile.data["supply"]["nominal_v"]
    bias = BIAS[process]
    if cell == "ota_5t":
        cmd = [
            str(ROOT / "scripts/mg"),
            "measure",
            "ota",
            str(deck),
            "--pdk",
            process,
            "--bias",
            json.dumps({"BIAS": bias}),
            "--vcm",
            str(voltage / 2),
            "--supplies",
            json.dumps({"VDD": voltage, "VSS": 0}),
            "--cl",
            "1p",
            "--out",
            "OUT",
            "--inp",
            "INP",
            "--inn",
            "INN",
        ]
        if post:
            cmd.append("--post-layout")
        result = json.loads(
            subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT).stdout
        )
        m = result["metrics"]
        if result["status"] == "PASS":
            result["status"] = (
                "PASS" if m["gain_db"] >= 20 and (m.get("ugf_hz") or 0) > 0 else "FAIL"
            )
    else:
        corner = "typical" if process == "gf180mcuD" else "tt"
        with profile.env():
            result = screen(
                cell,
                deck.read_text(),
                (corner, voltage, 27),
                directory,
                pdk=profile.name,
                bias=bias,
            )
    result.update(deck=str(deck), sha256=hashlib.sha256(deck.read_bytes()).hexdigest())
    (directory / "result.json").write_text(json.dumps(result, indent=2))
    return result["status"]


def main():
    from mg.output_paths import new_run_directory
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run", action="store_true", help="Run all four PDKs and compare layouts"
    )
    style = parser.add_mutually_exclusive_group()
    style.add_argument(
        "--hybrid",
        action="store_true",
        help="Use weighted channels and peripheral arrays",
    )
    style.add_argument(
        "--unified", action="store_true", help="Use the optional unified router"
    )
    parser.add_argument(
        "--nominal-sizing", action="store_true",
        help="Use the process-specific benchmark sizes and unchanged nominal screens",
    )
    parser.add_argument("--case", choices=CASES, action="append")
    parser.add_argument(
        "--nominal",
        action="store_true",
        help="Also screen schematic and extracted decks at nominal voltage",
    )
    args = parser.parse_args()
    if args.nominal_sizing and args.run and not args.hybrid:
        parser.error("--nominal-sizing with --run requires --hybrid")
    if args.nominal and not args.run:
        parser.error("--nominal requires --run")
    folder = new_run_directory("runs", "portable")
    print(folder, flush=True)
    failed = False
    for cell in args.case or CASES:
        signatures = []
        for process in PDKS:
            target = folder / process
            target.mkdir(exist_ok=True)
            deck = target / f"{cell}.spice"
            generate = nominal_source if args.nominal_sizing else source
            deck.write_text(generate(cell, process))
            if not args.run:
                continue
            env = os.environ.copy()
            if (
                process == "sky130A"
                and cell == "vref_bgr_1v2"
                and env.get("MG_SKY130_PNP_MAGIC")
            ):
                env["MG_MAGIC"] = env["MG_SKY130_PNP_MAGIC"]
            cmd = [
                str(ROOT / "scripts/mg"),
                "layout",
                "generate",
                str(deck),
                "--pdk",
                process,
                "--layout-profile",
                "professional",
                "--pex-mode",
                "3",
                "--wait-s",
                "600",
            ]
            if args.hybrid:
                cmd.extend(["--hints", '{"routing_style":"hybrid"}'])
            elif args.unified:
                cmd.extend(["--hints", '{"routing_style":"unified"}'])
            else:
                cmd.extend(context_options(cell, process))
            out = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
            (target / f"{cell}.json").write_text(out.stdout)
            try:
                result = json.loads(out.stdout)
                if args.unified or args.hybrid:
                    if (
                        args.hybrid
                        and result["metrics"].get("placement_style") != "hybrid"
                    ):
                        raise ValueError("Hybrid planner was not used")
                    if out.returncode:
                        raise ValueError(result.get("summary", "CLI failed"))
                    intent = audit(result, process)
                    if args.hybrid:
                        # Native footprints and port access can alter row folding.
                        # Validate the same logical coverage across adapters.
                        snap = json.loads(
                            Path(result["artifacts"]["layout"]).read_text()
                        )
                        intent = sorted(
                            (uid.lower(), dev["kind"])
                            for uid, dev in snap["devices"].items()
                            if not dev.get("dummy")
                        )
                        if args.nominal_sizing:
                            # Finger counts can vary by process. audit() has
                            # checked each GDS, including dimensions and LVS.
                            intent = sorted({(uid.split("[")[0], kind) for uid, kind in intent})
                    signatures.append(intent)
                else:
                    signatures.append(audit_context(result, process, cell))
                    if out.returncode or result["status"] != "PASS":
                        failed = True
                        print(
                            cell,
                            process,
                            "professional",
                            result["status"],
                            result["summary"],
                            flush=True,
                        )
                if args.nominal:
                    for stage, path in (
                        ("pre", deck),
                        ("post", Path(result["artifacts"]["pex"])),
                    ):
                        status = nominal(
                            cell, process, path, target / cell / stage, stage == "post"
                        )
                        print(cell, process, stage, status, flush=True)
                        failed |= status != "PASS"
            except (OSError, KeyError, ValueError, RuntimeError) as exc:
                failed = True
                print(cell, process, "FAIL", exc, file=sys.stderr)
        if args.run:
            ok = len(signatures) == len(PDKS) and all(
                s == signatures[0] for s in signatures
            )
            print(cell, "physical", "PASS" if ok else "FAIL", flush=True)
            failed |= not ok
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
