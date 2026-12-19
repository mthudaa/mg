"""Bounded multi-PDK macro floorplan search using checked full-RC extractions."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import shutil

from mg.agent import runio
from mg.agent.handlers import read_netlist, record, subckt_ports
from mg.placement_opt.parasitics import ParasiticError, logical_lines, summarize_pex


def measure(result, source, supplies):
    """Keep the substrate mesh out of the signal objective, but report it."""
    m = result.metrics
    ev = m.get("pex_evidence", {})
    if not (
        m.get("all_pass")
        and ev.get("mode") == 3
        and ev.get("valid")
        and ev.get("complete")
        and m.get("macro", {}).get("status") == "PASS"
    ):
        raise ParasiticError("requires physical verification, macro and complete full RC")
    quiet = {"0", "vsubs", *(s.lower() for s in supplies)}
    headers = [line for line in logical_lines(source) if line.lower().startswith(".subckt ")]
    if len(headers) != 1:
        raise ParasiticError("RC optimization requires a single flattened source")
    ports = {p.lower() for p in subckt_ports(headers[0])} - quiet
    x = summarize_pex(Path(result.artifacts["pex"]).read_text(), source, supplies=quiet, moment_ports=ports)
    loads = x["per_net_capacitance_f"]
    rs = x["per_net_resistance_ohm"]
    if not ports or not ports <= loads.keys() or not ports <= rs.keys():
        raise ParasiticError("incomplete signal port RC coverage")
    port_r = sum(rs[p] for p in sorted(ports))
    port_c = sum(loads[p] for p in sorted(ports))
    if min(port_r, port_c) <= 0:
        raise ParasiticError("zero signal port RC")
    return {
        "port_r_ohm": port_r,
        "port_c_f": port_c,
        "unmapped_r_ohm": x["unmapped_resistance_ohm"],
        "total_r_ohm": x["resistance_ohm"],
        "total_c_f": x["capacitance_f"],
        "coupling_f": x["coupling_f"],
        "unclassified_c_f": x["unclassified_capacitance_f"],
        "worst_port_moment_s": max(x["port_moments_s"].values()),
        "ports": {
            p: {"r_ohm": rs[p], "c_f": loads[p], "moment_s": x["port_moments_s"][p]} for p in sorted(ports)
        },
    }


def compare(base, trial):
    """Return rejection reasons and a dimensionless score (baseline = 1)."""
    a, b = base.metrics, trial.metrics
    if b.get("unbalanced_pairs"):
        return ["pair length or via count"], None
    if trial.status != "PASS" or "rc" not in b:
        return ["verification or RC evidence"], None
    reasons = []
    for key in ("cell", "pdk"):
        if a[key] != b[key]:
            reasons.append(key)
    for key in ("requested", "effective", "contains_dnwell"):
        if a.get("isolation", {}).get(key) != b.get("isolation", {}).get(key):
            reasons.append(key)
    if b["pdk"].startswith("ihp-"):
        width, height = b.get("size_um") or (b.get("width_um"), b.get("height_um"))
        if not width or not height or not 0.5 <= width / height <= 2.0:
            reasons.append("aspect ratio")
    if b["area_um2"] > a["area_um2"]:
        reasons.append("area")

    def pairs(m):
        return {tuple(sorted((p["p"], p["n"]))) for p in m.get("diff_pairs", [])}

    if not pairs(a) <= pairs(b):
        reasons.append("missing pair")

    def balance(m):
        return {
            tuple(sorted(p["nets"])): abs(p["relative"])
            for p in m.get("capacitance_balance", {}).get("pairs", [])
        }

    other = balance(b)
    if any(other.get(k, float("inf")) > v for k, v in balance(a).items()):
        reasons.append("pair capacitance mismatch")
    if a.get("extracted_rc", {}).get("pair_balance") or a.get("topology") in (
        "five_transistor",
        "telescopic",
    ):

        def mismatch(m):
            return {
                tuple(sorted(v["nets"])): (v["r_relative"], v["c_relative"])
                for v in m.get("extracted_rc", {}).get("pair_balance", [])
            }

        trial_pairs = mismatch(b)
        for nets, limits in mismatch(a).items():
            if nets not in trial_pairs or any(x > y for x, y in zip(trial_pairs[nets], limits)):
                reasons.append("extracted pair R/C mismatch")
    for key, array in a["matched_arrays"].items():
        new = b["matched_arrays"].get(key, {})
        if (
            any(array.get(f) != new.get(f) for f in ("members", "units", "grid", "dummy_gates"))
            or new.get("centroid_error_um", float("inf")) > array["centroid_error_um"]
        ):
            reasons.append("matched array " + key)
    x, y = a["rc"], b["rc"]
    if x["ports"].keys() != y["ports"].keys():
        reasons.append("port coverage")
    for key in ("port_r_ohm", "port_c_f", "total_c_f", "worst_port_moment_s"):
        if y[key] > x[key]:
            reasons.append(key)
    if y["port_r_ohm"] + y["unmapped_r_ohm"] > x["port_r_ohm"] + x["unmapped_r_ohm"]:
        reasons.append("non-supply R")
    score = (
        y["port_r_ohm"] / x["port_r_ohm"] + y["port_c_f"] / x["port_c_f"] + y["total_c_f"] / x["total_c_f"]
    ) / 3
    if score >= 1 and base.status == "PASS":
        reasons.append("no RC gain")
    return reasons, score


def variants(args, macro, inferred, *, compact_rings=True):
    """Vary only unspecified settings. Preserve pin groups and user constraints."""
    framing = deepcopy(macro if macro is not None else inferred or {})
    compact = dict(framing)
    if compact_rings:
        compact.setdefault("compact_rings", True)
    # A verified baseline already exists. Bound speculative rip-up and
    # placement retries so a blocked variant cannot dominate the search.
    placement = {"max_placement_attempts": 1, **(args.get("placement") or {})}
    tight = {"channel_x": 2.0, "channel_y": 3.0, **placement}
    router = {"ripup_iterations": 4, **(args.get("router") or {})}
    low_via = {"via_cost": 8.0, **router}
    if compact != framing:
        yield "compact", dict(macro_config=compact, placement=placement, router=router)
    if tight != placement or low_via != router:
        yield "compact_channels", dict(macro_config=compact, placement=tight, router=low_via)
    if inferred and inferred.get("groups"):
        flipped = deepcopy(compact)
        for group in flipped["groups"]:
            group["edge"] = {"N": "S", "S": "N"}[group["edge"]]
        yield "opposite_edge", dict(macro_config=flipped, placement=placement, router=router)
    elif low_via != router:
        yield "via_cost", dict(placement=placement, router=low_via)


def validate(args):
    from mg.agent.handlers.layout import load_macro_config, raw_fixed_geometry
    from mg.agent.handlers.optimize import check_source
    from mg.agent.cli import UsageError

    budget = args["rc_candidates"]
    if (
        type(budget) is not int
        or not 2 <= budget <= 4
        or args.get("layout_profile") != "professional"
        or args.get("pex_mode", 3) != 3
        or not args.get("verify", True)
    ):
        raise UsageError("rc_candidates requires 2..4, professional and verified full RC")
    check_source(args.get("netlist"))
    macro = load_macro_config(args.get("macro_config"))
    if (macro or {}).get("enabled", True) is False or raw_fixed_geometry(args) is not None:
        raise UsageError("RC search needs an enabled macro without fixed geometry")
    return macro


def run(args, ctx):
    from mg.agent.handlers import resolve_router_config
    from mg.agent.handlers.flow import _call
    from mg.agent.handlers.layout import differential_pins

    macro = validate(args)
    args = {**args, "router": resolve_router_config(args)}
    budget = args.pop("rc_candidates")
    source, path = read_netlist(args)
    design = args.pop("design", None)
    args.update(netlist=str(path), config={})  # router and workspace source already resolved
    inferred = differential_pins(subckt_ports(source)) if macro is None and not args.get("hints") else None
    supplies = (macro or {}).get("supplies", {"power": "vdd", "ground": "vss"})
    from mg.agent.handlers import profile_for, load_obj

    profile = profile_for(args, source)
    from mg.agent.handlers.optimize import check_source
    from mg.unified_layout import requested

    check_source(args.get("hints"))
    hints = load_obj(args.get("hints"), "hints") or {}
    from mg.ihp_context import explicit_native

    if requested(hints):
        if "pitch_delta_nm" in hints:
            raise ValueError("Omit pitch_delta_nm to search unified pitches")
        options = [("baseline", {})] + [
            (f"pitch_{delta}", dict(hints=dict(hints, pitch_delta_nm=delta))) for delta in (100, 200, 300)
        ]
        if (
            hints.get("routing_style") == "hybrid" or hints.get("placement_style") == "hybrid"
        ) and "target_aspect_ratio" not in hints:
            # Try alternate row folding and passive placement before widening pitch.
            options[1:3] = [
                (f"aspect_{ratio}", dict(hints=dict(hints, target_aspect_ratio=ratio)))
                for ratio in (1.6, 0.7)
            ]
    elif explicit_native(profile, hints):
        from mg.ihp_analog import STYLES, analog_style
        from mg.netlist_check import validate_layout_netlist

        options = [("baseline", {})]
        if analog_style(validate_layout_netlist(source, profile), hints):
            if hints != {"routing_style": "analog"}:
                raise ValueError("Use routing_style=analog to compare SG13 OTA pitches")
            options.extend((s, dict(hints=dict(routing_style=s))) for s in STYLES if s != "analog")
        else:
            if "routing_style" not in hints:
                options.append(("reference", dict(hints=dict(hints, routing_style="reference"))))
            if "shared_diffusion" not in hints:
                separate = dict(hints, shared_diffusion=False)
                options.append(("separate", dict(hints=separate)))
                if "routing_style" not in hints:
                    options.append(
                        ("separate_reference", dict(hints=dict(separate, routing_style="reference")))
                    )
        if len(options) == 1:
            raise ValueError("routing style and diffusion sharing are both fixed")
    else:
        if (profile.name == "sky130A" or profile.is_ihp) and macro is None:
            inferred = inferred or {}
            inferred["guardring"] = "ordinary"
            args["macro_config"] = inferred
        options = [
            ("baseline", {}),
            *variants(args, macro, inferred, compact_rings=profile.name == "gf180mcuD"),
        ]
    rows = []
    selected = 0
    best = float("inf")
    for i, (name, changes) in enumerate(options[:budget]):
        result = _call("layout.generate", {**args, **changes}, ctx, f"rc_{i}")
        row = dict(
            name=name,
            status=result.status,
            changes=changes,
            summary=result.summary,
            errors=[e["code"] for e in result.errors],
            artifacts=result.artifacts.copy(),
        )
        rows.append(row)
        for key in ("area_um2", "vias", "wire_length_um", "unbalanced_pairs"):
            row[key] = result.metrics.get(key)
        if "extracted_rc" in result.metrics:
            row["extracted_rc"] = result.metrics["extracted_rc"]
        if i == 0:
            base = winner = result
        try:
            result.metrics["rc"] = row["rc"] = measure(result, source, supplies.values())
        except (KeyError, ValueError, OSError) as exc:
            row["rejected"] = [str(exc)]
            if i:
                continue
            result.issue(
                "RC_BASELINE_UNAVAILABLE", str(exc), hint="Inspect baseline extraction and port names"
            )
            if result.status == "PASS":
                result.set("PARTIAL", "Verified baseline, RC comparison unavailable")
            break
        if i == 0:
            row.update(score=1.0, rejected=[])
            continue
        reasons, score = compare(base, result)
        row.update(score=score, rejected=reasons)
        if not reasons and score < best:
            selected, best, winner = i, score, result
    report = dict(
        schema="mg.rc_search/1",
        selected=rows[selected]["name"],
        candidates=rows,
        objective="mean baseline ratio of port_r_ohm, port_c_f, total_c_f",
        resistance="sums of extracted segments, including the supply mesh only in total_r_ohm",
        moment="worst first moment of the port RC mesh, ideal drive and other nets quiet",
    )
    dest = ctx.run_dir / "rc_search.json"
    dest.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    winner.run_dir = runio.rel(ctx.run_dir)
    winner.metrics["rc_search"] = dict(
        selected=report["selected"], evaluated=len(rows), score=rows[selected].get("score")
    )
    winner.artifacts["rc_search"] = runio.rel(dest)
    # Keep the selected snapshot discoverable by layout.view --design.
    for key in ("layout_json", "layout_txt", "layout"):
        if winner.artifacts.get(key):
            src = Path(winner.artifacts[key])
            shutil.copyfile(src, ctx.run_dir / src.name)
    record(design, gds=winner.artifacts.get("gds"))
    for stage, key, passed in (
        (
            "drc",
            "drc_summary",
            winner.metrics.get("drc_signoff") == "PASS" and winner.metrics.get("magic_clean"),
        ),
        ("lvs", "lvs_report", winner.metrics.get("lvs_match")),
        ("pex", "pex", winner.metrics.get("pex")),
    ):
        if winner.artifacts.get(key):
            record(design, stage=stage, status="PASS" if passed else "FAIL", artifact=winner.artifacts[key])
    return winner
