"""measure.vref, measure.ota, measure.ldo — standard characterisation recipes."""

from __future__ import annotations

import csv
import json
import math

from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import ensure_pdk, pdk_kwargs, pdk_scope, profile_for, read_netlist, record
from mg.agent.handlers.sim import timeout_arg
from mg.agent.handlers.spec import apply, check_spec_preset, corner_misses


def _record_stage(args):
    return "post_simulation" if args.get("post_layout") else "pre_simulation"


def _stage_name(args):
    return "post_layout" if args.get("post_layout") else "pre_layout"


def corner_gate(r: Result, per_corner, spec, profile, ok: bool) -> bool:
    """Report corners outside the VREF spec; they fail the run where the PDK profile opts in."""
    misses = corner_misses(per_corner, spec)
    if not misses:
        return ok
    strict = bool(profile.data.get("ngspice", {}).get("corner_spec_strict", False))
    listed = ", ".join(f"{c}={v:.4f} V" for c, v in misses.items())
    r.issue(
        "SPEC_CORNER_MISS",
        f"VREF misses the spec at corner(s): {listed}",
        severity="error" if strict else "warning",
        hint="the aggregate vref_v is the nominal corner; check data.per_corner",
    )
    return ok and not strict


def _op_cap(r, m, what: str) -> str:
    """Cap a vref/ota result at PARTIAL when the DC operating point is not confirmed.

    metrics["op_confirmed"] is False when a supply ramp disagreed with (or could not
    confirm) the plain op, and missing/None when the confirmation could not run. Either
    way the DC-derived numbers rest on a possibly false point, so the status cannot be
    PASS (flow.run judges the post-layout result on status == "PASS"). Returns a suffix
    for the summary, or "" when confirmed.
    """
    oc = m.get("op_confirmed")
    if oc is True:
        return ""
    why = (
        "disagrees with a supply ramp or the ramp could not confirm it"
        if oc is False
        else "was not confirmed (the supply-ramp confirmation did not run)"
    )
    r.issue(
        "OP_UNCONFIRMED",
        f"the {what} DC operating point {why}; the DC-derived metrics are not trustworthy "
        f"and the result is capped at PARTIAL",
        severity="warning",
        hint="see the MEASURE_WARNING issues for the differing probes; confirm the point "
        "through `sim run --analysis op` or fix the bias/startup",
    )
    return "; operating point unconfirmed (capped at PARTIAL)"


def vref(args, ctx) -> Result:
    from mg.measure import measure_vref

    r = Result(tool="measure.vref")
    timeout = timeout_arg(args)
    text, path = read_netlist(args)
    prof = profile_for(args, text)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return r
    check_spec_preset(args.get("spec"), prof)  # before any simulation time is spent
    corners = args.get("corners")
    ctx.stage("characterising reference")
    with pdk_scope(prof, args):
        out = measure_vref(
            text,
            pdk=prof.name,
            ports=args.get("ports"),
            vdd=args.get("vdd"),
            vdd_range=args.get("vdd_range"),
            temp_range=args.get("temp_range") or (-40.0, 125.0, 5.0),
            ibias=args.get("ibias", 20e-6),
            ibias_dir=args.get("ibias_dir", "source"),
            ibias_sweep=args.get("ibias_sweep") or (10e-6, 20e-6, 30e-6),
            cl=args.get("cl", "1p"),
            corners=corners,
            quick=args.get("quick", False),
            workdir=str(ctx.path("ngspice")),
            timeout=timeout,
        )
    m = out["metrics"]
    r.metrics = dict(m)
    r.metrics["conditions"] = out["conditions"]
    r.data["per_corner"] = {
        c: {k: v for k, v in d.items() if not isinstance(v, dict)} for c, d in out["per_corner"].items()
    }
    full = ctx.path("vref_metrics.json")
    full.write_text(json.dumps({k: v for k, v in out.items()}, indent=1, default=str))
    r.artifacts["metrics_json"] = runio.rel(full)
    for name, block in out["data"].items():
        if name in ("temp_sweep", "line_sweep"):
            p = ctx.path(f"{name}.csv")
            with open(p, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["corner", "x", "vref"])
                for c, d in block.items():
                    xs = d.get("t") or d.get("vdd")
                    for x, y in zip(xs, d["vref"]):
                        w.writerow([c, x, y])
            r.artifacts[name] = runio.rel(p)
    for wmsg in out["warnings"]:
        r.issue("MEASURE_WARNING", wmsg, severity="warning")
    head = (
        f"VREF={m.get('vref_v', float('nan')):.4f} V, TC={m.get('tc_ppm_c', float('nan')):.1f} ppm/C, "
        f"line={m.get('line_reg_mv_v', float('nan')):.2f} mV/V, "
        f"IVDD={m.get('ivdd_ua', float('nan')):.1f} uA"
        + (f", PSRR={m['psrr_db']:.1f} dB" if m.get("psrr_db") is not None else "")
        + f" over {len(out['corners'])} corner(s)"
    )
    spec = args.get("spec")
    if spec:
        ok = apply(r, m, spec, source=_stage_name(args), profile=prof)
        ok = corner_gate(r, out["per_corner"], spec, prof, ok)
        if args.get("spec") != "bandgap" and isinstance(spec, str) and spec == "vref_md":
            # always show how far the design is from the stretch targets too
            stretch = Result(tool="x")
            apply(stretch, m, "bandgap", source="stretch")
            r.data.setdefault("spec", {}).update(stretch.data.get("spec", {}))
        r.set("PASS" if ok else "FAIL", head + ("; spec met" if ok else "; spec NOT met"))
    else:
        r.set("PASS", head + "; no spec given")
    if r.status == "PASS":
        suffix = _op_cap(r, m, "reference")
        if suffix:
            r.set("PARTIAL", r.summary + suffix)
    r.next = [
        "mg spec check --metrics " + runio.rel(full) + " --spec vref_md",
        f"mg layout generate {runio.rel(path)}",
    ]
    record(args.get("design"), stage=_record_stage(args), status=r.status, artifact=full)
    return r


def ota(args, ctx) -> Result:
    from mg.measure import measure_ota
    from mg.model_fingers import finger_control

    r = Result(tool="measure.ota")
    timeout = timeout_arg(args)
    text, path = read_netlist(args)
    prof = profile_for(args, text)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return r
    check_spec_preset(args.get("spec"), prof)
    control = None
    try:
        with pdk_scope(prof, args):
            options = dict(
                out=args["out"],
                inp=args["inp"],
                inn=args.get("inn"),
                supplies=args.get("supplies"),
                bias=args.get("bias"),
                vcm=args.get("vcm"),
                cl=args.get("cl", "1p"),
                pdk=prof.name,
                corner=args.get("corner"),
                timeout=timeout,
            )
            if args.get("temp") is not None:
                options["temp"] = args["temp"]
            if args.get("finger_control"):
                if args.get("post_layout"):
                    raise ValueError("Finger control accepts only a pre-layout schematic.")
                units, changed = finger_control(text, prof)
            if args.get("target_vout") is not None or args.get("trim_limit_uv") is not None:
                if args.get("finger_control"):
                    raise ValueError("Measure untrimmed finger control separately")
                options.update(target_vout=args.get("target_vout"), trim_limit_uv=args.get("trim_limit_uv"))
            out = measure_ota(text, workdir=str(ctx.path("ngspice")), **options)
            if args.get("finger_control"):
                path_control = ctx.path("finger-control.spice")
                path_control.write_text(units)
                r.artifacts["finger_control"] = runio.rel(path_control)
                control = measure_ota(units, workdir=str(ctx.path("unit_fingers")), **options)
    except ValueError as exc:
        r.set("FAIL", str(exc))
        r.issue(
            "SIM_STIMULUS",
            str(exc),
            hint="pass explicit --bias voltages for the listed input/bias ports; "
            "source keys must name DUT top-level ports",
        )
        record(args.get("design"), stage=_record_stage(args), status=r.status)
        return r
    m = out["metrics"]
    r.metrics = dict(m)
    r.metrics["conditions"] = out["conditions"]
    for wmsg in out.get("warnings", []):
        r.issue("MEASURE_WARNING", wmsg, severity="warning")
    if "gain_db" not in m:
        r.set("FAIL", "AC analysis produced no data")
        r.issue("SIM_NO_DATA", "no AC data", hint="check bias nodes and supplies")
        return r
    head = (
        f"gain={m['gain_db']:.1f} dB, BW={m.get('bw_hz', float('nan')):.3g} Hz, "
        f"UGF={m.get('ugf_hz', float('nan')):.3g} Hz, PM={m.get('phase_margin_deg', float('nan')):.0f} deg"
    )
    if "trim_uv" in m:
        head += f", calibrated differential trim={m['trim_uv']:.6g} uV"
    spec = args.get("spec")
    if spec:
        ok = apply(r, m, spec, source=_stage_name(args), profile=prof)
        r.set("PASS" if ok else "FAIL", head)
    else:
        r.set("PASS", head + "; no spec given")
    if r.status == "PASS":
        suffix = _op_cap(r, m, "amplifier")
        if suffix:
            r.set("PARTIAL", r.summary + suffix)
    if control is not None:
        probe = control["metrics"]
        complete = probe.get("op_confirmed") is True and all(
            math.isfinite(probe.get(key, math.nan)) for key in ("vout_dc_v", "gain_db", "idd_ua")
        )
        comparison = dict(instances=changed, metrics=probe, warnings=control.get("warnings", []),
                          status="PASS" if complete else "PARTIAL", scope="diagnostic only")
        if complete and "vout_dc_v" in m:
            comparison["delta_vout_dc_v"] = probe["vout_dc_v"] - m["vout_dc_v"]
        r.metrics["finger_control"] = comparison
        if not complete and r.status == "PASS":
            r.set("PARTIAL", r.summary + ". Unit-finger control incomplete.")
    r.next = [f"mg layout generate {runio.rel(path)}"]
    record(args.get("design"), stage=_record_stage(args), status=r.status)
    return r


def ldo(args, ctx) -> Result:
    """Regulator screening over corners x supplies x temperatures x loads."""
    from mg.agent.cli import UsageError
    from mg.agent.handlers.spec import resolve_specs
    from mg.measure import LdoUsageError, ldo_spec_worst, measure_ldo, _fmt_cond

    r = Result(tool="measure.ldo")
    timeout = timeout_arg(args)
    text, path = read_netlist(args)
    prof = profile_for(args, text)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return r
    check_spec_preset(args.get("spec"), prof)
    ctx.stage("screening regulator")
    kw = {
        k: args[k]
        for k in (
            "ports",
            "corners",
            "supplies",
            "temps",
            "loads",
            "cl",
            "enable_v",
            "ibias",
            "vbias_drop",
            "dynamic",
            "loop",
            "step",
            "loop_break",
            "step_tr",
            "step_window",
            "settle_tol",
            "workers",
            "ramp_fallback",
        )
        if args.get(k) is not None
    }
    if args.get("vref") is not None:
        kw["vref"] = args["vref"]
    if args.get("confirm_op") is not None:
        kw["confirm_op"] = args["confirm_op"]
    try:
        with pdk_scope(prof, args):
            out = measure_ldo(text, pdk=prof.name, workdir=str(ctx.path("ngspice")), timeout=timeout, **kw)
    except LdoUsageError as exc:
        raise UsageError(str(exc))
    m = out["metrics"]
    r.metrics = dict(m)
    r.metrics["conditions"] = out["conditions"]
    r.metrics["worst"] = out["worst"]
    r.data["per_corner"] = out["per_corner"]
    r.data["unconfirmed"] = out["unconfirmed"]
    r.data["recovered"] = out["recovered"]
    r.data["dynamic"] = out["dynamic"]
    full = ctx.path("ldo_metrics.json")
    full.write_text(json.dumps(out, indent=1, default=str))
    r.artifacts["metrics_json"] = runio.rel(full)
    p = ctx.path("ldo_samples.csv")
    with open(p, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["corner", "vdd", "temp", "load_a", "vout_v", "dropout_v", "iq_ua", "op_confirmed"])
        for s in out["samples"]:
            w.writerow(
                [
                    s["corner"],
                    s["vdd"],
                    s["temp"],
                    s["load_a"],
                    s.get("vout_v"),
                    s.get("dropout_v"),
                    s.get("iq_ua"),
                    s.get("op_confirmed"),
                ]
            )
    r.artifacts["samples_csv"] = runio.rel(p)
    for wmsg in out["warnings"]:
        r.issue("MEASURE_WARNING", wmsg, severity="warning")
    if out["unconfirmed"]:
        hint = (
            "Check startup and bias at each failing condition with sim run --analysis op. "
            "A plain operating point may differ from the power-up state."
        )
        if not out["conditions"].get("cl") and not args.get("cl"):
            hint += (
                " No external output capacitance was specified. If the circuit requires "
                "a load capacitor, provide its design value with --cl and rerun."
            )
        r.issue(
            "OP_UNCONFIRMED",
            f"The supply ramp did not confirm {len(out['unconfirmed'])} DC operating point(s). "
            "These are excluded from the metrics. See data.unconfirmed.",
            severity="warning",
            hint=hint,
        )
    n = out["conditions"]
    n_conf = n["n_confirmed"]
    n_rec = n.get("n_recovered", len(out.get("recovered") or []))
    n_unv = n.get("n_unverified", 0)
    n_cnt = n.get("n_counted", n_conf + n_rec + n_unv)
    skipped = args.get("confirm_op") is False
    basis = "op confirmation skipped" if skipped else f"{n_conf}/{n['n_samples']} plain-op-confirmed samples"
    values = []
    if all(m.get(k) is not None and math.isfinite(m[k]) for k in ("vout_min_v", "vout_max_v")):
        values.append(f"VOUT {m['vout_min_v']:.4f}..{m['vout_max_v']:.4f} V")
    for key, fmt in (
        ("dropout_v", "dropout<={:.3f} V"),
        ("iq_ua", "Iq<={:.1f} uA"),
        ("line_reg_mv_v", "line<={:.2f} mV/V"),
        ("load_reg_mv_ma", "load<={:.2f} mV/mA"),
        ("pm_deg", "PM>={:.0f} deg"),
    ):
        if m.get(key) is not None and math.isfinite(m[key]):
            values.append(fmt.format(m[key]))
    head = (
        (", ".join(values) or "No measured values")
        + f" over {n_cnt} counted samples ({basis}"
        + (f", {n_rec} recovered from the supply ramp" if n_rec else "")
        + (f", {n_unv} not verified" if n_unv and not skipped else "")
        + ")"
    )
    spec = args.get("spec")
    ok = True
    if spec:
        specs = resolve_specs(spec)
        spec_metrics, failing = ldo_spec_worst(out["rows"], specs)
        ok = apply(r, {**m, **spec_metrics}, spec, source=_stage_name(args), profile=prof)
        for fl in failing:
            r.issue(
                "LDO_WORST_SAMPLE",
                f"{fl['metric']} = {fl['value']:.4g}{fl['unit']} misses {fl['op']} "
                f"{fl['target']:g}{fl['unit']} worst at {_fmt_cond(fl['conditions'])} "
                f"({fl['n_failing']} of {fl['n_samples']} conditions fail)",
                metric=fl["metric"],
                value=fl["value"],
                target=fl["target"],
                conditions=fl["conditions"],
            )
        r.data["worst_failing"] = failing
    # Anything that stops the numbers resting on plain-op-confirmed points and
    # complete requested analyses caps the status at PARTIAL; a missed spec is FAIL.
    caps = []
    recovered = out.get("recovered") or []
    if recovered:
        listed = "; ".join(_fmt_cond(c) for c in recovered[:6]) + (
            f"; ... and {len(recovered) - 6} more" if len(recovered) > 6 else ""
        )
        r.issue(
            "OP_RECOVERED",
            f"{len(recovered)} DC point(s) were not confirmed by plain op and use the settled "
            f"supply-ramp value instead ({listed}); the result is capped at PARTIAL",
            severity="warning",
            hint="the ramp value is the power-up state; use ramp_fallback=false to exclude "
            "such points, or confirm them independently",
        )
        caps.append(f"{len(recovered)} point(s) recovered from the supply ramp")
    if skipped or n_unv:
        why = (
            "operating-point confirmation was skipped (confirm_op=false)"
            if skipped
            else f"{n_unv} counted point(s) have no confirmation result (the confirmation could not run)"
        )
        r.issue(
            "OP_NOT_CONFIRMED",
            f"{why}; the DC metrics rest on unconfirmed plain-op points and the result is capped at PARTIAL",
            severity="warning",
            hint="rerun with confirm_op=true, or confirm the points independently",
        )
        caps.append("op confirmation skipped" if skipped else "op confirmation unavailable")
    if n_cnt < n["n_samples"]:
        caps.append("some conditions are unconfirmed or missing and were excluded")
    ds = out.get("dynamic_status") or {}
    if ds.get("incomplete"):
        r.issue(
            "DYNAMIC_INCOMPLETE",
            f"requested loop-gain / load-step measurements are incomplete: loop "
            f"{ds['loop_delivered']}/{ds['loop_expected']}, step "
            f"{ds['step_delivered']}/{ds['step_expected']} (see the LOOP_OP_MISMATCH / "
            f"STEP_OP_MISMATCH / loop-gain warnings for each dropped condition); the result "
            f"is capped at PARTIAL",
            severity="warning",
            hint="pass loop_break, raise step_window, or set loop=false / step=false / "
            "dynamic=none to stop requesting them",
        )
        caps.append(
            f"loop {ds['loop_delivered']}/{ds['loop_expected']}, "
            f"step {ds['step_delivered']}/{ds['step_expected']} delivered"
        )
    if spec and not ok:
        r.set("FAIL", head + "; spec NOT met")
    elif caps:
        r.set("PARTIAL", head + "; " + "; ".join(caps))
    else:
        r.set("PASS", head + ("; spec met" if spec else "; no spec given"))
    r.next = [f"mg layout generate {runio.rel(path)}"]
    record(args.get("design"), stage=_record_stage(args), status=r.status, artifact=full)
    return r
