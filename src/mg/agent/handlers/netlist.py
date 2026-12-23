"""netlist.check."""

from __future__ import annotations

from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import profile_for, read_netlist, record


def check(args, ctx) -> Result:
    if any(k in args for k in ("top", "model_map", "spice_units")):
        return lower(args, ctx, "netlist.check", check)
    if "components" in args:
        from mg.agent.handlers.components import check as check_components

        return check_components(args, ctx)
    from mg.netlist_check import check_netlist

    r = Result(tool="netlist.check")
    text, path = read_netlist(args)
    from mg.agent.cli import UsageError

    try:
        prof = profile_for(args, text)
    except UsageError:
        raise
    except ValueError as e:
        r.set("FAIL", str(e))
        r.issue("PDK_UNKNOWN", str(e), hint="run mg pdk list and specify the matching --pdk")
        return r
    out = check_netlist(text, prof)
    for i in out["issues"]:
        r.issues.append(i)
    r.metrics = out["metrics"]
    r.metrics["pdk"] = prof.name
    r.data = {
        "devices": [
            {k: d[k] for k in ("name", "model", "kind", "nodes", "layout", "alias_of") if k in d}
            for d in out["devices"]
        ]
    }
    n_err = len(r.errors)
    n_warn = sum(1 for i in r.issues if i["severity"] == "warning")
    unsupported = [i for i in r.issues if i["code"] == "LAYOUT_UNSUPPORTED"]
    m = out["metrics"]
    shape = (
        f"{m.get('devices', 0)} devices ({m.get('mos', 0)} MOS), "
        f"{m.get('nets', 0)} nets, max degree {m.get('max_net_degree', 0)}"
    )
    if n_err:
        r.set("FAIL", f"{n_err} error(s), {n_warn} warning(s) in {path.name}: {shape}")
        r.next = ["fix the errors listed in issues, then re-run mg netlist check"]
    elif any(i["code"] == "UNSUPPORTED_ELEMENT" for i in r.issues):
        r.set("PARTIAL", f"unverified element types block layout on {prof.name} ({shape})")
        r.next = ["review unsupported elements before simulation and layout"]
    elif unsupported:
        r.set(
            "PARTIAL",
            f"simulation-ready, but {len(unsupported)} device(s) cannot be laid out on {prof.name}: {shape}",
        )
        r.next = [f"mg sim run {runio.rel(path)} --analysis op"]
    else:
        r.set(
            "PASS", f"{path.name} OK on {prof.name}: {shape}" + (f"; {n_warn} warning(s)" if n_warn else "")
        )
        nl = runio.rel(path)
        r.next = [f"mg sim run {nl} --analysis op"]
        if not (m.get("extracted_model_aliases") or m.get("lumped_elements")):
            # extraction-form netlists are simulation-only, never a layout input
            r.next.append(f"mg layout generate {nl}")
    if args.get("resistor_alternative") and prof.name == "sky130A" and r.status == "PASS":
        from mg.sky_resistor import offer

        offer(text, r, ctx, args.get("design"))
    record(args.get("design"), netlist_valid=(n_err == 0))
    return r


def lower(args, ctx, tool, callback=None, *, snapshots=None):
    """Use one source and one technology for check, plan and checked generation."""
    import hashlib
    import json
    from pathlib import Path
    from mg.agent.handlers import workspace_netlist
    from mg.agent.handlers.optimize import check_source
    from mg.config import repo_root
    from mg.output_paths import _artifact_path, new_run_directory
    from mg.pdk_profile import resolve
    from mg.elaboration import for_profile, read_hierarchy
    from mg.netlist_check import validate_layout_netlist

    result = Result(tool=tool)
    try:
        if not args.get("top"):
            raise ValueError("specify --top when translating models or units")
        raw = args.get("netlist") or workspace_netlist(args.get("design"))
        if not raw:
            raise ValueError("provide a netlist or design workspace")
        check_source(str(raw))
        path = Path(raw).expanduser()
        if not path.is_absolute() and path.is_file():
            path = path.absolute()
        source = _artifact_path(path, repository=Path(repo_root()), authorized_root=Path.cwd())
        if source.suffix.lower() not in (".spice", ".sp", ".cir", ".spi", ".ckt"):
            raise ValueError("expected a SPICE source")
        profile = resolve(args.get("pdk") or "gf180mcuD")
        text, input_files = read_hierarchy(source, snapshots=snapshots)
        hierarchy = []
        flat, origins = for_profile(
            text,
            args["top"],
            profile,
            args.get("model_map"),
            args.get("spice_units", "native"),
            components=args.get("components"),
            hierarchy=hierarchy,
        )
        if "components" not in args:
            validate_layout_netlist(flat, profile)
    except (ValueError, OSError) as exc:
        result.issue(
            "ELABORATION_FAILED",
            str(exc),
            hint="Check top, model mapping, W/L units, parameter scopes and PDK.",
        )
        return result.set("FAIL", str(exc))

    target = (getattr(ctx, "run_dir", None) or new_run_directory("runs", "netlist-elaborate")) / "elaboration"
    target.mkdir(parents=True, exist_ok=True)
    path = target / "flat.spice"
    path.write_text(flat)
    mapping = target / "instances.json"
    mapping.write_text(json.dumps(origins, indent=2))
    meta = dict(
        top=flat.split()[1] if args["top"].lower() == "auto" else args["top"],
        pdk=profile.name,
        leaf_count=len(origins),
        model_map=args.get("model_map", {}),
        spice_units=args.get("spice_units", "native"),
        source_sha256=input_files[source.name],
        source_files=input_files,
        subcircuit_instances=len(hierarchy) - 1,
        depth=max(len(item["path"].split("/")) if item["path"] else 0 for item in hierarchy),
        flat_sha256=hashlib.sha256(flat.encode()).hexdigest(),
    )
    tree = target / "hierarchy.json"
    tree.write_text(json.dumps(hierarchy, indent=2))
    manifest = target / "source.json"
    manifest.write_text(json.dumps(meta, indent=2))
    call = {key: value for key, value in args.items() if key not in ("top", "model_map", "spice_units")}
    call.update(netlist=str(path), pdk=profile.name)
    if callback is None:
        result = check(call, ctx)
        result.tool = tool
        result.artifacts["netlist"] = runio.rel(path)
    else:
        # Manual placement and isolation already have a qualified engine.
        # Keep those requests intact. Never drop constraints on a retry.
        if (
            tool in ("layout.generate", "layout.plan")
            and "components" not in args
            and not any(
                call.get(k) is not None
                for k in (
                    "hints",
                    "placement",
                    "router",
                    "isolation",
                    "fixed_geometry",
                    "macro_config",
                    "tt_power_pins",
                    "config",
                )
            )
            and call.get("verify", True)
            and not call.get("forbid_metal5")
        ):
            call["hints"] = {
                "routing_style": "unified",
                "placement_style": "hybrid",
                "placement_order": "connectivity",
            }
        if tool == "layout.generate" and args.get("physical_hierarchy"):
            from mg.agent.handlers.components import generate_hierarchy

            result = generate_hierarchy(args, ctx, text, profile)
        else:
            result = callback(call, ctx)
    result.artifacts.update(
        flat_netlist=runio.rel(path),
        instances=runio.rel(mapping),
        source_manifest=runio.rel(manifest),
        hierarchy=runio.rel(tree),
    )
    result.metrics["elaboration"] = meta
    return result


def elaborate(args, ctx):
    return lower(args, ctx, "netlist.elaborate")
