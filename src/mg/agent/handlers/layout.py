"""Prepare, generate, edit and inspect layouts through the MG tool registry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mg.placement_engine import HintError

from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import (
    ensure_pdk,
    pdk_kwargs,
    load_obj,
    profile_for,
    read_netlist,
    record,
    subckt_name,
)
from mg.config import repo_root


def load_macro_config(value, label="macro_config"):
    """Read only repository JSON configuration, never secret/external paths."""
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        return json.loads(value)
    if isinstance(value, str) and not value.lstrip().startswith(("{", "[")):
        path = Path(value)
        if (
            path.is_absolute()
            or ".." in path.parts
            or any(p.casefold().startswith(".env") for p in path.parts)
        ):
            raise ValueError(
                f"{label} must be a repository-relative JSON path without secrets or parent traversal"
            )
        root = Path(repo_root()).resolve()
        resolved = (root / path).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"{label} resolves outside the worktree")
        if any(p.casefold().startswith(".env") for p in resolved.relative_to(root).parts):
            raise ValueError(f"{label} must not resolve to a secret file")
        if resolved.suffix.lower() != ".json":
            raise ValueError(f"{label} file must be JSON")
        value = str(resolved)
    return load_obj(value, label)


def raw_fixed_geometry(args):
    """The ``fixed_geometry`` manifest of ``args`` as an object (``tt_power_pins``
    folded in), or None. Not yet validated against a PDK."""
    value = args.get("fixed_geometry")
    if value is None:
        if args.get("tt_power_pins"):
            from mg.agent.cli import UsageError

            raise UsageError("tt_power_pins needs a fixed_geometry manifest")
        return None
    raw = load_macro_config(value, "fixed_geometry")
    if isinstance(raw, list):
        raw = {"entries": raw}
    if args.get("tt_power_pins") and isinstance(raw, dict):
        raw = {**raw, "tt_power_pins": True}
    return raw


def resolve_fixed_geometry(args, prof=None):
    """Validated manifest for ``prof`` (default: the PDK of ``args``) or None;
    a bad manifest is a usage error, raised before any layout work."""
    from mg.agent.cli import UsageError
    from mg import fixed_geometry

    try:
        raw = raw_fixed_geometry(args)
        if raw is None:
            return None
        if prof is None:
            from mg.agent.handlers import _router_profile

            prof = _router_profile(args)
        if prof is None:
            raise UsageError("fixed_geometry needs a resolvable PDK; pass --pdk")
        return fixed_geometry.normalize(raw, prof)
    except UsageError:
        raise
    except (ValueError, OSError) as e:
        raise UsageError(f"fixed_geometry: {e}") from e


def apply_fixed_check(r: Result, check) -> None:
    """Fold a ``fixed_geometry.evaluate`` verdict into the envelope: per-class
    preserved counts on PASS, FIXED_GEOMETRY_CHANGED / TT_POWER_PIN issues and
    FAIL otherwise."""
    r.metrics["fixed_geometry"] = check["fixed_geometry"]
    r.metrics["fixed_geometry_check"] = {
        "counts": check["counts"],
        "tt_checked": check["tt_checked"],
        "tt_checked_entries": check.get("tt_checked_entries", 0),
        "tt_power_pin_violations": len(check["tt_power_pin"]),
    }
    if check.get("nets"):
        r.metrics["fixed_geometry_nets"] = check["nets"]
    r.metrics["fixed_geometry_net_verification"] = check.get("net_verification", "n/a")
    if str(check.get("net_verification", "")).startswith("NOT RUN"):
        r.issue(
            "FIXED_GEOMETRY_NETS_NOT_VERIFIED",
            check["net_verification"],
            severity="warning",
            hint="net-carrying fixed shapes were compared for preservation only",
        )
    for i in check["issues"]:
        extra = {k: v for k, v in i.items() if k not in ("code", "message", "hint")}
        r.issue(i["code"], i["message"], hint=i["hint"], **extra)
    if check["status"] != "PASS":
        codes = ", ".join(sorted({i["code"] for i in check["issues"]}))
        r.set("FAIL", f"{r.summary}; {codes}".lstrip("; "))


def _drc_issues(r: Result, res: dict) -> None:
    drc = res.get("drc") or {}
    rules = drc.get("rules_violated") or []
    if drc and not drc.get("clean"):
        r.issue(
            "DRC_MAGIC",
            f"Magic DRC: {drc.get('summary')}",
            hint="open the report in artifacts.magic_drc; most layout DRC "
            "errors come from spacing between devices — try a larger "
            "placement channel_x/channel_y",
            rules=rules[:10] or None,
        )
    s = res.get("drc_signoff") or {}
    verdict = s.get("verdict")
    if verdict and verdict != "PASS":
        code = "DRC_ENGINE_UNAVAILABLE" if verdict == "CONFIGURATION_FAILURE" else "DRC_SIGNOFF"
        r.issue(
            code,
            f"DRC sign-off {verdict}: {s.get('reason', '')}"[:400],
            hint=(
                "run `mg doctor`; a sign-off engine that did not run is a failure, not a pass"
                if code == "DRC_ENGINE_UNAVAILABLE"
                else None
            ),
        )
        for eng in s.get("results") or []:
            for rule, n in sorted((eng.get("rules") or {}).items(), key=lambda kv: -kv[1])[:6]:
                r.issue(
                    "DRC_RULE",
                    f"{eng.get('engine')}: {rule} x{n}",
                    severity="error",
                    rule=rule,
                    engine=eng.get("engine"),
                )


def _lvs_issues(r: Result, res: dict) -> None:
    lvs = res.get("lvs") or {}
    if lvs.get("match"):
        return
    summ = lvs.get("summary") or {}
    msg = summ.get("message") if isinstance(summ, dict) else str(summ)
    r.issue(
        "LVS_MISMATCH",
        f"LVS: {msg}",
        hint="compare the extracted netlist (artifacts.extracted) with the "
        "schematic; missing devices usually mean a device could not be "
        "built, extra nets usually mean an open route",
        devices=summ.get("device_mismatch") if isinstance(summ, dict) else None,
        nets=summ.get("net_mismatch") if isinstance(summ, dict) else None,
    )


def _connectivity_issues(r: Result, ver: dict) -> None:
    if not ver or ver.get("clean"):
        return
    for kind, key in (
        ("OPEN", "open_details"),
        ("SHORT", "short_details"),
        ("NO_ACCESS", "missing_access_details"),
        ("INTERNAL_DRC", "drc_details"),
    ):
        for d in (ver.get(key) or [])[:5]:
            r.issue(
                kind,
                str(d),
                hint={
                    "OPEN": "a net did not fully route; see layout view failures",
                    "SHORT": "two nets touch; move the devices apart with hints",
                    "NO_ACCESS": "a device terminal has no reachable port",
                }.get(kind),
            )


def layout_router_config(prof, router):
    """RouterConfig for ``prof``: its routing policy, then the caller's keys.

    A profile without a ``routing_policy`` (GF180) gives exactly
    ``RouterConfig(verbosity=1, **router)`` as before.
    """
    from mg.router import RouterConfig

    return RouterConfig.for_profile(prof, **{"verbosity": 1, **(router or {})})


def metal5_check_wanted(args) -> bool:
    """True when the PDK's reserved Metal5 must be absent: the TinyTapeout
    preset was requested, or ``forbid_metal5`` was set."""
    router = args.get("router")
    preset = router.get("preset") if isinstance(router, dict) else router
    return bool(args.get("forbid_metal5") or preset)


def apply_metal5_check(r: Result, prof, gds_path, min_rail_um=None) -> None:
    """Scan ``gds_path`` for drawing shapes on the PDK's reserved Metal5.

    PASS records ``metal5_shapes: 0``. Any shape adds a ``NO_METAL5`` error
    issue (count and a few bboxes) and turns the result into FAIL.
    """
    from mg.routing_policy import scan_forbidden_metal

    scan = scan_forbidden_metal(gds_path, prof)
    r.metrics["metal5_shapes"] = scan["shapes"]
    r.metrics["metal5_check"] = {
        "layer": scan["layer"],
        "gds_layer": scan["gds_layer"],
        "by_datatype": scan["by_datatype"],
        "bboxes": scan["bboxes"],
    }
    if scan["shapes"]:
        r.issue(
            "NO_METAL5",
            f"{scan['shapes']} shape(s) on {scan['layer']} (GDS layer {scan['gds_layer']}, "
            f"by datatype {scan['by_datatype']}); first bboxes [x0,y0,x1,y1] um: {scan['bboxes']}",
            hint="Metal5 is reserved for the TinyTapeout power grid; route and place rails on "
            "Metal1-Metal4 (--router tinytapeout) and remove any Metal5 use",
            shapes=scan["shapes"],
            bboxes=scan["bboxes"],
        )
        r.set("FAIL", f"{r.summary}; NO_METAL5: {scan['shapes']} shape(s) on {scan['layer']}".lstrip("; "))
    for rail in r.metrics.get("power_rails") or []:
        if min_rail_um is not None and rail["width_um"] + 1e-9 < min_rail_um:
            r.issue(
                "TT_RAIL_WIDTH",
                f"supply rail {rail['net']} is {rail['width_um']} um wide, "
                f"below the {min_rail_um} um TinyTapeout power-pin minimum",
                hint="widen the supply rails",
                net=rail["net"],
            )
            r.set("FAIL", f"{r.summary}; TT_RAIL_WIDTH {rail['net']}")


def generate(args, ctx) -> Result:
    """layout.generate. A TinyTapeout preset (or ``forbid_metal5``) adds the
    post-layout Metal5 scan on top of the layout, sign-off and PEX legs."""
    if "optimize_area" in args:
        args = dict(args)
        if args.pop("optimize_area"):
            from mg.agent.handlers import area_search

            return area_search.run(args, ctx)
    if "component_slots" in args and ("components" not in args or args.get("top") or args.get("physical_hierarchy")):
        return Result(tool="layout.generate").set("FAIL", "component_slots needs a flat component assembly")
    if args.get("wide_rf_bus") and ("components" not in args or args.get("top") or args.get("physical_hierarchy")):
        return Result(tool="layout.generate").set("FAIL", "wide_rf_bus requires a flat component assembly")
    if "resistor_alternative" in args:
        from mg.sky_resistor import generate_alternative

        args = dict(args)
        if args.pop("resistor_alternative"):
            return generate_alternative(args, ctx, generate)
    if (args.get("physical_hierarchy") and not args.get("top")) or (
        "em_ports" in args and not args.get("physical_hierarchy")
    ):
        return Result(tool="layout.generate").set(
            "FAIL", "Use --top and --physical-hierarchy for hierarchical layout and EM"
        )
    if any(k in args for k in ("top", "model_map", "spice_units")):
        from mg.agent.handlers.netlist import lower

        return lower(args, ctx, "layout.generate", generate)
    if "components" in args:
        from mg.agent.handlers.components import generate as assemble

        return assemble(args, ctx)
    if args.get("antenna_diodes"):
        return Result(tool="layout.generate").set("FAIL", "antenna_diodes applies to component assemblies")
    from mg import pdk_profile
    from mg.placement_engine import HintError

    if "rc_candidates" in args:
        from mg.agent.handlers import rc_search

        return rc_search.run(args, ctx)
    from mg.agent.handlers import pair_feedback

    request = args
    args = dict(args)
    fixed = resolve_fixed_geometry(args)
    try:
        r = _generate(args, ctx)
    except HintError as e:
        return _hint_failed(Result(tool="layout.generate"), e)
    if (
        r.metrics.get("inferred_pin_groups")
        and not r.metrics.get("all_pass")
        and r.metrics.get("drc_signoff") in ("PASS", "FAIL")
        and args.get("macro_config") is None
    ):
        # Retry only an automatically chosen floorplan. Keep both reports
        # and never retry explicit groups or relax the verification gates.
        from mg.agent.handlers.flow import _call

        trial = _call("layout.generate", dict(args, macro_config={}), ctx, "default_pins")
        if trial.metrics.get("all_pass") and trial.metrics.get("pex"):
            trial.metrics["rejected_pin_groups"] = r.metrics["inferred_pin_groups"]
            if r.artifacts.get("gds"):
                trial.artifacts["rejected_gds"] = r.artifacts["gds"]
            # The request and final envelope belong to the outer job.
            trial.run_dir = runio.rel(ctx.run_dir)
            (ctx.run_dir / "default_pins.selected").touch()
            trial.issue(
                "INFERRED_PINS_REJECTED",
                r.summary,
                severity="warning",
                hint="default pin placement selected after fresh verification",
            )
            return trial
        r.metrics["default_pin_retry"] = trial.status
    strategy = r.metrics.get("floorplan", {}).get("strategy")
    retry_pair = (
        strategy in ("differential_bank", "matched_ota")
        and [e["code"] for e in r.errors] == ["PAIR_RC"]
        and "input_landing_nm" not in (load_obj(args.get("hints"), "hints") or {})
    )
    if (
        (retry_pair or (r.status == "PASS" and strategy == "weighted_channels"))
        and r.metrics.get("layout_profile") == "professional"
        and r.metrics.get("diff_pairs")
    ):
        from mg.agent.handlers.hybrid_balance import balance

        r.metrics["pair_limits"]["max_extracted_fraction"] = 0.02
        r = balance(args, ctx, r)
    pdk = r.metrics.get("pdk")
    if pdk and r.metrics.get("routing_policy"):
        from mg.routing_policy import physical_policy

        prof = pdk_profile.resolve(pdk)
        r.metrics["routing_physical"] = physical_policy(prof, r.metrics["routing_policy"])
        gds = r.artifacts.get("gds")
        if metal5_check_wanted(args) and gds and Path(gds).exists():
            preset = (args["router"] or {}).get("preset")
            min_rail = (prof.routing_presets.get(preset or "tinytapeout") or {}).get("min_rail_width_um")
            apply_metal5_check(r, prof, gds, min_rail if preset else None)
        elif metal5_check_wanted(args):
            r.issue(
                "NO_METAL5_NOT_RUN", "no GDS was produced, so the Metal5 scan did not run", severity="warning"
            )
    if fixed is not None:
        pair = getattr(r, "fixed_result", None)  # (manifest as laid out, its verdict), set by _generate
        if pair is not None:
            laid_out, check = pair
            apply_fixed_check(r, check)
            report = ctx.run_dir / "fixed_geometry.json"
            report.write_text(json.dumps({"manifest": laid_out, "check": check}, indent=1, default=str))
            r.artifacts["fixed_geometry"] = runio.rel(report)
        else:
            r.issue(
                "FIXED_GEOMETRY_NOT_RUN",
                "no GDS was produced, so the fixed-geometry comparison did not run",
                hint="fix the layout failure first",
            )
            if r.status in ("PASS", "PARTIAL"):
                r.set("FAIL", f"{r.summary}; FIXED_GEOMETRY_NOT_RUN".lstrip("; "))
    if fixed is None and pair_feedback.automatic(request):
        return pair_feedback.refine(request, ctx, r)
    return r


def _prepare(args, r: Result):
    """What layout.generate and layout.plan share: the netlist, the PDK, the
    pre-layout netlist check, the hints and the placement/router configs.
    Returns None (with ``r`` already carrying the failure) when the call
    cannot go on."""
    from types import SimpleNamespace
    from mg.agent.handlers import resolve_router_config
    from mg.centroid import needs_capacitor_placement
    from mg.body_domains import required as needs_body_domains

    text, path = read_netlist(args)
    prof = profile_for(args, text)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return None
    from mg.netlist_check import check_netlist, expand_cap_multipliers

    pre = check_netlist(text, prof)
    blocking = [i for i in pre["issues"] if i["severity"] == "error" or i["code"] == "LAYOUT_UNSUPPORTED"]
    if blocking:
        for i in blocking:
            r.issues.append(i)
        r.set("FAIL", f"netlist not layout-ready: {len(blocking)} blocking issue(s)")
        r.next = [f"mg netlist check {runio.rel(path)}"]
        return None
    text = expand_cap_multipliers(text, prof)
    if prof.is_ihp and isinstance(args.get("hints"), str):
        from mg.agent.handlers.optimize import check_source

        check_source(args["hints"])
        if Path(args["hints"]).suffix.lower() != ".json":
            raise ValueError("IHP hints require a JSON file")
    hints = load_obj(args.get("hints"), "hints") or {}
    macro_config = load_macro_config(args.get("macro_config"))
    fixed_raw = raw_fixed_geometry(args)
    # A recognized bank needs the hybrid unit placer. Preserve explicit
    # backend, macro, floorplan and router choices, including project configs.
    if (
        not hints
        and macro_config is None
        and fixed_raw is None
        and "edits" not in args
        and not any(args.get(k) for k in ("config", "router", "placement", "forbid_metal5", "isolation"))
        and args.get("verify", True)
        and (needs_capacitor_placement(pre) or needs_body_domains(pre, prof))
    ):
        automatic = {"routing_style": "hybrid"}
        if not resolve_router_config(dict(args, hints=automatic)):
            hints = args["hints"] = automatic
    args["router"] = resolve_router_config(args)
    from mg.ihp_context import explicit_native
    from mg.unified_layout import isolation_hints, requested

    from mg.adaptive_hv import cell_placement, manual_hints

    hints = manual_hints(isolation_hints(prof, hints, args.get("isolation")))
    if explicit_native(prof, hints) or requested(hints):
        isolation = args.get("isolation")
        if isolation is not None and requested(hints):
            from mg.unified_layout import with_isolation

            hints = with_isolation(hints, isolation)
            isolation = None
        if (
            macro_config is not None
            or fixed_raw is not None
            or args.get("placement")
            or args.get("router")
            or isolation
            or (args.get("layout_profile") == "professional" and args.get("pex_mode", 3) != 3)
            or args.get("forbid_metal5")
            or not args.get("verify", True)
        ):
            raise ValueError("This layout backend requires its native routing and verification")
        return SimpleNamespace(
            text=text,
            path=path,
            prof=prof,
            hints=hints,
            macro_config=None,
            fixed_raw=None,
            pcfg=hints,
            rcfg=None,
        )
    from mg.placement_engine import PlacementConfig

    pcfg = PlacementConfig(verbosity=1, hints=hints, **(args.get("placement") or {}))
    rcfg = layout_router_config(prof, args.get("router"))
    if cell_placement(hints):
        rcfg.direction_mode = "strict"
        if "ripup_iterations" not in (args.get("router") or {}):
            rcfg.ripup_iterations = 4
    # routing intent in the hints file: structure checked here so both
    # layout.plan and layout.generate fail fast (unknown nets: pipeline)
    from mg.routing_intent import validate_net_rules, validate_power

    validate_net_rules(hints.get("nets"), rcfg.routing_layers)
    validate_power(hints.get("power"))
    return SimpleNamespace(
        text=text,
        path=path,
        prof=prof,
        hints=hints,
        macro_config=macro_config,
        fixed_raw=fixed_raw,
        pcfg=pcfg,
        rcfg=rcfg,
    )


def _default_frame(prof, hints, macro_config, professional=False):
    """The macro config a run gets when the caller gave none.

    Generate, plan and edit share it: the frame is part of the outline that the
    rows are chosen for, so a plan without it could show other rows.
    """
    from mg.adaptive_hv import cell_placement

    framed = prof.is_ihp or (professional and prof.name == "sky130A")
    if macro_config is None and framed and not cell_placement(hints):
        return {"guardring": "ordinary"}
    return macro_config


def _hint_failed(r: Result, e: HintError) -> Result:
    """A placement hint the placer refused, as a design failure the agent can
    act on: the code token, the message, and a path into the hints file."""
    r.issue(
        e.code,
        str(e),
        hint=_HINT_HELP.get(e.code, "fix the entry named by `ref` in the hints file"),
        ref=e.ref or None,
    )
    r.set("FAIL", f"placement hints rejected: {e.code}" + (f" at {e.ref}" if e.ref else ""))
    r.next = ["mg layout plan --netlist <netlist> --hints <hints.json>  (validates hints in seconds)"]
    return r


_HINT_HELP = {
    "HINT_EDIT_INVALID": "inspect slots and rigid groups, unlock the device or adjust the move",
    "HINT_EDIT_STALE": "repeat the original netlist and settings or create a fresh layout edit",
    "HINT_INVALID": "the hints file has a malformed or unknown entry; see `mg tools layout.generate`",
    "HINT_UNKNOWN_DEVICE": "use device names exactly as in the netlist",
    "LAYOUT_STRIP": "single-row, high-aspect floorplan: split into rows (rows/order/wrap) or use an array",
    "LOW_DENSITY": "active area is a small share of the bbox: tighten gaps/rows (threshold: PDK profile layout_quality)",
    "PIN_BLOCKED": "a terminal has no usable access point: move the covering device or zone (ref names the hint)",
    "CONSTRAINT_UNMET": "a declared symmetry pair or guard ring is not in the GDS: see constraint_report.json",
    "HINT_SPEC_OVERRIDE": "delete the key: W, L, nf, m, model and nets are read from the netlist",
    "HINT_ORIENT_UNSUPPORTED": "leave this device at R0, or orient only plain MOS devices outside matched arrays",
    "HINT_SYMMETRY_INVALID": "declare pairs of two different devices of the same kind and model; the axis is 'y'",
    "HINT_GUARD_BULK": "guard only devices that share one bulk net, one guard entry per well",
    "HINT_GUARD_KIND": "make `kind` match the devices (nfet for NMOS, pfet for PMOS)",
    "HINT_GUARD_OVERLAP": "put the guarded devices side by side so no other device is inside the ring",
    "HINT_GUARD_UNSUPPORTED": "leave isolated or array devices out of the guard",
    "HINT_ALIGN_CONFLICT": "give each block one reference and avoid reference cycles",
    "HINT_NET_UNKNOWN": "name nets exactly as in the netlist (see the `nets` list in `mg layout view`)",
    "HINT_NET_RULE_INVALID": "nets.<NET> takes width (um), via_cuts (int), layers (routing layers), priority, "
    "spacing (um), waypoints ([[x, y, layer], ...]); fix the entry named by `ref`",
    "HINT_DIFF_PAIR_INVALID": "nets.diff_pairs is [{p, n, axis: \"auto\"|{x: um}}]: two distinct existing signal "
    "nets, each in at most one pair; fix the entry named by `ref`",
    "HINT_SHIELD_INVALID": "nets.shield is [{net, with, width?, gap?, layers?}]: `with` must be a ground or "
    "power net different from `net`; fix the entry named by `ref`",
    "HINT_POWER_INVALID": "power takes rail_width, margin, drop_pitch (um), layer, ring {sides: 2|4, width, layer}; "
    "fix the entry named by `ref`",
    "HINT_PATTERN_INVALID": "the pattern must name two compatible devices, each as often as it has fingers (nf x m)",
}


def differential_pins(ports):
    """Keep the N/S edges available for mirrored signal pins about the vertical axis.

    The names do not tell which transistor stands on the left, so the pins
    follow the placement.
    """
    names = {port.lower(): port for port in ports}
    if not {"vdd", "vss"} <= names.keys():
        return None
    groups = []
    for stems, edge in [(("in", "vin"), "N"), (("out", "vout"), "S")]:
        for stem in stems:
            if {stem + "n", stem + "p"} <= names.keys():
                pins = [names[stem + "n"], names[stem + "p"]]
                groups.append({"pins": pins, "edge": edge, "symmetric": True, "ordered": False})
                break
    # Multiple pairs compete for feedthroughs. Preserve the default floorplan
    # until explicit pin groups are supplied for these macros.
    if len(groups) == 1:
        return {"pins": {names["vdd"]: {"edge": "W"}, names["vss"]: {"edge": "E"}}, "groups": groups}


def _unbalanced(metrics):
    return [
        pair
        for pair in metrics.get("diff_pairs", [])
        if pair["mismatch_um"] > 0.05 * max(pair["length_p_um"], pair["length_n_um"])
        or pair["vias_p"] != pair["vias_n"]
    ]


def _balance_gate(r):
    unbalanced = _unbalanced(r.metrics)
    r.metrics["unbalanced_pairs"] = unbalanced
    r.metrics["pair_limits"] = {"max_length_fraction": 0.05, "equal_via_count": True}
    if unbalanced:
        r.issue(
            "PAIR_IMBALANCE",
            "Route length mismatch exceeds 5% or via counts differ",
            hint="Inspect diff_pairs and change pin placement or axis",
        )
    return not unbalanced


def _pair_objection(res):
    """The balance gate of the professional profile, asked while the rows can still change."""
    return "left pair routes unbalanced" if _unbalanced(res["context"].metrics) else None


def _generate(args, ctx) -> Result:
    """Validate once, then keep each engine's result and artifact schema together."""
    from mg.ihp_context import explicit_native
    from mg.unified_layout import requested

    result = Result(tool="layout.generate")
    prepared = _prepare(args, result)
    if prepared is None:
        return result
    cell = subckt_name(prepared.text)
    if explicit_native(prepared.prof, prepared.hints) or requested(prepared.hints):
        return _generate_native(args, ctx, prepared, cell, result)
    return _generate_context(args, ctx, prepared, cell, result)


def _retry_mim_vias(pdk, hints, run):
    """Restrict the single layout retry to an isolated GF180 Via4 antenna violation."""
    if not isinstance(hints, dict) or pdk != "gf180mcuD" or "mim_antenna_relief" in hints:
        return False
    if (
        hints.get("routing_style") not in ("hybrid", "adaptive_hv")
        and hints.get("placement_style") != "hybrid"
    ):
        return False
    drc = run["drc_signoff"]
    rules = {rule for row in drc.get("results", ()) for rule in row.get("rules", {})}
    return (
        drc.get("verdict") == "FAIL"
        and rules == {"ANT.16_i_ANT.12"}
        and run["lvs"].get("match")
        and run["verification"].get("clean")
        and run["pex_evidence"].get("valid")
    )


def _antenna_layers(pdk, hints, run):
    """Only attempt a jump for an identified, lower-level antenna rule."""
    if not isinstance(hints, dict) or "antenna_jump_layers" in hints:
        return []
    if (
        hints.get("routing_style") not in ("hybrid", "adaptive_hv")
        and hints.get("placement_style") != "hybrid"
    ):
        return []
    drc = run["drc_signoff"]
    rules = {rule for row in drc.get("results", ()) for rule in row.get("rules", {})}
    if pdk == "gf180mcuD":
        levels = {"ANT.16_i_ANT.3": 2, "ANT.16_i_ANT.4": 3}
    elif pdk in ("ihp-sg13g2", "ihp-sg13cmos5l"):
        levels = {f"Ant.{rule}_Metal{k}": k for rule in ("b", "e") for k in (2, 3)}
    else:
        return []
    if drc.get("verdict") != "FAIL" or not rules <= levels.keys():
        return []
    return sorted(levels[r] for r in rules)


def _generate_native(args, ctx, prepared, cell, r: Result) -> Result:
    """Collect native/unified physical evidence before preparing professional views."""
    from mg.pipeline import spice_to_gds_with_checks
    from mg.unified_layout import IsolationUnavailable, requested

    text, prof, hints = prepared.text, prepared.prof, prepared.hints
    issue_code = "UNIFIED_LAYOUT" if requested(hints) else "IHP_LAYOUT"
    ctx.stage("Native placement, routing and sign-off")
    mode = args.get("pex_mode", 3)
    try:
        res = spice_to_gds_with_checks(
            text,
            pdk=prof.name,
            outdir=str(ctx.run_dir),
            pex_mode=mode,
            placement_config=hints,
            **pdk_kwargs(args),
        )
    except IsolationUnavailable as exc:
        return r.set("NOT AVAILABLE", str(exc)).issue(
            "ISOLATION_UNAVAILABLE", str(exc), hint="Select a PDK with isolated NMOS wells"
        )
    except ValueError as exc:
        r.issue(
            issue_code,
            str(exc),
            hint="Check device sizes, placement hints and PDK selection",
        )
        return r.set("FAIL", str(exc))
    selected = ctx.run_dir
    packing = res["metrics"].get("packing")
    if (
        packing
        and packing["selected"] != "weighted"
        and not (res["all_pass"] and res["pex_evidence"]["valid"])
    ):
        # A smaller routed outline is only a proposal. Rebuild the reference
        # from the original netlist and preserve both sets of sign-off files.
        ctx.stage("Rechecking the weighted floorplan after compact placement")
        trial = ctx.run_dir / "weighted_retry"
        trial.mkdir(exist_ok=True)
        control = dict(hints, compact_placement=False)
        try:
            baseline = spice_to_gds_with_checks(
                text,
                pdk=prof.name,
                outdir=str(trial),
                pex_mode=mode,
                placement_config=control,
                **pdk_kwargs(args),
            )
        except ValueError as exc:
            r.metrics["packing_retry"] = dict(status="FAIL", reason=str(exc))
        else:
            rejected = selected / "verification.json"
            rejected.write_text(json.dumps(res, default=str, indent=2) + "\n")
            r.artifacts["rejected_packing_report"] = runio.rel(rejected)
            r.metrics["rejected_packing"] = packing
            selected, res, hints = trial, baseline, control
    layers = _antenna_layers(prof.name, hints, res)
    if layers or _retry_mim_vias(prof.name, hints, res):
        if layers:
            ctx.stage("Checking gate antenna jumpers against the PDK deck")
            retry, options = "antenna_retry", dict(antenna_jump_layers=layers)
            trial = ctx.run_dir / "antenna_retry"
        else:
            ctx.stage("Checking a lower Via4 density against GF180 ANT.16_i_ANT.12")
            retry, options = "mim_retry", dict(mim_antenna_relief=True)
            trial = ctx.run_dir / "mim_via_retry"
        trial.mkdir(exist_ok=True)
        try:
            alternate = spice_to_gds_with_checks(
                text,
                pdk=prof.name,
                outdir=str(trial),
                pex_mode=mode,
                placement_config=dict(hints, **options),
                **pdk_kwargs(args),
            )
        except ValueError as exc:
            r.metrics[retry] = dict(status="FAIL", reason=str(exc))
        else:
            accepted = alternate["all_pass"] and alternate["pex_evidence"]["valid"]
            info = dict(layers=layers) if layers else dict(rule="ANT.16_i_ANT.12", pitch_nm=880)
            r.metrics[retry] = dict(status="PASS" if accepted else "FAIL", **info)
            # Retain both independent sign-off records. Publish only the
            # selected candidate's GDS, schematic, views and extraction.
            other = selected if accepted else trial
            rejected = other / "verification.json"
            rejected.write_text(json.dumps(res if accepted else alternate, default=str, indent=2) + "\n")
            r.artifacts["rejected_report"] = runio.rel(rejected)
            if accepted:
                selected, res = trial, alternate
    pex = res["pex"].get("pex_path")
    r.metrics.update(
        res["metrics"],
        pdk=prof.name,
        final_outline=res.get("final_outline"),
        cell=cell,
        all_pass=res["all_pass"],
        drc=res["drc"].get("clean"),
        drc_signoff=res["drc_signoff"].get("verdict"),
        lvs=res["lvs"].get("match"),
        internal=res["verification"]["clean"],
        pex=res["pex_evidence"]["valid"],
        pex_mode=mode,
        pex_evidence=res["pex_evidence"],
    )
    from mg.agent.handlers.verify import add_signoff_evidence

    add_signoff_evidence(
        r, prof, drc_signoff=res["drc_signoff"], drc_magic=res["drc"], lvs=res["lvs"], pex=res["pex"]
    )
    _drc_issues(r, res)
    _lvs_issues(r, res)
    report = selected / "verification.json"
    report.write_text(json.dumps(res, default=str, indent=2) + "\n")
    for key, value in dict(
        res["views"],
        report=report,
        gds=res["gds_path"],
        svg=res["svg_path"],
        spice=selected / f"{cell}.spice",
        pex=pex,
    ).items():
        if value and Path(value).is_file():
            r.artifacts[key] = runio.rel(Path(value))
    design = args.get("design")
    record(design, gds=res["gds_path"])
    for stage, passed, artifact in (
        ("drc", r.metrics["drc"] and r.metrics["drc_signoff"] == "PASS", report),
        ("lvs", r.metrics["lvs"], res["lvs"].get("report_path")),
        ("pex", r.metrics["pex"], pex),
    ):
        record(design, stage=stage, status="PASS" if passed else "FAIL", artifact=artifact)
    ok = res["all_pass"] and r.metrics["pex"]
    if not ok:
        r.issue(
            issue_code,
            "Incomplete or failed physical checks",
            hint="Inspect verification.json",
        )
    if args.get("layout_profile") == "professional":
        snap = json.loads(Path(r.artifacts["layout"]).read_text())
        r.metrics.update(
            layout_profile="professional",
            area_um2=res["metrics"]["width_um"] * res["metrics"]["height_um"],
            matched_arrays={
                str(i): dict(
                    members=g["devices"],
                    units=len(g["pattern"]),
                    grid=g.get("grid", g["pattern"]),
                    centroid_error_um=0.0,
                )
                for i, g in enumerate(snap["matching"])
                if g["common_centroid"]
            },
        )
        ok = _balance_gate(r) and ok
        if (
            r.metrics.get("topology") in ("five_transistor", "telescopic")
            or (r.metrics.get("placement_order") or {}).get("structure") == "differential_bank"
        ):
            pairs = r.metrics.get("extracted_rc", {}).get("pair_balance", [])
            r.metrics["pair_limits"]["max_extracted_fraction"] = 0.02
            if len(pairs) != len(r.metrics["diff_pairs"]) or any(
                max(pair["r_relative"], pair["c_relative"]) > 0.02 for pair in pairs
            ):
                r.issue(
                    "PAIR_RC",
                    "Missing extraction or differential R/C mismatch above 2%",
                    hint="Inspect extracted_rc and adjust the pair routing",
                )
                ok = False
        if ok:
            from mg.native_ip import analog_views
            from mg.agent.handlers.ip import views, physical

            manifest = analog_views(prof, text, r.artifacts)
            physical(*views(manifest))
            # ip.generate reuses this path as input, possibly from another directory.
            r.artifacts.update(manifest=str(manifest), matching=r.artifacts["layout"])
            r.metrics["macro"] = dict(status="PASS")
    summary = f"{prof.name} {cell} layout and PEX mode {mode}"
    replacement = r.metrics.get("resistor_replacement")
    if replacement:
        count = len(replacement["instances"])
        summary += f", {count} resistor(s) mapped to {4 * count} units, LVS reference expanded"
    return r.set("PASS" if ok else "FAIL", summary)


def _generate_context(args, ctx, prepared, cell, r: Result) -> Result:
    """Run DesignContext and keep unchecked layout previews separate from sign-off."""
    from mg.pipeline import spice_to_gds_with_checks, spice_to_gds_ctx, write_gds_foundry

    text, prof, hints = prepared.text, prepared.prof, prepared.hints
    macro_config, fixed_raw = prepared.macro_config, prepared.fixed_raw
    pcfg, rcfg = prepared.pcfg, prepared.rcfg
    professional = args.get("layout_profile") == "professional"
    mode = args.get("pex_mode", 3 if professional or prof.is_ihp else 2)
    if professional:
        if mode != 3 or not args.get("verify", True):
            raise ValueError("professional requires verification and full RC")
        rcfg.auto_mirror = True
        if args.get("macro_config") is None and macro_config is None and not hints and fixed_raw is None:
            from mg.agent.handlers import subckt_ports

            pcfg.local_compensation = prof.name == "gf180mcuD"
            macro_config = differential_pins(subckt_ports(text))
            if macro_config:
                r.metrics["inferred_pin_groups"] = macro_config["groups"]
                if prof.name == "sky130A" or prof.is_ihp:
                    macro_config["guardring"] = "ordinary"
    macro_config = _default_frame(prof, hints, macro_config, professional)
    outdir = ctx.run_dir
    ctx.stage("placement + routing" + (" + sign-off" if args.get("verify", True) else ""))
    if args.get("verify", True):
        res = spice_to_gds_with_checks(
            text,
            gds_path=str(outdir / f"{cell}.gds"),
            pdk=prof.name,
            outdir=str(outdir),
            placement_config=pcfg,
            router_config=rcfg,
            pex_mode=mode,
            verbosity=1,
            macro_config=macro_config,
            isolation=args.get("isolation"),
            fixed_geometry=fixed_raw,
            reject=_pair_objection if professional else None,
            **pdk_kwargs(args),
        )
    else:
        with prof.env(**pdk_kwargs(args)):
            res = spice_to_gds_ctx(
                text,
                pdk=prof.name,
                placement_config=pcfg,
                router_config=rcfg,
                verbosity=1,
                macro_config=macro_config,
                isolation=args.get("isolation"),
                fixed_geometry=fixed_raw,
            )
            gds = outdir / f"{cell}.gds"
            write_gds_foundry(res["component"], str(gds))
            res["gds_path"] = str(gds)
            res.update(cell_name=cell, outdir=str(outdir), pdk=prof.name)
            (outdir / f"{cell}.spice").write_text(res.get("macro_netlist", text))
            if res.get("macro_config", {}).get("enabled"):
                (outdir / f"{cell}.dut.spice").write_text(text)
                from mg.outputs import write_all, validate_macro_bundle

                res["views"] = write_all(res, outdir=str(outdir))
                res["macro"] = validate_macro_bundle(res, res["views"])
    lctx = res["context"]

    snap = _write_context_snapshot(r, res, outdir)
    arts = _context_artifacts(r, res, args, prof, cell, outdir, snap)
    if args.get("verify", True):
        _context_signoff(r, res, args, ctx, prof, mode, snap, arts)
    _connectivity_issues(r, res.get("verification") or {})
    for f in snap["failures"][:8]:
        r.issue(
            "ROUTE_" + f["cause"],
            f"net {f['net']}: {f['detail'] or f['cause']}",
            hint=f["suggested_action"] or "add placement hints to open a channel",
            net=f["net"],
            blocking=f["blocking"] or None,
            ref=f.get("ref") or None,
        )
    _routing_intent_report(r, lctx, res)
    _quality_and_constraints(r, snap, lctx, res, hints, prof, rcfg, outdir, arts)
    if snap.get("hint_overlaps"):
        r.issue(
            "HINT_OVERLAP",
            f"hinted devices overlap: {snap['hint_overlaps']}",
            hint="change fixed x/y, align gap or array gap",
            ref=next((k for k in ("align", "fixed", "array", "row_pattern") if hints.get(k)), None),
        )
    r.artifacts.update({k: runio.rel(v) for k, v in arts.items() if v and Path(v).exists()})
    design = args.get("design")
    record(design, gds=res.get("gds_path"))
    if args.get("verify", True):
        _record_verification(design, res, outdir, r.metrics["pex_evidence"])

    return _context_result(r, res, args, prepared, outdir, mode)


def _write_context_snapshot(r, res, outdir):
    """Tie the route snapshot and optional geometry checks to the exported GDS."""
    lctx = res["context"]
    if res.get("fixed_geometry") and res.get("gds_path") and Path(res["gds_path"]).is_file():
        check = res.get("fixed_geometry_check")
        if check is None:  # sign-off not run: the pipeline did not evaluate
            from mg import fixed_geometry

            check = fixed_geometry.evaluate(
                res["fixed_geometry"],
                res["gds_path"],
                tt=bool(res["fixed_geometry"]["tt_power_pins"] or res.get("router_preset") == "tinytapeout"),
            )
        r.fixed_result = (res["fixed_geometry"], check)
    from mg.layout_view import render_ascii, snapshot

    snap = snapshot(lctx, res)
    if res.get("gds_path") and Path(res["gds_path"]).is_file():
        # ties the router records to this exact GDS (verify drc checks it)
        from mg.drc import _digest

        snap["gds_sha256"] = _digest(str(res["gds_path"]))
    (outdir / "layout.json").write_text(json.dumps(snap, indent=1, default=str))
    (outdir / "layout.txt").write_text(render_ascii(snap))
    return snap


def _context_artifacts(r, res, args, prof, cell, outdir, snap):
    """Collect the layout and macro views available even in preview mode."""
    lctx = res["context"]
    m = res.get("metrics") or {}
    ver = res.get("verification") or {}
    r.metrics = {
        **r.metrics,
        "engine": "DesignContext",
        "pdk": prof.name,
        "cell": cell,
        "size_um": snap["size_um"],
        "final_outline": res.get("final_outline"),
        "boundary_reserve": lctx.metrics.get("boundary_reserve"),
        "area_um2": round(snap["size_um"][0] * snap["size_um"][1], 2),
        "devices": len(snap["devices"]),
        "routed_nets": m.get("routed_nets"),
        "total_nets": m.get("total_nets"),
        "wire_length_um": m.get("wire_length"),
        "vias": m.get("via_count"),
        "internal_clean": bool(ver.get("clean")),
        "isolation": res.get("isolation"),
        "routing_policy": lctx.metrics.get("routing_policy"),
        "routing_directions": lctx.metrics.get("routing_directions"),
    }
    if (lctx.metrics.get("routing_policy") or {}).get("preset") or args.get("forbid_metal5"):
        r.metrics["power_rails"] = [
            {
                "net": x["net"],
                "layer": x["layer"],
                "layer_physical": prof.physical_metal_name(x["layer"]),
                "width_um": x["width"],
            }
            for x in (res.get("power_rails") or {}).get("rails", [])
        ]
    for key in (
        "routing_style",
        "route_choices",
        "fixed_slots_um",
        "access_trials",
        "packing",
        "row_packing",
        "placement_weighted_hpwl",
        "device_generator",
        "local_compensation",
        "finger_bridges",
        "bridge_bends",
        "bridge_phase",
    ):
        if key in lctx.metrics:
            r.metrics[key] = lctx.metrics[key]
    arts = {
        "gds": res.get("gds_path"),
        "layout_txt": outdir / "layout.txt",
        "layout_json": outdir / "layout.json",
        "svg": res.get("svg_path"),
        "rejected_rows": outdir / "rejected_rows",
    }
    views = res.get("views")
    if views:
        arts.update(views.files)
    if res.get("macro_config", {}).get("enabled"):
        macro = res.get("macro") or {"status": "FAIL", "issues": ["macro validation did not run"]}
        r.metrics["macro"] = macro
        for issue in macro.get("issues", []):
            r.issue("MACRO_INTERFACE", str(issue), hint="inspect the macro interface and bundle reports")
    return arts


def _context_signoff(r, res, args, ctx, prof, mode, snap, arts):
    """Validate extraction and collect per-engine reports for a checked layout."""
    cell = r.metrics["cell"]
    outdir = ctx.run_dir
    drc = res.get("drc") or {}
    signoff = res.get("drc_signoff") or {}
    lvs = res.get("lvs") or {}
    pex = res.get("pex") or {}
    from mg.pex_evidence import inspect_pex

    evidence = inspect_pex(pex.get("pex_path"), cell, mode)
    r.metrics["pex_evidence"] = evidence
    r.metrics["layout_profile"] = args.get("layout_profile", "standard")
    from mg.agent.handlers.verify import _bjt_provenance, _bjt_defaults_provenance, add_signoff_evidence

    _bjt_provenance(r, lvs.get("bjt_normalization") or lvs.get("pnp_normalization"))
    _bjt_defaults_provenance(r, lvs.get('bjt_lvs_defaults'))
    r.metrics.update(
        {
            "drc_magic": drc.get("summary"),
            "magic_clean": bool(drc.get("clean")),
            "drc_signoff": signoff.get("verdict"),
            "drc_engines": [e.get("engine") for e in (signoff.get("results") or [])],
            "lvs_match": bool(lvs.get("match")),
            "schematic_dummies": res.get("schematic_dummies", 0),
            "pex": evidence["valid"],
            "all_pass": bool(res.get("all_pass")),
        }
    )
    add_signoff_evidence(r, prof, drc_signoff=signoff, drc_magic=drc, lvs=lvs, pex=pex)
    arts.update(
        {
            "schematic": outdir / f"{cell}.spice",
            "magic_drc": drc.get("report_path"),
            "drc_summary": outdir / "verification" / "drc_summary.json",
            "lvs_report": lvs.get("report_path"),
            "extracted": outdir / f"{cell}_extracted.spice",
            "pex": pex.get("pex_path"),
        }
    )
    from mg.agent.handlers.verify import add_drc_detail

    add_drc_detail(r, ctx, prof, signoff, args, snap)
    _drc_issues(r, res)
    _lvs_issues(r, res)
    if not evidence["valid"]:
        arts.pop("pex", None)
        r.issue("PEX_FAILED", f"Missing or incomplete extraction: {evidence}")


def _record_verification(design, res, outdir, evidence):
    """Persist the three independent checks for the design workspace."""
    record(
        design,
        stage="drc",
        status="PASS"
        if (res.get("drc") or {}).get("clean") and (res.get("drc_signoff") or {}).get("verdict") == "PASS"
        else "FAIL",
        artifact=outdir / "verification" / "drc_summary.json",
    )
    record(
        design,
        stage="lvs",
        status="PASS" if (res.get("lvs") or {}).get("match") else "FAIL",
        artifact=(res.get("lvs") or {}).get("report_path"),
    )
    pexp = (res.get("pex") or {}).get("pex_path")
    record(design, stage="pex", status="PASS" if evidence["valid"] else "FAIL", artifact=pexp)


def _context_result(r, res, args, prepared, outdir, mode) -> Result:
    """Summarize the completed checks and suggest only applicable next steps."""
    prof, text = prepared.prof, prepared.text
    lctx = res["context"]
    cell = r.metrics["cell"]
    width, height = r.metrics["size_um"]
    size = f"{width:.1f} x {height:.1f} um"
    if not args.get("verify", True):
        ok = r.metrics["internal_clean"]
        status = "PARTIAL" if ok and res.get("macro_config", {}).get("enabled") else "PASS" if ok else "FAIL"
        r.set(
            status,
            f"{cell}: {size}, routed {r.metrics['routed_nets']}/{r.metrics['total_nets']} nets, "
            f"internal {'clean' if ok else 'ISSUES'} (sign-off not run)",
        )
        r.next = [f"mg verify drc {r.artifacts.get('gds', '')}", f"mg layout view {runio.rel(outdir)}"]
        return r
    if args.get("layout_profile") == "professional":
        _balance_gate(r)
        r.metrics["matched_arrays"] = lctx.metrics.get("matched_arrays", {})
        if lctx.metrics.get("capacitance_balance"):
            r.metrics["capacitance_balance"] = lctx.metrics["capacitance_balance"]
        matching = outdir / f"{cell}.matching.json"
        if matching.is_file():
            r.artifacts["matching"] = runio.rel(matching)
    # Preserve the SG13 source key consumed by existing simulation scripts.
    if prof.is_ihp and "schematic" in r.artifacts:
        r.artifacts["spice"] = r.artifacts.get("dut_spice", r.artifacts["schematic"])
    r.metrics["pex_mode"] = mode
    if mode == 3 and r.metrics.get("pex") and "pex" in r.artifacts:
        from mg.ihp_rc import extracted_rc

        try:
            r.metrics["extracted_rc"] = extracted_rc(r.artifacts["pex"], r.metrics.get("diff_pairs", []))
        except (ValueError, RuntimeError, ImportError, OSError) as exc:
            r.metrics["extracted_rc"] = {"status": "NOT AVAILABLE", "reason": str(exc)}
        if args.get("layout_profile") == "professional" and r.metrics.get("lvs_match") and r.metrics.get("diff_pairs"):
            from mg.internal_rc import internal_balance

            try:
                checks = internal_balance(r.artifacts["sch_spice"], r.artifacts["pex"], r.metrics["diff_pairs"])
                r.metrics["internal_pair_rc"] = checks
                for check in checks:
                    if check["status"] != "PASS":
                        r.issue(
                            "INTERNAL_PAIR_RC",
                            f"{check['nets']}: internal RC balance {check['status']} (strict target <2%)",
                            severity="warning",
                            hint="Review terminal resistance diameter and discrete branch capacitance",
                        )
            except (KeyError, ValueError, RuntimeError, ImportError, OSError) as exc:
                r.issue("INTERNAL_PAIR_RC", str(exc), severity="warning",
                        hint="Check extracted conductor mapping and resistor values")
    legs = (
        f"DRC magic={r.metrics['drc_magic']}, sign-off={r.metrics['drc_signoff']}, "
        f"LVS={'match' if r.metrics['lvs_match'] else 'MISMATCH'}, "
        f"PEX={'ok' if r.metrics['pex'] else 'none'}, "
        f"internal={'clean' if r.metrics['internal_clean'] else 'ISSUES'}"
    )
    if (
        not r.metrics.get("unbalanced_pairs")
        and r.metrics["pex"]
        and res.get("all_pass")
        and (
            not res.get("macro_config", {}).get("enabled") or (res.get("macro") or {}).get("status") == "PASS"
        )
    ):
        r.set("PASS", f"{cell}: {size}; all four legs pass ({legs})")
        rel_pex = r.artifacts.get("pex", "")
        from mg.agent.handlers import subckt_ports

        is_ref = any(p.upper() == "VREF" for p in subckt_ports(text))
        r.next = [
            f"mg measure vref {rel_pex} --post-layout"
            if is_ref
            else f"mg sim run {rel_pex} --analysis op --post-layout",
            f"mg layout view {runio.rel(outdir)}",
        ]
    else:
        r.set("FAIL", f"{cell}: {size}; {legs}")
        r.next = [
            f"mg layout view {runio.rel(outdir)}",
            "adjust placement with --hints (rows/order/array/fixed) and re-run",
        ]
    return r


def _quality_and_constraints(r: Result, snap, lctx, res, hints, prof, rcfg, outdir, arts) -> None:
    """Layout-quality metrics and the GDS constraint report. Warnings only:
    nothing here changes status, verdict or all_pass, and nothing is drawn."""
    from mg import layout_quality, constraint_report

    q = snap.get("quality")
    if isinstance(q, dict) and "active_density" in q:
        layout_quality.add_to_result(r, q)
    gds = res.get("gds_path")
    if not (gds and Path(gds).is_file()):
        return
    try:
        from mg.router import grid_params

        pitch = float(grid_params(lctx, rcfg)[1])
    except Exception:
        pitch = constraint_report.DEFAULT_GRID_UM
    try:
        rep = constraint_report.build(gds, snap, hints, profile=prof, grid_um=pitch, metrics=lctx.metrics)
    except Exception as e:  # a report must never fail a layout
        r.issue(
            "CONSTRAINT_REPORT_FAILED",
            f"{type(e).__name__}: {e}",
            severity="warning",
            hint="constraint_report.json was not written; the layout itself is unaffected",
        )
        return
    arts["constraint_report"] = constraint_report.write(rep, outdir)
    summ = constraint_report.summarize(rep)
    if summ:
        r.metrics["constraints"] = summ
    for u in constraint_report.unmet(rep):
        r.issue("CONSTRAINT_UNMET", u["message"], severity="warning", hint=u["hint"], ref=u["ref"])


def _routing_intent_report(r: Result, lctx, res) -> None:
    """Metrics and issues for the hints file's ``nets`` and ``power`` sections."""
    m = lctx.metrics
    applied = m.get("net_rules_applied")
    if applied:
        r.metrics["net_rules_applied"] = applied
        for net, rep in applied.items():
            reached = rep.get("waypoints_reached")
            if reached and not all(reached):
                i = reached.index(False)
                r.issue(
                    "ROUTE_WAYPOINT",
                    f"net {net}: waypoint {i} is not on the routed net",
                    hint="move the waypoint, or relax the net's layer/width/spacing rules",
                    ref=f"nets.{net}.waypoints[{i}]",
                    net=net,
                )
        r.metrics["waypoints_ok"] = all(
            all(v.get("waypoints_reached", [])) and all(v.get("locked_legs", []))
            for v in applied.values()
        )
    if m.get("diff_pairs"):
        r.metrics["diff_pairs"] = m["diff_pairs"]
        r.metrics["diff_pair_length_mismatch_um"] = m.get("diff_pair_length_mismatch_um")
    if m.get("shields") is not None:
        r.metrics["shields"] = m["shields"]
    for w in (m.get("diff_pair_warnings") or []) + (m.get("shield_warnings") or []):
        r.issue(w["code"], w["message"], severity="warning", hint=w["hint"], ref=w.get("ref") or None)
    for w in m.get("net_rule_warnings") or []:
        r.issue(
            "NET_RULE_CLAMPED",
            w,
            severity="warning",
            hint="widths below a layer's minimum are raised to it; set a width the PDK allows",
        )
    rails = res.get("power_rails") or {}
    if m.get("power_intent") or rails.get("ring_sides") == 4:
        r.metrics["power"] = {
            "ring_sides": rails.get("ring_sides"),
            "intent": m.get("power_intent"),
            "drops": rails.get("drops"),
        }


def edit(args, ctx) -> Result:
    """Compile a fresh, independently replayable placement revision."""
    from mg.agent.handlers.optimize import check_source

    for key in ("netlist", "hints", "macro_config"):
        check_source(args.get(key))
    return plan(args, ctx, editing=True)


def plan(args, ctx, *, editing=False) -> Result:
    """layout.plan: the compile step. Validates the hints and runs placement
    only (no routing, no sign-off), so an agent learns in seconds whether its
    intent produced a legal floorplan."""
    if any(k in args for k in ("top", "model_map", "spice_units")):
        from mg.agent.handlers.netlist import lower
        from functools import partial

        return lower(args, ctx, "layout.edit" if editing else "layout.plan", partial(plan, editing=editing))
    from mg.placement_engine import HintError

    args = dict(args)
    r = Result(tool="layout.edit" if editing else "layout.plan")
    try:
        s = _prepare(args, r)
    except HintError as e:
        return _hint_failed(r, e)
    if s is None:
        return r
    from mg.pipeline import spice_to_gds_ctx

    cell = subckt_name(s.text)
    outdir = ctx.run_dir or Path(tempfile_dir())
    from mg.ihp_context import explicit_native
    from mg.unified_layout import requested

    if explicit_native(s.prof, s.hints) or requested(s.hints):
        if requested(s.hints):
            from mg.unified_layout import compile_layout
        else:
            from mg.ihp_layout import compile_layout
        from mg.layout_view import render_ascii

        try:
            with s.prof.env(**pdk_kwargs(args)):
                snap = compile_layout(
                    s.text,
                    s.prof,
                    cell,
                    outdir,
                    None,
                    False,
                    hints=s.hints,
                    plan_only=True,
                    edits=args.get("edits", {}) if editing else None,
                )
        except ValueError as exc:
            r.issue(
                "UNIFIED_LAYOUT" if requested(s.hints) else "IHP_LAYOUT",
                str(exc),
                hint="Check device sizes, placement hints and PDK selection",
            )
            return r.set("FAIL", str(exc))
        (outdir / "hints.json").write_text(json.dumps(snap["hints"], indent=2) + "\n")
        (outdir / "layout.txt").write_text(render_ascii(snap))
        r.metrics.update(snap["metrics"], pdk=s.prof.name, cell=cell, verification="NOT RUN")
        r.artifacts.update(
            layout=runio.rel(outdir / "layout.json"),
            hints=runio.rel(outdir / "hints.json"),
            text=runio.rel(outdir / "layout.txt"),
            svg=runio.rel(outdir / "layout.svg"),
            preview=runio.rel(outdir / "layout.svg"),
            placement=runio.rel(outdir / "layout.json"),
        )
        if "rf_plan" in r.metrics:
            r.artifacts["rf_floorplan"] = runio.rel(outdir / "rf_floorplan.gds")
        return r.set("PASS", f"{cell} placement only, routing and verification NOT RUN")
    if editing:
        s.pcfg.interactive_edits = args.get("edits", {})
    ctx.stage("placement (compile only)")
    try:
        with s.prof.env(**pdk_kwargs(args)):
            res = spice_to_gds_ctx(
                s.text,
                pdk=s.prof.name,
                placement_config=s.pcfg,
                router_config=s.rcfg,
                verbosity=1,
                macro_config=_default_frame(s.prof, s.hints, s.macro_config),
                isolation=args.get("isolation"),
                fixed_geometry=s.fixed_raw,
                place_only=True,
            )
    except HintError as e:
        return _hint_failed(r, e)
    lctx = res["context"]
    from mg.layout_view import render_ascii, snapshot

    snap = snapshot(lctx, res)
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "layout.json").write_text(json.dumps(snap, indent=1, default=str))
    (outdir / "layout.txt").write_text(render_ascii(snap))
    m = lctx.metrics
    overlaps = snap.get("hint_overlaps") or []
    r.metrics = {
        "engine": "DesignContext",
        "pdk": s.prof.name,
        "cell": cell,
        "size_um": snap["size_um"],
        "area_um2": round(snap["size_um"][0] * snap["size_um"][1], 2),
        "devices": len(snap["devices"]),
        "hint_keys": sorted(k for k, v in s.hints.items() if v),
        **(
            {"net_rules": sorted(k for k in s.hints["nets"] if k not in ("diff_pairs", "shield"))}
            if s.hints.get("nets")
            else {}
        ),
        **({"power_intent": s.hints["power"]} if s.hints.get("power") else {}),
        "placement_weighted_hpwl": m.get("placement_weighted_hpwl"),
        "floorplan": m.get("floorplan"),
        "hint_overlaps": overlaps,
    }
    for key in (
        "guard_rings",
        "matched_arrays",
        "symmetry_declared",
        "symmetry_declared_ignored",
        "packing",
        "row_packing",
        "device_generator",
    ):
        if m.get(key):
            r.metrics[key] = m[key]
    r.artifacts.update(
        {"layout_json": runio.rel(outdir / "layout.json"), "layout_txt": runio.rel(outdir / "layout.txt")}
    )
    from mg import layout_quality, pin_access

    q = snap.get("quality")
    if isinstance(q, dict) and "active_density" in q:
        layout_quality.add_to_result(r, q)  # placement only: device boxes, no routes
    pa = snap.get("pin_access")
    if isinstance(pa, dict) and "terminals" in pa:
        (outdir / "pin_access.json").write_text(json.dumps(pa, indent=1, default=str))
        r.artifacts["pin_access"] = runio.rel(outdir / "pin_access.json")
        r.metrics["pin_access"] = pa["summary"]
        for t in pa["terminals"]:
            if t["status"] == "blocked":
                r.issue(
                    "PIN_BLOCKED",
                    f"{t['dev']}.{t['term']} (net {t['net']}) has no usable access point"
                    + (f"; covered by {', '.join(t['blockers'])}" if t["blockers"] else ""),
                    severity="warning",
                    hint="move or re-order the covering device/zone so the terminal is reachable",
                    ref=pin_access.hint_ref(s.hints, t["dev"]),
                    net=t["net"],
                )
    size = f"{snap['size_um'][0]:.1f} x {snap['size_um'][1]:.1f} um"
    if overlaps:
        r.issue(
            "HINT_OVERLAP",
            f"hinted devices overlap: {overlaps}",
            hint="change fixed x/y, align gap or array gap",
            ref=next((k for k in ("align", "fixed", "array", "row_pattern") if s.hints.get(k)), None),
        )
        r.set("FAIL", f"{cell}: placed {size}, but hinted devices overlap {overlaps}")
    else:
        r.set(
            "PASS",
            f"{cell}: placed {size}, {len(snap['devices'])} devices, "
            f"hints {r.metrics['hint_keys'] or 'none'} (placement only; "
            f"nothing routed or signed off)",
        )
    r.next = [
        f"mg layout view {runio.rel(outdir)}",
        "mg layout generate --netlist <netlist> --hints <hints.json>",
    ]
    if editing and r.status == "PASS":
        from mg.placement_opt.preview import write_preview

        preview = write_preview(lctx, snap, outdir, s.hints)
        r.artifacts.update(
            {
                k: runio.rel(outdir / name)
                for k, name in (
                    ("hints", "hints.json"),
                    ("preview", "placement.svg"),
                    ("placement", "placement.json"),
                )
            }
        )
        r.metrics["locked"] = preview["locked"]
        r.metrics["slots"] = preview["slots"]
        r.metrics["rigid_groups"] = preview["rigid_groups"]
        r.metrics["fixed_x"] = preview["fixed_x"]
        r.metrics["grid_um"] = preview["grid_um"]
        r.metrics["rc_estimate"] = preview["rc_estimate"]["summary"]
        import shlex

        replay = (
            ["--design", args["design"]]
            if args.get("design") and not args.get("netlist")
            else ["--netlist", runio.rel(s.path)]
        )
        replay.extend(["--hints", r.artifacts["hints"]])
        for key in ("pdk", "pdk_path", "isolation", "placement", "macro_config", "router"):
            value = args.get(key)
            if value is not None:
                replay.extend(
                    [
                        "--" + key.replace("_", "-"),
                        json.dumps(value) if isinstance(value, dict) else str(value),
                    ]
                )
        r.next = [
            shlex.join(["mg", "layout", action, *replay]) for action in ("edit", "generate", "optimize")
        ]
    return r


def tempfile_dir() -> str:
    import tempfile

    return tempfile.mkdtemp(prefix="mg-plan-")


def view(args, ctx) -> Result:
    r = Result(tool="layout.view", status="PASS")
    target = args.get("run")
    if not target and args.get("design"):
        base = runio.results_path(args["design"])
        cands = sorted(base.glob("layout*/layout.json"), key=lambda p: p.stat().st_mtime)
        if not cands:
            raise FileNotFoundError(f"no layout run in workspace {args['design']}")
        target = str(cands[-1].parent)
    if not target:
        from mg.agent.cli import UsageError

        raise UsageError("pass the run directory of a layout.generate call")
    p = Path(target)
    if p.is_dir():
        report = p / "pair_feedback.json"
        if report.is_file():
            from mg.agent.handlers.pair_feedback import MAX_TRIALS

            choice = json.loads(report.read_text())["selected"]
            if choice in {f"pair_grid_{index}" for index in range(1, MAX_TRIALS + 1)}:
                p = p / choice
        if (p / "default_pins.selected").is_file():
            p = p / "default_pins"
        p = p / "layout.json"
    if not p.is_file():
        raise FileNotFoundError(f"{p} not found (is this a layout.generate run directory?)")
    snap = json.loads(p.read_text())
    if args.get("format") == "json":
        r.data = {"layout": snap}
        r.summary = f"{snap['cell']}: {snap['size_um'][0]} x {snap['size_um'][1]} um"
        return r
    from mg.layout_view import render_ascii

    text = render_ascii(snap, width=int(args.get("width") or 72))
    r.data = {"ascii": text}
    r.summary = (
        f"{snap['cell']}: {snap['size_um'][0]:.1f} x {snap['size_um'][1]:.1f} um, "
        f"{len(snap['devices'])} devices, {len(snap['failures'])} routing failure(s)"
    )
    if snap.get("backend") == "ihp":
        return r
    r.next = [
        "edit placement with --hints '{\"order\": {\"0\": [...]}, \"fixed\": {...}}' "
        "and re-run mg layout generate"
    ]
    return r
