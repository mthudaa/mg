"""Local, hash-bound IP distribution and verification. Physical evidence is distinct from timing."""

from mg.compat import schema_id
import json
from pathlib import Path
import re
from mg import ip_package as packages

from mg.agent.envelope import Result
from mg.agent import runio
from mg.agent.handlers.benchmark import views as _read_views, sha, view_path
from mg.config import repo_root
from mg.output_paths import _artifact_path, _artifact_view

ANALOG_REQUIRED = {
    "gds",
    "lef",
    "verilog",
    "lib",
    "sch_spice",
    "pex_spice",
    "extracted_spice",
    "dut_spice",
    "interface",
    "instantiation",
    "librelane_config",
    "drc_report",
    "lvs_report",
}


def views(value):
    metadata, files = _read_views(value, any_pdk=True)
    packages.identity(metadata)
    return metadata, files


def physical(m, files):
    cell = m["cell"]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", cell):
        raise ValueError("unsafe IP name")
    if not ANALOG_REQUIRED <= files.keys():
        raise ValueError("incomplete IP views")
    if m.get("validation", {}).get("status") != "PASS":
        raise ValueError("macro validation did not pass")
    from mg.pex_evidence import inspect_layout_pex

    prov = m["provenance"]
    gds = sha(files["gds"])
    if any(prov[k]["inputs"].get("pdk", m.get("pdk")) != m.get("pdk") for k in ("drc", "lvs", "pex")):
        raise ValueError("verification PDK mismatch")
    if (
        prov["verified_gds_sha256"] != gds
        or prov["gds_sha256"] != gds
        or prov["drc_signoff"]["gds_sha256"] not in (gds, gds[:16])
        or any(prov[k]["inputs"]["gds_sha256"] != gds for k in ("drc", "lvs", "pex"))
        or prov["lvs"]["inputs"]["schematic_sha256"] != sha(files["sch_spice"])
    ):
        raise ValueError("verification does not bind to the supplied GDS and schematic")
    if not (
        prov["verification"]["clean"]
        and prov["drc"]["clean"]
        and prov["drc_signoff"]["verdict"] == "PASS"
        and prov["lvs"]["match"]
        and prov["pex"]["mode"] == "full-RC"
        and inspect_layout_pex(files["pex_spice"], cell, 3, prov, files["sch_spice"].read_text())["valid"]
    ):
        raise ValueError("need clean connectivity, dual DRC, LVS match and full RC")


def _verify_views(manifest, m, files):
    if m.get("backend") == "librelane":
        from mg.native_ip import validate

        validate(m, files)
        if m.get("children"):
            expected = set(m["validation"]["embedded"])
            for child in m["children"]:
                path = packages.dependency_path(manifest, child)
                path = _artifact_view(manifest, path.relative_to(manifest.parent))
                if sha(path) != child["sha256"]:
                    raise ValueError("archived macro digest mismatch")
                meta, child_files = views(path)
                physical(meta, child_files)
                name = child["cell"]
                if name not in expected or meta != json.loads(
                    files[f"macro/{name}/verification"].read_text()
                ):
                    raise ValueError("embedded source differs from archived macro")
                expected.remove(name)
            if expected:
                raise ValueError("missing embedded macro archive")
    elif m.get("kind") == "rtl":
        from mg.rtl import validate_rtl_views

        validate_rtl_views(m, files)
    elif m.get("kind") == "composite":
        from mg.composite_bundle import validate_composite_bundle

        result = validate_composite_bundle(manifest, root=repo_root())
        if result["status"] != "PASS":
            raise ValueError("invalid composite: " + str(result["issues"]))
    else:
        physical(m, files)


def generate(args, ctx):
    if sum(bool(args.get(k)) for k in ("manifest", "netlist", "rtl_config", "composition")) != 1:
        raise ValueError("provide exactly one of manifest, netlist, rtl_config or composition")
    try:
        return _generate(args, ctx)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return Result(tool="ip.generate", status="FAIL", summary="IP generation failed").issue(
            "IP_GENERATION", str(exc), hint="Check source views, PDK, version and physical evidence"
        )


def _generate(args, ctx):
    version = packages.ip_version(args.get("ip_version", packages.DEFAULT_VERSION))
    if ("rc_candidates" in args or args.get("hints") is not None) and not args.get("netlist"):
        raise ValueError("RC search and placement hints require a SPICE netlist")
    if args.get("isolation") is not None and not args.get("netlist"):
        raise ValueError("isolation requires a SPICE netlist")
    if args.get("pdk") and not args.get("netlist"):
        raise ValueError("pdk applies only to netlist input, other inputs already specify their PDK")
    if args.get("rtl_config"):
        if args.get("macro_config") is not None:
            raise ValueError("macro_config applies only to SPICE input")
        from mg.agent.handlers.rtl import generate as generate_rtl

        result = generate_rtl({"config": args["rtl_config"], "ip_version": version}, ctx)
        result.tool = "ip.generate"
        return result
    if args.get("composition"):
        from mg.agent.handlers.ams import harden, _load

        if schema_id(_load({"config": args["composition"]})[2].get("schema")) == "mg.rtl/1":
            return _generate(
                dict(
                    rtl_config=args["composition"], ip_version=version, macro_config=args.get("macro_config")
                ),
                ctx,
            )
        if args.get("macro_config") is not None:
            raise ValueError("macro_config applies only to SPICE input")
        result = harden({"config": args["composition"]}, ctx)
        if result.status != "PASS":
            result.tool = "ip.generate"
            return result
        source = result.artifacts["macro_manifest"]
    elif args.get("netlist"):
        from mg.agent.handlers.flow import _call
        from mg.composition import local_path

        path = local_path(Path(repo_root()), args["netlist"])
        if path.suffix.lower() not in (".spice", ".sp"):
            raise ValueError("expected a SPICE source")
        from mg.pdk_profile import resolve

        profile = resolve(args.get("pdk") or "gf180mcuD")
        options = dict(netlist=str(path), pdk=profile.name, pex_mode=3, layout_profile="professional")
        if "rc_candidates" in args:
            options["rc_candidates"] = args["rc_candidates"]
        if args.get("hints") is not None:
            options["hints"] = args["hints"]
        from mg.unified_layout import isolation_hints, requested, with_isolation
        from mg.agent.handlers import load_obj
        from mg.ihp_context import explicit_native

        hints = load_obj(args.get("hints"), "hints") or {}
        if args.get("isolation") is not None:
            hints = with_isolation(hints, args["isolation"])
        hints = isolation_hints(profile, hints, None)
        if "isolation" in hints:
            if not requested(hints):
                raise ValueError("IP isolation requires Hybrid placement and routing")
            options["hints"] = hints
        if explicit_native(profile, hints) or requested(hints):
            if args.get("macro_config") is not None:
                raise ValueError("This layout backend uses native fixed pin access")
        else:
            from mg.netlist_check import validate_layout_netlist

            spec = validate_layout_netlist(path.read_text(), profile)
            pins = spec["metrics"]["ports"]
            default = {
                "pins": {
                    n: {"edge": {"VDD": "W", "VSS": "E"}[n.upper()]}
                    for n in pins
                    if n.upper() in ("VDD", "VSS")
                }
            }
            from mg.agent.handlers.layout import differential_pins

            default = differential_pins(pins) or default
            if profile.is_ihp and all(d["kind"] in ("nmos", "pmos") for d in spec["devices"]):
                # Only infer unambiguous gate-only and complementary drain ports.
                for pin in pins:
                    if pin in default["pins"]:
                        continue
                    roles = {
                        (d["kind"], i)
                        for d in spec["devices"]
                        for i, net in enumerate(d["nodes"])
                        if net.lower() == pin.lower()
                    }
                    if roles and all(i == 1 for _, i in roles):
                        default["pins"][pin] = {"direction": "input"}
                    elif roles == {("nmos", 0), ("pmos", 0)}:
                        default["pins"][pin] = {"direction": "output"}
            if profile.name == "sky130A" or profile.is_ihp:
                default["guardring"] = "ordinary"
            else:
                options.update(
                    router={
                        "routing_layers": ["met2", "met3", "met4"],
                        "supply_rail_layer": "met4",
                        "access_layer": "met3",
                    }
                )
            options["macro_config"] = args.get("macro_config") or default
        layout = _call("layout.generate", options, ctx, "layout")
        if layout.status != "PASS":
            return Result(
                tool="ip.generate",
                status=layout.status,
                summary=layout.summary,
                issues=layout.issues,
                artifacts=layout.artifacts,
                metrics=layout.metrics,
            )
        source = layout.artifacts["manifest"]
    else:
        if args.get("macro_config") is not None:
            raise ValueError("macro_config applies only to SPICE input")
        source = args["manifest"]
    source = view_path(source)
    if source.name == "manifest.json":
        checked = check({"package": str(source)}, ctx)
        if checked.status != "PASS":
            checked.tool = "ip.generate"
            return checked
        source = _artifact_view(source, json.loads(source.read_text())["views"])
    m, files = views(source)
    version = packages.ip_version(args.get("ip_version", m.get("ip_version", version)))
    _verify_views(source, m, files)
    manifest = packages.publish(m, files, ctx.run_dir, version=version, root=repo_root(), source=source)
    r = check({"package": str(manifest.parent / "manifest.json")}, ctx)
    r.tool = "ip.generate"
    if args.get("composition"):
        r.artifacts.update(result.artifacts)
        r.metrics["digital_sta"] = result.metrics["digital_sta"]
    if args.get("netlist"):
        r.metrics["layout"] = {
            k: layout.metrics[k]
            for k in (
                "layout_profile",
                "all_pass",
                "rc_search",
                "rc",
                "unbalanced_pairs",
                "diff_pairs",
                "matched_arrays",
                "pair_limits",
            )
            if k in layout.metrics
        }
        for key in ("matching", "rc_search"):
            if key in layout.artifacts:
                r.artifacts[key] = layout.artifacts[key]
    return r


def check(args, ctx):
    try:
        return _check_package(args)
    except (ValueError, KeyError, TypeError, OSError, AttributeError, IndexError, RuntimeError) as exc:
        return Result(tool="ip.check", status="FAIL", summary="IP package verification failed").issue(
            "IP_INTEGRITY",
            str(exc),
            hint="Check the package manifest, view hashes and qualification evidence",
        )


def _check_package(args):
    path = _artifact_path(args["package"], repository=Path(repo_root()))
    if path.name != "manifest.json":
        raise ValueError("expected package manifest.json")
    package = json.loads(path.read_text())
    if schema_id(package["schema"]) not in ("mg.ip/1", packages.SCHEMA):
        raise ValueError("unsupported IP package schema")
    manifest = _artifact_view(path, package["views"])
    m, files = views(manifest)
    _verify_views(manifest, m, files)
    if schema_id(package["schema"]) == packages.SCHEMA:
        count = packages.validate_structure(path, m)
    else:
        if m.get("package_schema") or any(package[k] != m[k] for k in ("pdk", "cell", "timing")):
            raise ValueError("IP metadata mismatch")
        checked = set()
        for row in _artifact_view(path, "SHA256SUMS").read_text().splitlines():
            digest, name = row.split("  ", 1)
            f = _artifact_view(path, name)
            if f in checked or sha(f) != digest:
                raise ValueError(f"duplicate or stale checksum for {name}")
            checked.add(f)
        if not {manifest, path, *files.values(), path.parent / "README.md"} <= checked:
            raise ValueError("incomplete package checksums")
        count = len(checked)
    return Result(
        tool="ip.check",
        status="PASS",
        summary=f"{m['cell']} package integrity verified",
        artifacts={"package": runio.rel(path), "manifest": runio.rel(manifest)},
        metrics={
            "files": count,
            "timing": m["timing"],
            "integration": "NOT RUN",
            "schema": package["schema"],
            "kind": packages.category(m),
            "ip_version": package.get("version"),
            "pdk": m["pdk"],
            "pdk_version": packages.identity(m)["version"],
        },
    )


def catalog(args, ctx):
    """List local package indexes. Integrity remains an explicit ip.check."""
    from mg.output_paths import run_root

    entries = []
    if args.get("pdk"):
        from mg.pdk_profile import resolve

        args = dict(args, pdk=resolve(args["pdk"]).name)
    root = run_root()
    result = Result(tool="ip.catalog")
    for path in sorted(root.glob("*/*-ip/manifest.json")):
        try:
            path = _artifact_path(path, repository=Path(repo_root()))
            index = json.loads(path.read_text())
            if schema_id(index["schema"]) not in ("mg.ip/1", packages.SCHEMA):
                continue
            if any(args.get(k) and args[k] != index.get(k) for k in ("cell", "pdk")):
                continue
            entries.append(
                dict(
                    cell=index["cell"],
                    pdk=index["pdk"],
                    schema=index["schema"],
                    version=index.get("version"),
                    pdk_version=index.get("pdk_version", "unknown"),
                    kind=index.get("kind"),
                    package=runio.rel(path),
                )
            )
        except (ValueError, OSError, TypeError, KeyError) as exc:
            result.issue("IP_INDEX", str(exc), hint="Inspect " + runio.rel(path))
    result.data["packages"] = entries
    result.metrics.update(count=len(entries), verification="NOT RUN")
    return result.set("PARTIAL" if result.issues else "PASS", f"{len(entries)} local IP indexes")


def qualify(args, ctx):
    from mg.agent.handlers.ams import _load, harden

    checked = check(args, ctx)
    if checked.status != "PASS":
        checked.tool = "ip.qualify"
        return checked
    _, _, cfg = _load(args)
    if schema_id(cfg.get("schema")) == "mg.rtl/1":
        root = Path(repo_root())
        expected = _artifact_path(args["package"], repository=root)
        if not any(
            "package" in e and _artifact_path(e["package"], repository=root) == expected
            for e in cfg.get("spice_macros", [])
        ):
            raise ValueError("the specified IP package is not instantiated by this design")
        result = harden(args, ctx)
        result.tool = "ip.qualify"
        return result
    manifests = {
        _artifact_path(c["manifest"], repository=Path(repo_root()))
        for c in cfg["children"]
        if "manifest" in c
    }
    if _artifact_path(checked.artifacts["manifest"], repository=Path(repo_root())) not in manifests:
        raise ValueError("composition does not instantiate this IP package")
    if not any("rtl" in c for c in cfg["children"]):
        raise ValueError("qualification requires an RTL child")
    if cfg.get("std_cell_library", "gf180mcu_fd_sc_mcu7t5v0") != "gf180mcu_fd_sc_mcu7t5v0":
        raise ValueError("qualification requires the native GF180 7-track library")
    result = harden(args, ctx)
    result.tool = "ip.qualify"
    return result


def characterize(args, ctx):
    """Extract 50% delays on both edges for a sensitized, unate path."""
    checked = check(args, ctx)
    if checked.status != "PASS":
        checked.tool = "ip.characterize"
        return checked
    m, files = views(checked.artifacts["manifest"])
    packages.require_compatible(m, packages.installed_pdk(m["pdk"]))
    if packages.category(m) != "analog":
        raise ValueError("ip characterize requires analog full-RC SPICE input")
    inp, out = args["input"], args["output"]
    ports = {p["name"]: p["direction"] for p in m["ports"]}
    bias = args.get("bias", {})
    if ports.get(inp) != "input" or ports.get(out) != "output":
        raise ValueError("specify input/output directions when generating the macro")
    if set(bias) != {k for k, d in ports.items() if d == "input"} - {inp}:
        raise ValueError("bias all remaining inputs")
    from mg.pdk_profile import by_name
    from itertools import product

    profile = by_name(m["pdk"])
    nominal = (profile.default_corner, profile.supply_v, 27)
    grid = [nominal]
    if args.get("pvt"):
        voltages = (profile.supply_v, *profile.supply_range)
        grid.extend(x for x in product(profile.corners, voltages, (-40, 27, 125)) if x != nominal)
        grid.append((*nominal[:2], 25))
    minimum = min(v for _, v, _ in grid)
    if any(type(x) not in (int, float) or not 0 <= x <= minimum for x in bias.values()):
        raise ValueError(f"fixed input bias must stay inside 0..{minimum} V")
    results = []
    artifacts = {}

    def measure(point):
        corner, vdd, temp = point
        label = f"{corner}_{int(round(vdd * 1000))}mV_{temp}C".replace("-", "m")
        folder = ctx.run_dir / label
        folder.mkdir()
        arcs = _timing_grid(args, folder, m, files, ports, inp, out, bias, corner, vdd, temp)
        point = dict(corner=corner, vdd=vdd, temp=temp, arcs=arcs)
        if {p for p, d in ports.items() if d not in ("ground", "power")} == {inp, out}:
            lib = ctx.run_dir / (m["cell"] + "_" + label + ".lib")
            lib.write_text(
                _nominal_lib(
                    m["cell"], inp, out, args.get("negative", True), arcs, label=label, vdd=vdd, temp=temp
                )
            )
            point.update(lib=lib.name, lib_sha256=sha(lib))
        return point

    # Independent ngspice processes have separate decks and data directories.
    # Bound parallel model loading on SKY130 and preserve nominal-first order.
    from concurrent.futures import ThreadPoolExecutor

    ctx.stage(f"{profile.name} timing at {len(grid)} operating points")
    with ThreadPoolExecutor(max_workers=min(len(grid), 3 if profile.name == "sky130A" else 2)) as pool:
        results = list(pool.map(measure, grid))
    if "lib" in results[0]:
        artifacts["nominal_lib"] = runio.rel(ctx.run_dir / results[0]["lib"])
    path = ctx.run_dir / "timing.json"
    path.write_text(
        json.dumps(
            dict(
                cell=m["cell"],
                pdk=m["pdk"],
                pdk_build=m["pdk_build"],
                pex_sha256=sha(files["pex_spice"]),
                **results[0],
                points=results,
                input=inp,
                output=out,
                bias=bias,
            ),
            indent=2,
            allow_nan=False,
        )
    )
    artifacts["timing"] = runio.rel(path)
    count = sum(len(row["arcs"]) for row in results)
    return Result(
        tool="ip.characterize",
        status="PASS",
        summary=f"{count} timing observations over {len(results)} PVT points",
        metrics={"arcs": count, "points": len(results)},
        artifacts=artifacts,
    )


def _input_cap_pf(times, currents, trigger, vdd, edge):
    """Integrate source charge over one isolated transition after removing DC leakage."""
    import math

    samples = [(t, i) for t, i in zip(times, currents) if trigger - 2e-9 <= t <= trigger + 8e-9]
    if len(samples) < 3 or samples[0][0] > trigger - 1e-9 or samples[-1][0] < trigger + 7e-9:
        raise ValueError("incomplete input current window")
    baseline = samples[0][1]
    charge = sum((t1 - t0) * ((i1 + i0) / 2 - baseline) for (t0, i0), (t1, i1) in zip(samples, samples[1:]))
    cap = (-1 if edge == "rise" else 1) * charge * 1e12 / vdd
    if not math.isfinite(cap) or cap <= 0:
        raise ValueError("invalid effective input capacitance")
    return cap


def _timing_grid(args, folder, m, files, ports, inp, out, bias, corner, vdd, temp):
    from mg.analysis import Testbench
    from math import isfinite

    supplies = {k: vdd if d == "power" else 0 for k, d in ports.items() if d in ("power", "ground")}
    arcs = []
    grid = [(load, slew) for load in (10, 50, 100) for slew in (0.1, 0.5, 1.0, 3.6)]
    # Parsing the SKY130 library dominates a small transient. Drive independent
    # PEX copies from ideal sources to share one model load at each PVT point.
    batches = [grid] if m["pdk"] == "sky130A" else [[point] for point in grid]
    for batch in batches:
        tb = Testbench(
            files["pex_spice"].read_text(),
            m["cell"],
            pdk=m["pdk"],
            corner=corner,
            supplies=supplies,
            sources=bias,
            temp=temp,
            ngspice_threads=1,
            workdir=str(folder / str(len(arcs))),
        )
        channels = []
        tb.extra_lines.append(".option num_threads=1")
        for i, (load, slew) in enumerate(batch):
            src, dst = (f"mg_src_{i}", f"mg_dst_{i}") if i else (inp, out)
            pulse = f"PULSE(0 {vdd} 10n {slew}n {slew}n 20n 60n)"
            if not i:
                tb.sources[src] = pulse
                tb.loads[dst] = f"{load}f"
                current = f"i(vsrc{len(bias)})"
            else:
                if {src, dst}.intersection(p.lower() for p in tb.ports):
                    raise ValueError("timing probe collides with an existing pin")
                nodes = {inp.lower(): src, out.lower(): dst}
                connections = " ".join(nodes.get(p.lower(), p) for p in tb.ports)
                tb.extra_lines.extend(
                    [
                        f"Vstim{i} {src} 0 {pulse}",
                        f"Cstim{i} {dst} 0 {load}f",
                        f"Xstim{i} {connections} {m['cell']}",
                    ]
                )
                current = f"i(vstim{i})"
            tb.probes.extend([src, dst, current])
            channels.append((src, dst, current, load, slew))
        res = tb.tran("20p", "55n")
        if not res.ok or not res.x or res.x[-1] < 54.99e-9:
            raise ValueError("incomplete transient")
        for src, dst, current, load, slew in channels:
            for edge in ("rise", "fall"):
                output_edge = ("fall" if edge == "rise" else "rise") if args.get("negative", True) else edge
                trigger = res.cross(src, vdd / 2, edge)
                arrival = res.cross(dst, vdd / 2, output_edge)
                if (
                    trigger is None
                    or arrival is None
                    or not 0 < arrival - trigger < 20e-9
                    or not isfinite(arrival)
                ):
                    raise ValueError("output failed to follow input with the specified polarity")
                low, high = (0.2 * vdd, 0.8 * vdd) if output_edge == "rise" else (0.8 * vdd, 0.2 * vdd)
                start, stop = res.cross(dst, low, output_edge), res.cross(dst, high, output_edge)
                if start is None or stop is None or not start < arrival < stop:
                    raise ValueError("missing 20–80% transition")
                cap = _input_cap_pf(res.x, res.get(current), trigger, vdd, edge)
                arcs.append(
                    dict(
                        load_ff=load,
                        input_ramp_ns=slew,
                        input_cap_pf=cap,
                        output_edge=output_edge,
                        transition_ns=(stop - start) * 1e9,
                        delay_ns=(arrival - trigger) * 1e9,
                    )
                )
    return arcs


def _nominal_lib(cell, inp, out, negative, arcs, *, label="typical", vdd=3.3, temp=27):
    """One sensitized path only. Emit only for a single-input, single-output IP."""
    import math

    if not all(re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", p) for p in (cell, inp, out)):
        raise ValueError("Liberty requires simple pin names")
    grid = {(a["output_edge"], a["input_ramp_ns"], a["load_ff"]): a for a in arcs}
    ramps = (0.1, 0.5, 1.0, 3.6) if any(a["input_ramp_ns"] == 3.6 for a in arcs) else (0.1, 0.5, 1.0)
    expected = {(edge, slew, load) for edge in ("rise", "fall") for slew in ramps for load in (10, 50, 100)}
    if len(arcs) != len(expected) or grid.keys() != expected:
        raise ValueError("incomplete or duplicate timing grid")
    tables = []
    for edge in ("rise", "fall"):
        for kind, metric in ((f"cell_{edge}", "delay_ns"), (f"{edge}_transition", "transition_ns")):
            rows = []
            for ramp in ramps:
                values = [grid[edge, ramp, load][metric] for load in (10, 50, 100)]
                if any(not math.isfinite(v) or v <= 0 for v in values):
                    raise ValueError("invalid timing table")
                rows.append('"' + ", ".join(f"{v:.9g}" for v in values) + '"')
            tables.append(f'        {kind} (grid3) {{ values ({", ".join(rows)}); }}')
    caps = [a.get("input_cap_pf") for a in arcs]
    capacitance = ""
    if any(c is not None for c in caps):
        if not all(c is not None and math.isfinite(c) and c > 0 for c in caps):
            raise ValueError("invalid input capacitance grid")
        capacitance = f" capacitance : {max(caps):.9g};"
    return f"""/* PEX path. Maximum measured effective input capacitance when present. */
library ({cell}_{label}) {{
  delay_model : table_lookup;
  time_unit : "1ns";
  capacitive_load_unit (1,pf);
  voltage_unit : "1V";
  nom_voltage : {vdd};
  nom_temperature : {temp};
  nom_process : 1;
  input_threshold_pct_rise : 50;
  input_threshold_pct_fall : 50;
  output_threshold_pct_rise : 50;
  output_threshold_pct_fall : 50;
  slew_lower_threshold_pct_rise : 20;
  slew_upper_threshold_pct_rise : 80;
  slew_lower_threshold_pct_fall : 20;
  slew_upper_threshold_pct_fall : 80;
  lu_table_template (grid3) {{
    variable_1 : input_net_transition;
    variable_2 : total_output_net_capacitance;
    index_1 ("{", ".join(f"{0.6 * r:.2f}" for r in ramps)}");
    index_2 ("0.01, 0.05, 0.10");
  }}
  cell ({cell}) {{
    is_macro_cell : true;
    pin ({inp}) {{ direction : input;{capacitance} }}
    pin ({out}) {{
      direction : output;
      function : "{'!' if negative else ''}{inp}";
      timing () {{
        related_pin : "{inp}";
        timing_sense : {'negative' if negative else 'positive'}_unate;
{chr(10).join(tables)}
      }}
    }}
  }}
}}
"""
