"""Bounded, verified routing-grid search for professional differential pairs."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from math import isfinite

from mg.agent import runio


def automatic(args):
    """Leave manual placement, explicit searches and workspace overrides alone."""
    return args.get("layout_profile") == "professional" and not any(
        args.get(k) is not None for k in (
            "router", "placement", "config", "hints", "edits", "design", "fixed_geometry",
            "macro_config", "isolation", "rc_candidates", "pdk_path",
        )
    )


def _pair_values(rc):
    pairs = {}
    for pair in rc["pair_balance"]:
        a, b = sorted(pair["nets"])
        if not a or a == b or (a, b) in pairs:
            raise ValueError("ambiguous differential pair")
        pairs[a, b] = (
            pair["r_relative"], pair["c_relative"],
            max(rc["max_port_to_terminal_ohm"][n] for n in (a, b)),
            max(rc["port_capacitance_ff"][n] for n in (a, b)),
        )
    return pairs


def measure(result, *, reference_only=False):
    """Fail closed on missing, incomplete or non-finite extracted metrics."""
    m = result.metrics
    # Only a complete, physically verified reference can seed a retry.
    # A failed pair may set the baseline cost but can never win a trial.
    pair_only = (reference_only and result.status == "FAIL" and m.get("unbalanced_pairs")
                 and {issue["code"] for issue in result.errors} == {"PAIR_IMBALANCE"})
    if m.get("engine") != "DesignContext" or (not pair_only and (result.status != "PASS" or result.errors)):
        return None
    try:
        rc, evidence = m["extracted_rc"], m["pex_evidence"]
        if not (
            m["layout_profile"] == "professional" and m["pdk"] in ("sky130A", "gf180mcuD", "ihp-sg13g2", "ihp-sg13cmos5l")
            and m["all_pass"] and m["magic_clean"] and m["drc_signoff"] == "PASS"
            and m["lvs_match"] and m["internal_clean"] and (pair_only or not m["unbalanced_pairs"])
            and m["pex"] and m["pex_mode"] == evidence["mode"] == 3
            and evidence["valid"] and evidence["complete"] and not rc["unresolved_ports"]
            and m["diff_pairs"]
        ):
            return None
        pairs = _pair_values(rc)
        costs = dict(area=m["final_outline"]["area_um2"], wire=m["wire_length_um"],
                     vias=m["vias"], total_c=rc["discrete_capacitance_ff"])
        path = Path(result.artifacts["sch_spice"])
        source = path.read_bytes()
        if not source or not pairs or not all(isfinite(x) and x > 0 for x in costs.values()):
            return None
        for r, c, peak_r, peak_c in pairs.values():
            if not (0 <= r <= 1 and 0 <= c <= 1 and 0 < peak_r < float("inf") and 0 < peak_c < float("inf")):
                return None
        worst = max(max(values[:2]) for values in pairs.values())
        return dict(**costs, worst=worst, schematic_sha256=hashlib.sha256(source).hexdigest(),
                    pairs=[dict(nets=k, values=v) for k, v in sorted(pairs.items())])
    except (KeyError, ValueError, TypeError, IndexError, OSError):
        return None


def compare(base, trial, old, new):
    """Constrain each pair independently before minimizing worst mismatch."""
    if not new:
        return "incomplete verification or extraction"
    for field in ("cell", "pdk", "devices", "total_nets", "matched_arrays", "isolation",
                  "inferred_pin_groups", "pair_limits", "schematic_dummies"):
        if base.get(field) != trial.get(field):
            return f"changed {field}"
    if old["schematic_sha256"] != new["schematic_sha256"]:
        return "changed LVS reference"
    before = base.get("finger_bridges") or {}
    after = trial.get("finger_bridges") or {}
    if not set(before.get("bridged", ())) <= set(after.get("bridged", ())):
        return "lost finger access"
    accessible = set(after.get("bridged", ())) | set(after.get("partial", ()))
    if not set(before.get("partial", ())) <= accessible:
        return "lost finger access"

    def routes(m):
        return sorted(tuple(sorted((p["p"], p["n"]))) for p in m["diff_pairs"])

    if routes(base) != routes(trial) or [p["nets"] for p in old["pairs"]] != [p["nets"] for p in new["pairs"]]:
        return "changed pair coverage"
    for original, candidate in zip(old["pairs"], new["pairs"]):
        r, c, pr, pc = original["values"]
        nr, nc, npr, npc = candidate["values"]
        if nr > max(0.02, r) or nc > max(0.02, c):
            return "pair skew"
        if npr > 1.01 * pr or npc > 1.01 * pc:
            return "peak terminal load"
    if new["area"] > old["area"] or new["total_c"] > old["total_c"] * 1.01:
        return "area or total capacitance"
    # Only trade more wire for fewer vias, or more vias for less wire.
    if (new["wire"] > 1.02 * old["wire"] or new["vias"] > 1.05 * old["vias"]
            or new["wire"] / old["wire"] + new["vias"] / old["vias"] > 2):
        return "routing cost"
    if old["worst"] - new["worst"] < 0.005:
        return "insufficient improvement"
    return None


def _better(candidate, best):
    """For equal worst skew, prefer a cheaper route with no worse pair metrics."""
    if candidate["worst"] != best["worst"]:
        return candidate["worst"] < best["worst"]
    return (
        candidate["total_c"] < best["total_c"]
        and all(candidate[k] <= best[k] for k in ("area", "wire", "vias"))
        and all(
            new <= old
            for a, b in zip(candidate["pairs"], best["pairs"])
            for new, old in zip(a["values"], b["values"])
        )
    )


# At most three origin/channel trials, one pin-pitch trial, one strap
# trial and one conductor trial. Manual hints never enter this search.
TARGET = 0.02
MAX_TRIALS = 6


def _reinforcement(result):
    """Select a physical width trial using signed terminal loads and the routed layers.

    Widen only existing tracks. Prefer low sheet resistance upper metal
    on the lighter capacitive load. Compensate the opposite path when
    widening would further unbalance the resistance. PEX decides acceptance.
    """
    rc = result.metrics["extracted_rc"]
    caps = rc["port_capacitance_ff"]
    ohms = rc["max_port_to_terminal_ohm"]
    pair = max(rc["pair_balance"], key=lambda p: p["c_relative"])
    if pair["c_relative"] < TARGET:
        return {}
    light, heavy = sorted(pair["nets"], key=caps.get)
    try:
        snapshot = json.loads(Path(result.artifacts["layout_json"]).read_text())
        layers = {light: set(), heavy: set()}
        for s in snapshot["segments"]:
            if s["net"] not in layers or s["pin_escape"]:
                continue
            length = abs(s["x1"] - s["x2"]) + abs(s["y1"] - s["y2"])
            if length > 2:
                layers[s["net"]].add(s["layer"])
    except (OSError, ValueError, TypeError, KeyError):
        return {}
    if not all(layers.values()):
        return {}
    # Width increments in um, on twice the manufacturing grid. The M2
    # option is for short access leads. Reject it if spacing is inadequate.
    if result.metrics["pdk"] == "gf180mcuD":
        if "met5" in layers[light]:
            return {light: {"met5": 0.20}}
        if "met2" in layers[light] and "met3" in layers[heavy]:
            return {light: {"met2": 1.80}, heavy: {"met3": 0.03}}
    elif result.metrics["pdk"] == "sky130A":
        if ohms[light] > ohms[heavy]:
            return {light: {layer: 0.10 for layer in sorted(layers[light])}}
        if "met4" in layers[light] and "met3" in layers[heavy]:
            return {light: {"met4": 0.12}, heavy: {"met3": 0.10}}
    return {}


def refine(args, ctx, baseline):
    from mg.agent.handlers.flow import _call

    original = measure(baseline, reference_only=True)
    if original is None or (baseline.status == "PASS" and original["worst"] < TARGET) or "pair_feedback" in baseline.metrics:
        return baseline
    selected, best, choice = baseline, original, "baseline"
    rows = [dict(name=choice, status=baseline.status, metrics=original, artifacts=baseline.artifacts.copy())]
    pdk = baseline.metrics["pdk"]
    arrays = baseline.metrics.get("matched_arrays") or {}
    single_row = any(a.get("origin") == "diff_pair" and len(a.get("grid", ())) == 1 for a in arrays.values())

    def evaluate(changes):
        nonlocal selected, best, choice
        if len(rows) > MAX_TRIALS:
            return
        name = f"pair_grid_{len(rows)}"
        trial = _call("layout.generate", {**args, **changes}, ctx, name)
        values = measure(trial)
        reason = compare(baseline.metrics, trial.metrics, original, values)
        if reason is None and not _better(values, best):
            reason = "no improvement over selected grid"
        rows.append(dict(name=name, changes=changes, status=trial.status, metrics=values,
                         rejected=reason, artifacts=trial.artifacts.copy(), errors=[e["code"] for e in trial.errors]))
        if reason is None:
            selected, best, choice = trial, values, name

    # A different channel pitch can remove an extra layer transition at
    # a shared drain. Compare only fully verified reroutes to the reference.
    repair = pdk == "gf180mcuD" and baseline.status == "FAIL" and bool(baseline.metrics.get("inferred_pin_groups"))
    if repair:
        evaluate({
            "router": {"margin": 6.0, "pair_pin_tracks": 2},
            "placement": {"channel_x": 1.8, "channel_y": 5.5, "trim_gate_bus": "west"},
        })

    # The margin controls the grid origin. Channels and margins are in um.
    # Keep the original grid search available when the new geometry is worse.
    if pdk.startswith("ihp-"):
        choices = ((6.0, 4.5 if single_row else 3.5), (6.0, 4.0))
    elif pdk == "gf180mcuD":
        choices = ((6.5, 5.0), (6.0, 4.0), (7.0, None))
    else:
        choices = ((6.25, None), (5.5, None))
    target = 0.05 if pdk == "gf180mcuD" else 0.02
    for margin, channel in choices:
        if repair and selected.status == "PASS":
            break
        changes = {"router": {"margin": margin}}
        if channel is not None:
            changes["placement"] = {"channel_y": channel}
        evaluate(changes)
        if selected.status == "PASS" and best["worst"] < target:
            break

    # Moving inferred pins changes the layer transitions at the macro edge.
    # Try that on the best grid before adding capacitance by widening a track.
    if not repair and pdk == "gf180mcuD" and baseline.metrics.get("inferred_pin_groups") and best["worst"] >= TARGET:
        settings = next(row for row in rows if row["name"] == choice).get("changes", {})
        evaluate({**settings, "router": {**settings.get("router", {}), "pair_pin_tracks": 2}})

    # Re-route a verified grid with a shorter local gate strap.
    if not repair and single_row and best["worst"] >= TARGET and not pdk.startswith("ihp-"):
        pitch_search = pdk == "sky130A" and len(baseline.metrics["diff_pairs"]) > 1
        if pitch_search and baseline.metrics.get("inferred_pin_groups"):
            settings = next(row for row in rows if row["name"] == choice).get("changes", {})
            evaluate({"router": {**settings.get("router", {}), "pair_pin_tracks": 2}})
        if best["worst"] >= TARGET:
            grid = next(row for row in rows if row["name"] == choice)
            if pdk == "sky130A" and not pitch_search:
                # Try shortening the strap on the lowest-load eligible grid.
                eligible = (row for row in rows if not row.get("rejected"))
                grid = min(eligible, key=lambda row: row["metrics"]["total_c"])
            settings = grid.get("changes", {})
            placement = {**settings.get("placement", {}), "trim_gate_bus": "west"}
            evaluate({**settings, "placement": placement})

    if best["worst"] >= TARGET:
        settings = next(row for row in rows if row["name"] == choice).get("changes", {})
        router = settings.get("router", {})
        if pdk.startswith("ihp-") and baseline.metrics.get("inferred_pin_groups"):
            evaluate({**settings, "router": {**router, "pair_pin_tracks": 2}})
        elif widths := _reinforcement(selected):
            prior = selected
            evaluate({**settings, "router": {**router, "pair_reinforce": widths}})
            # Extend a successful M2 correction by one more width step only
            # while the same terminal remains the lighter capacitive load.
            if repair and selected is not prior and best["worst"] >= TARGET:
                rc = selected.metrics["extracted_rc"]
                pair = max(rc["pair_balance"], key=lambda p: p["c_relative"])
                light = min(pair["nets"], key=rc["port_capacitance_ff"].get)
                if pair["c_relative"] >= TARGET and widths.get(light, {}).get("met2") == 1.80:
                    wider = {**widths, light: {"met2": 2.50}}
                    evaluate({**settings, "router": {**router, "pair_reinforce": wider}})

    path = ctx.run_dir / "pair_feedback.json"
    report = dict(selected=choice, initial_worst=original["worst"], final_worst=best["worst"],
                  target_exclusive=TARGET, target_met=selected.status == "PASS" and best["worst"] < TARGET)
    fields = ["r_relative", "c_relative", "max_terminal_ohm", "max_port_ff"]
    path.write_text(json.dumps(dict(**report, pair_fields=fields, trials=rows), indent=2) + "\n")
    selected.metrics["pair_feedback"] = report
    selected.artifacts["pair_feedback"] = runio.rel(path)
    selected.run_dir = runio.rel(ctx.run_dir)
    return selected
