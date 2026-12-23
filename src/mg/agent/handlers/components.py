"""Common generated-component resolution for CLI and MCP."""

from __future__ import annotations

import json
from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import ensure_pdk, profile_for, read_netlist


def prepare(args, result, ctx):
    from mg.component_library import bind
    from mg.agent.handlers.optimize import check_source

    try:
        if any(key in args for key in ("top", "model_map", "spice_units", "pdk_path")) or args.get(
            "post_layout"
        ):
            raise ValueError("Generated components require a flat schematic and the installed PDK")
        if args.get("netlist"):
            check_source(str(args["netlist"]))
        text, _ = read_netlist(args)
        profile = profile_for(args, text)
        circuit = bind(text, args["components"], profile)
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, IndexError, AttributeError) as exc:
        result.set("FAIL", "Component binding failed").issue(
            "COMPONENT_BINDING", str(exc), hint="Check PDK, catalogue paths, hashes and SPICE terminal order"
        )
        return None
    if circuit.core and profile.name == "sky130A":
        from mg.netlist_check import check_netlist

        for issue in check_netlist(circuit.core, profile)["issues"]:
            if issue["code"] in ("SKY_POLY_LENGTH", "SKY_POLY_STOCK_LENGTH"):
                result.issue(issue["code"], issue["message"], severity="warning", hint=issue["hint"])
        if args.get("resistor_alternative"):
            from mg.sky_resistor import offer

            offer(text, result, ctx, args.get("design"))
    result.metrics.update(pdk=profile.name, cell=circuit.cell, component_instances=len(circuit.instances))
    if getattr(ctx, "run_dir", None):
        bindings = ctx.path("bindings.json")
        bindings.write_text(json.dumps(circuit.report(), indent=2) + "\n")
        result.artifacts["bindings"] = runio.rel(bindings)
    return circuit, profile


def check(args, ctx):
    result = Result(tool="netlist.check")
    prepared = prepare(args, result, ctx)
    if prepared is None:
        return result
    circuit, profile = prepared
    result.data = circuit.report()
    return result.set(
        "PASS", f"{profile.name} {circuit.cell}: {len(circuit.instances)} component bindings checked"
    )


def _add_antenna_diodes(args, ctx, circuit, profile, sides, result):
    """Bind the schematic again with one characterized diode per listed gate net."""
    from mg.agent.cli import Ctx
    from mg.agent.handlers.device import generate as generate_device
    from mg.component_library import _catalogue, bind

    grounds = [port for port in circuit.ports if port.upper() in profile.conventions["ground_names"]]
    if not grounds:
        raise ValueError("Antenna diodes need a substrate ground port")
    catalog = {name: str(path.resolve()) for name, path in _catalogue(args["components"]).items()}
    text, _ = read_netlist(args)
    lines = text.splitlines()
    words = set(text.lower().split()) | set(catalog)
    end = max(i for i, line in enumerate(lines) if line.strip().lower().startswith(".ends"))
    added = []
    for index, (net, side) in enumerate(sorted(sides.items()), 1):
        cell, name = f"mg_antenna_diode_{index}", f"XANT{index}"
        if {cell, name.lower()} & words:
            raise ValueError(f"{name} or {cell} is already used in the schematic")
        folder = ctx.run_dir / "antenna_diodes" / cell
        folder.mkdir(parents=True)
        device = generate_device(
            dict(kind="diode_n", pdk=profile.name, name=cell, width_um=side, length_um=side),
            Ctx(tool=ctx.tool, run_dir=folder),
        )
        if device.status != "PASS":
            raise ValueError(f"{cell}: {device.summary}")
        catalog[cell] = str((folder / "device.json").resolve())
        added.append(dict(name=name, cell=cell, anode=grounds[0], cathode=net, width_um=side, length_um=side))
    rows = [f"{d['name']} {d['anode']} {d['cathode']} {d['cell']}" for d in added]
    protected = bind("\n".join([*lines[:end], *rows, *lines[end:], ""]), catalog, profile)
    for d in added:
        result.issue(
            "ANTENNA_DIODE_ADDED",
            f"{d['name']}: {d['width_um']:g} x {d['length_um']:g} um N+/substrate diode from "
            f"{d['cathode']} to {d['anode']}, as requested by antenna_diodes",
            severity="warning",
            hint="The written schematic and the extracted netlist include it. Check its capacitance and "
            f"leakage, and keep {d['cathode']} above {d['anode']}.",
        )
    result.metrics["antenna_diodes"] = added
    return protected


def generate(args, ctx):
    from mg.antenna import diode_sides
    from mg.pipeline import spice_to_gds_with_checks

    result = Result(tool="layout.generate")
    prepared = prepare(args, result, ctx)
    if prepared is None:
        return result
    circuit, profile = prepared
    if not ensure_pdk(profile, result):
        return result
    wide = args.get("wide_rf_bus", False)
    if wide and (profile.name != "sky130A" or all(part.native for part in circuit.parts.values())):
        return result.set("FAIL", "wide_rf_bus requires a SKY130A assembly with generated components")
    from mg.agent.handlers import load_obj

    slots = load_obj(args["component_slots"], "component_slots") if "component_slots" in args else None
    if slots is not None and all(part.native for part in circuit.parts.values()):
        return result.set("FAIL", "component_slots requires at least one generated RF component")
    supported = {"component_slots", "netlist", "design", "components", "pdk", "wait_s", "verify", "antenna_diodes", "wide_rf_bus"}
    unsupported = set(args) - supported
    if unsupported or not args.get("verify", True):
        return result.set("FAIL", "Component assemblies require automatic routing and verification").issue(
            "COMPONENT_OPTIONS", f"Incompatible options: {sorted(unsupported or {'verify'})}"
        )
    root = ctx.run_dir.resolve()
    if all(part.native for part in circuit.parts.values()):
        from mg.agent.handlers.layout import generate as generate_core

        model_dir = root / "models"
        model_dir.mkdir(exist_ok=True)
        physical = model_dir / "translated.spice"
        physical.write_text(circuit.core)
        core = generate_core(
            dict(netlist=str(physical), pdk=profile.name, hints={"routing_style": "hybrid"}), ctx
        )
        schematic = model_dir / "schematic.spice"
        schematic.write_text(circuit.source)
        core.artifacts.update(schematic=runio.rel(schematic), bindings=result.artifacts["bindings"])
        core.metrics["component_instances"] = len(circuit.instances)
        return core
    # The first assembly shows which gates need a diode. It is kept as evidence.
    protect = args.get("antenna_diodes") and profile.name == "gf180mcuD"
    if protect:
        root = root / "antenna_trial"
    ctx.stage("Generated component assembly and dual DRC")
    try:
        assembly = spice_to_gds_with_checks(
            circuit.source, components=circuit, pdk=profile.name, outdir=str(root), wide_rf_bus=wide,
            component_slots=None if protect else slots,
        )
        sides = diode_sides(circuit, assembly, profile) if protect else {}
        if sides:
            ctx.stage("Antenna diodes and final assembly")
            root = ctx.run_dir.resolve()
            circuit = _add_antenna_diodes(args, ctx, circuit, profile, sides, result)
        if sides or (protect and slots is not None):
            root = ctx.run_dir.resolve()
            assembly = spice_to_gds_with_checks(
                circuit.source, components=circuit, pdk=profile.name, outdir=str(ctx.run_dir.resolve()),
                component_slots=slots,
            )
    except (ValueError, RuntimeError, OSError, KeyError, IndexError) as exc:
        return result.set("FAIL", "Component assembly failed").issue(
            "COMPONENT_LAYOUT", str(exc), hint="Check terminal access and core verification"
        )
    if wide:
        result.metrics["wide_rf_bus"] = assembly["metrics"]["wide_rf_bus"]
    result.artifacts["schematic"] = runio.rel(root / (circuit.cell + ".spice"))
    gds = assembly["gds_path"]
    result.artifacts.update(gds=runio.rel(gds), svg=runio.rel(assembly["svg_path"]))
    drc = assembly["drc_signoff"]
    engines = {
        row["engine"]: dict(status=row["status"], violations=row["violations"]) for row in drc["results"]
    }
    clean = drc["verdict"] == "PASS" and all(
        engines.get(name, {}).get("status") == "CLEAN" and engines[name]["violations"] == 0
        for name in ("magic", "klayout")
    )
    metadata = assembly["metrics"]
    terminal = metadata["terminal_lvs"]
    metadata["drc_terminal_lvs"] = "PASS" if clean and terminal["match"] else "FAIL"
    result.artifacts["terminal_lvs"] = runio.rel(root / "terminal_lvs.json")
    lvs, pex = assembly["lvs"], assembly["pex"]
    result.artifacts["device_lvs"] = runio.rel(root / "device_lvs.json")
    if pex["status"] == "PASS":
        result.artifacts["hierarchical_pex"] = runio.rel(root / pex["path"])
    metadata.update(
        pdk=profile.name, drc=engines, lvs=lvs["status"], pex=pex["status"], assembled_em="NOT RUN"
    )
    report = root / "assembly.json"
    report.write_text(json.dumps(metadata, indent=2) + "\n")
    result.artifacts.update(assembly=runio.rel(report), drc=runio.rel(root / "drc/result.json"))
    result.metrics.update(
        all_pass=assembly["all_pass"] and clean,
        aspect_ratio=metadata["aspect_ratio"],
        drc=clean,
        drc_engines=engines,
        parent=metadata["parent"],
        terminal_lvs=terminal["status"],
        drc_terminal_lvs=metadata["drc_terminal_lvs"],
        interconnect=metadata["interconnect"],
        lvs=lvs["status"],
        pex=pex["status"],
        assembled_em="NOT RUN",
    )
    if metadata["interconnect"]["status"] == "PASS":
        result.artifacts.update(
            parent_rc=runio.rel(root / "interconnect/hier.pex.spice"),
            parent_check=runio.rel(root / "interconnect/interconnect.json"),
        )
    else:
        result.issue(
            "PARENT_RC",
            metadata["interconnect"]["reason"],
            hint="Inspect the parent terminal groups and Magic extraction log",
        )
    if not clean:
        if profile.name == "gf180mcuD" and any(
            "ANT.16_i_ANT.6" in row.get("rules", {}) for row in drc["results"]
        ):
            result.issue(
                "TOP_METAL_ANTENNA",
                "GF180 Metal5 antenna violation at the final etch step",
                hint="A lower-metal jumper cannot disconnect the final Metal5 winding. Set "
                "antenna_diodes=true to add the smallest sufficient diode to the schematic and layout, "
                "or place a characterized diode_n yourself.",
            )
        return result.set("FAIL", "Assembly requires clean Magic and KLayout DRC").issue(
            "COMPONENT_DRC", drc["reason"], hint="Inspect drc/result.json"
        )
    if not terminal["match"]:
        return result.set("FAIL", "RF terminal LVS failed").issue("TERMINAL_LVS", terminal["reason"])
    for name, evidence in (("DEVICE_LVS", lvs), ("HIERARCHICAL_PEX", pex)):
        if evidence["status"] == "FAIL":
            return result.set("FAIL", evidence["reason"]).issue(name, evidence["reason"])
    if assembly["all_pass"]:
        return result.set(
            "PASS",
            "Dual DRC, hierarchical device LVS and assembled RC with winding models. "
            "Inter-device EM coupling not evaluated.",
        )
    return result.set(
        "PARTIAL", "Dual DRC and black-box terminal LVS passed. Full RF device LVS, PEX and EM unverified."
    )


def generate_hierarchy(args, ctx, text, profile):
    from mg.pipeline import spice_to_gds_with_checks

    result = Result(tool="layout.generate")
    unsupported = set(args) - {
        "netlist",
        "top",
        "design",
        "spice_units",
        "model_map",
        "pdk",
        "physical_hierarchy",
        "components",
        "verify",
        "wait_s",
        "pex_mode",
        "em_ports",
    }
    if unsupported or not args.get("verify", True) or args.get("pex_mode", 3) != 3:
        return result.set(
            "FAIL",
            f"Physical hierarchy requires automatic verification and PEX mode 3. Unsupported options {sorted(unsupported)}",
        )
    root = ctx.run_dir.resolve()
    ctx.stage("Physical hierarchy, component verification and extraction")
    try:
        run = spice_to_gds_with_checks(
            text,
            pdk=profile.name,
            outdir=str(root),
            top=args["top"],
            model_map=args.get("model_map"),
            spice_units=args.get("spice_units"),
            physical_hierarchy=True,
            pex_mode=3,
            components=args.get("components"),
            em_ports=args.get("em_ports"),
        )
    except (ValueError, RuntimeError, OSError, IndexError, KeyError, TypeError) as exc:
        return result.set("FAIL", str(exc)).issue("PHYSICAL_HIERARCHY", str(exc))
    data = run["metrics"]
    result.metrics.update({k: data[k] for k in ("top", "pdk", "occurrences", "unique_subcircuits", "reused")})
    result.metrics.update(
        drc=run["drc_signoff"]["verdict"],
        lvs=run["lvs"].get("match"),
        pex=run["pex_evidence"],
        all_pass=run["all_pass"],
    )
    result.artifacts.update(
        gds=runio.rel(run["gds_path"]),
        svg=runio.rel(run["svg_path"]),
        schematic=runio.rel(run["schematic"]),
        physical=runio.rel(root / "physical.json"),
        report=runio.rel(root / "verification.json"),
    )
    if run["pex"].get("pex_path"):
        result.artifacts["pex"] = runio.rel(run["pex"]["pex_path"])
    result.metrics.update(readback=data["readback"], hierarchical_rc=data["hierarchical_rc"])
    result.artifacts.update(
        abstract=runio.rel(root / (data["top"] + ".lef")), drc=runio.rel(root / "drc.json")
    )
    if run["lvs"].get("report_path"):
        result.artifacts["lvs"] = runio.rel(run["lvs"]["report_path"])
    result.artifacts["hierarchical_pex"] = runio.rel(data["hierarchical_pex"])
    result.metrics.update(
        parent_lvs=data["parent_lvs"],
        hierarchical_lvs=run["lvs"].get("hierarchical_match"),
        internal=run["verification"]["clean"],
        rf=run["rf"],
    )
    if "em" in data:
        result.metrics["em"] = data["em"]["status"]
        result.artifacts["em"] = runio.rel(root / "em/report.json")
        if data["em"].get("touchstone"):
            result.artifacts["touchstone"] = runio.rel(data["em"]["touchstone"])
        for reason in data["em"].get("reasons", []):
            result.issue("JOINT_EM", reason)
    status = "PASS" if run["all_pass"] else "FAIL"
    summary = f"{profile.name} physical hierarchy {data['top']}"
    if run["rf"] and run["drc_signoff"]["verdict"] == "PASS":
        status = "PARTIAL"
        summary += (
            ". Terminal LVS and hierarchical RC only. Full RF device LVS and flattened mode 3 unavailable."
        )
    if data.get("em", {}).get("status") == "FAIL":
        status = "FAIL"
        summary += " Joint EM failed. See the EM report."
    return result.set(status, summary)
