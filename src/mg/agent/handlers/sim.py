"""sim.run — one ngspice analysis in a generated testbench."""

from __future__ import annotations

import csv
import math
import re

from mg.agent import runio
from mg.agent.envelope import Result
from mg.agent.handlers import (
    ensure_pdk,
    pdk_kwargs,
    pdk_scope,
    profile_for,
    read_netlist,
    subckt_name,
    subckt_ports,
)


def default_supplies(ports, prof):
    conv = prof.conventions
    sup = {n.upper() for n in conv.get("supply_names", ["VDD"])}
    gnd = {n.upper() for n in conv.get("ground_names", ["VSS"])}
    out = {}
    for p in ports:
        if p.upper() in sup:
            out[p] = prof.supply_v
        elif p.upper() in gnd:
            out[p] = 0.0
    return out


def _write_csv(path, x_name, x, signals, probes):
    cols = [p for p in probes if p in signals]
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow([x_name or "x"] + cols)
        for i, xv in enumerate(x):
            w.writerow([xv] + [signals[c][i] if i < len(signals[c]) else "" for c in cols])


def timeout_arg(args):
    """The optional ``timeout_s`` argument: None (use the configured default)
    or a positive number of seconds."""
    t = args.get("timeout_s")
    if t is None:
        return None
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not t > 0:
        from mg.agent.cli import UsageError

        raise UsageError(f"--timeout-s must be a positive number of seconds, got {t!r}")
    return t


def _fmt_pairs(names, op, ramp):
    return "; ".join(f"{n}: op={op[n]:.6g}, ramp={ramp[n]:.6g}" for n in names)


def _confirm(r: Result, tb, raw_op, probe_names, ctx) -> bool:
    """Confirm the operating point against a supply ramp. Returns False when
    the result is final (FAIL / PARTIAL) and the caller should return it."""
    ctx.stage("ngspice supply-ramp confirmation")
    conf = tb.confirm_op(raw_op, workdir=str(ctx.path("ngspice_ramp")))
    name = lambda k: probe_names.get(k, k)  # noqa: E731
    ramp = {name(k): v for k, v in conf["ramp"].items()}
    if conf.get("deck"):
        r.artifacts["ramp_deck"] = runio.rel(conf["deck"])
    if conf.get("incomplete"):
        un = conf.get("unramped") or []
        r.metrics["op_confirmed"] = False
        r.metrics["ramp"] = ramp
        why = (
            f"supply(ies) {', '.join(un)} could not be ramped (not a bare number)"
            if un
            else "no nonzero supply to ramp"
        )
        r.set("PARTIAL", f"op: {why}; the operating point is unconfirmed")
        r.issue(
            "OP_RAMP_INCOMPLETE",
            f"the confirming supply ramp is incomplete: {why}, so the transient starts "
            f"from the operating point and cannot confirm it",
            severity="warning",
            hint="give every nonzero supply as a plain voltage so it can be ramped, or use "
            "confirm_op=false if the plain operating point is independently trusted",
        )
        return False
    if conf.get("error") or conf["missing"]:
        r.metrics["op_confirmed"] = False
        r.metrics["ramp"] = ramp
        r.set(
            "PARTIAL",
            "op: supply-ramp confirmation produced no usable data; the operating point is unconfirmed",
        )
        r.issue(
            "OP_RAMP_UNSETTLED",
            "the confirming supply-ramp transient produced no data"
            + (f" for {', '.join(name(k) for k in conf['missing'])}" if conf["missing"] else ""),
            severity="warning",
            log=conf.get("error"),
            hint="read ramp_deck and its log; rerun with confirm_op=false only if the "
            "plain operating point is independently trusted",
        )
        return False
    if conf["unsettled"]:
        r.metrics["op_confirmed"] = False
        r.metrics["ramp"] = ramp
        names = ", ".join(name(k) for k in conf["unsettled"])
        r.set("PARTIAL", f"op: supply ramp did not settle ({names}); the operating point is unconfirmed")
        r.issue(
            "OP_RAMP_UNSETTLED",
            f"supply ramp did not settle in the last 10% of the window for {names}",
            severity="warning",
            hint="the circuit may oscillate, be bistable or have a slow time constant; "
            "run a longer tran analysis, or use confirm_op=false if the plain "
            "operating point is independently trusted",
        )
        return False
    if conf["differences"]:
        op = {name(d["probe"]): d["op"] for d in conf["differences"]}
        rp = {name(d["probe"]): d["ramp"] for d in conf["differences"]}
        names = list(op)
        r.metrics["op_confirmed"] = False
        r.metrics["ramp"] = ramp
        msg = "operating point not confirmed by a supply ramp; differs at " + _fmt_pairs(names, op, rp)
        r.set("FAIL", "op: " + msg)
        r.issue(
            "OP_UNCONFIRMED",
            msg,
            severity="error",
            hint="ngspice's plain op can return a false DC point; trust metrics.ramp (the "
            "state a physical supply ramp settles to), or add .nodeset / restructure "
            "the bias path, and compare against the source netlist",
        )
        return False
    r.metrics["ramp"] = ramp
    r.metrics["op_confirmed"] = True
    return True


def run(args, ctx) -> Result:
    if any(k in args for k in ("top", "model_map", "spice_units")):
        from mg.agent.handlers.netlist import lower

        return lower(args, ctx, "sim.run", run)
    from mg.analysis import Testbench

    r = Result(tool="sim.run")
    timeout = timeout_arg(args)
    if "components" in args:
        from mg.agent.handlers.components import prepare

        prepared = prepare(args, r, ctx)
        if prepared is None:
            return r
        circuit, prof = prepared
        text = circuit.source
        path = ctx.path("schematic.spice")
        path.write_text(text)
        r.artifacts["schematic"] = runio.rel(path)
    else:
        text, path = read_netlist(args)
        prof = profile_for(args, text)
    if not ensure_pdk(prof, r, **pdk_kwargs(args)):
        return r
    cell = subckt_name(text)
    ports = subckt_ports(text)
    # Flat schematic connectivity errors can converge through ngspice's
    # numerical shunts and produce plausible-looking but meaningless data.
    # Extraction and hierarchical simulation have their own topology; the
    # layout-oriented checker must not reject these as unsupported devices.
    if not args.get("post_layout") and len(re.findall(r"^\s*\.subckt\b", text, re.I | re.M)) == 1:
        from mg.netlist_check import check_netlist

        pre = check_netlist(text, prof)
        # Unknown simulation primitives (including in-DUT V/I sources) mean
        # this layout checker has incomplete connectivity. Testbench's own
        # terminal inference below still checks MOS control/bias paths.
        complete = not any(i["code"] in {"UNKNOWN_MODEL", "UNSUPPORTED_ELEMENT"} for i in pre["issues"])
        blocking = [
            i
            for i in pre["issues"]
            if complete and i["severity"] == "error" and i["code"] in {"FLOATING_NET", "FLOATING_GATE"}
        ]
        if blocking:
            r.issues.extend(blocking)
            r.set("FAIL", "invalid schematic connectivity: " + "; ".join(i["message"] for i in blocking))
            r.next = [f"mg netlist check {runio.rel(path)}"]
            return r
    supplies = args.get("supplies") or default_supplies(ports, prof)
    analysis = args["analysis"]
    wd = str(ctx.path("ngspice"))
    # Internal nets are probed by name: the DUT is instance `xdut`, so an
    # internal node VA is the ngspice vector v(xdut.va). Agents should not
    # have to know that.
    port_set = {p.upper() for p in ports}
    probe_names = {}
    probes = []
    for p in args.get("probes") or []:
        if "(" in p or p.startswith("@") or p.upper() in port_set:
            probes.append(p)
        else:
            expr = f"v(xdut.{p.lower()})"
            probes.append(expr)
            probe_names[expr] = p
    # Testbench resolves its model root when constructed, so the overlay
    # scope covers construction; later runs use that recorded root.
    with pdk_scope(prof, args):
        tb = Testbench(
            text,
            cell,
            pdk=prof.name,
            corner=args.get("corner"),
            supplies=supplies,
            sources=args.get("sources"),
            isources=args.get("isources"),
            loads=args.get("loads"),
            probes=probes or None,
            workdir=wd,
            temp=args.get("temp"),
            timeout=timeout,
        )
    try:
        tb.validate_stimulus()
    except ValueError as exc:
        r.set("FAIL", str(exc))
        r.issue(
            "SIM_STIMULUS",
            str(exc),
            hint="use DUT top-level ports and explicitly drive every input and bias port",
        )
        return r
    if tb.vsubs_dc_return:
        r.metrics["vsubs_dc_return_ohm"] = 1e12
    r.metrics["conditions"] = {
        "pdk": prof.name,
        "corner": tb.corner,
        "temp": args.get("temp", 27),
        "supplies": supplies,
    }
    ctx.stage(f"ngspice {analysis}")
    op_extra = []
    if analysis == "op" and args.get("confirm_op", True):
        # The confirmation compares every supply source current as well as the
        # requested probes: a false DC point can show the right port voltages
        # and the wrong supply current. These are measured in the same op run
        # but reported separately (metrics.supply_currents), not as probes.
        have = {str(p).lower() for p in (tb.probes or tb.ports)}
        op_extra = [
            f"i(Vsupply{i})"
            for i, node in enumerate(supplies)
            if not tb.is_ground(node) and f"i(vsupply{i})" not in have
        ]
        for i, node in enumerate(supplies):
            probe_names[f"i(Vsupply{i})"] = f"i(Vsupply{i}) [{node}]"
        tb.probes = list(tb.probes or tb.ports) + op_extra
    if analysis == "op":
        res = tb.op()
    elif analysis == "dc":
        sw = args.get("sweep") or {}
        if not {"source", "start", "stop", "step"} <= set(sw):
            from mg.agent.cli import UsageError

            raise UsageError(
                "dc needs --sweep '{\"source\": node|\"temp\", \"start\": .., \"stop\": .., \"step\": ..}'"
            )
        res = tb.dc(sw["source"], sw["start"], sw["stop"], sw["step"])
    elif analysis == "ac":
        a = args.get("ac") or {}
        res = tb.ac(
            a.get("fstart", 1), a.get("fstop", 1e9), points=a.get("points", 20), ac_node=a.get("node")
        )
    else:
        t = args.get("tran") or {}
        if not {"step", "stop"} <= set(t):
            from mg.agent.cli import UsageError

            raise UsageError("tran needs --tran '{\"step\": \"1n\", \"stop\": \"1u\"}'")
        res = tb.tran(str(t["step"]), str(t["stop"]))
    r.artifacts["deck"] = runio.rel(ctx.path("ngspice") / "input.spice")
    probes = list(tb.probes or tb.ports)
    if not res.ok:
        tail = "\n".join((res.stdout or "").splitlines()[-8:] + (res.stderr or "").splitlines()[-8:])
        if getattr(res, "returncode", None) == -1 and "[TIMEOUT]" in (res.stderr or ""):
            r.set("FAIL", f"{analysis}: ngspice timed out after {tb.timeout}s")
            r.issue(
                "SIM_TIMEOUT",
                f"ngspice timed out after {tb.timeout}s",
                log=tail,
                hint="raise timeout_s / --timeout-s or set MG_NGSPICE_TIMEOUT",
            )
            return r
        r.set("FAIL", f"{analysis}: ngspice produced no data")
        r.issue(
            "SIM_NO_DATA",
            "ngspice produced no data",
            log=tail,
            hint="read the deck and log; check models, node names and sources",
        )
        return r
    missing = []
    for probe in probes:
        try:
            if analysis == "op":
                res.value(probe)
            elif not res.get(probe):
                missing.append(probe_names.get(probe, probe))
        except KeyError:
            missing.append(probe_names.get(probe, probe))
    if missing:
        r.set("FAIL", "requested probes produced no data: " + ", ".join(missing))
        r.issue(
            "SIM_PROBE_MISSING",
            r.summary,
            hint="check the DUT node/device names; numerical data for other probes is not sufficient",
        )
        return r
    vals = {}
    if analysis == "op":
        for p in probes:
            try:
                vals[p] = res.value(p if "(" in p else p)
            except KeyError:
                pass
        raw_op = dict(vals)
        if op_extra:
            r.metrics["supply_currents"] = {
                node: raw_op[f"i(Vsupply{i})"]
                for i, node in enumerate(supplies)
                if f"i(Vsupply{i})" in raw_op
            }
        vals = {probe_names.get(k, k): v for k, v in vals.items() if k not in op_extra}
        r.metrics["op"] = vals
        r.summary = "op: " + ", ".join(f"{k}={v:.5g}" for k, v in list(vals.items())[:8])
        if args.get("confirm_op", True):
            if not _confirm(r, tb, raw_op, probe_names, ctx):
                return r
        else:
            r.metrics["op_confirmation"] = "skipped"
            r.summary += " (operating point NOT confirmed against a supply ramp: confirm_op=false)"
    else:
        csv_path = ctx.path(f"{analysis}.csv")
        _write_csv(csv_path, res.x_name, res.x, res.signals, probes)
        r.artifacts["csv"] = runio.rel(csv_path)
        summ = {}
        for p in probes:
            try:
                y = res.get(p)
            except KeyError:
                continue
            s = {"min": min(y), "max": max(y), "first": y[0], "last": y[-1]}
            if analysis == "ac":
                db = [20 * math.log10(max(v, 1e-15)) for v in y]
                s = {"gain_db_low_f": db[0], "max_db": max(db)}
                bw = res.bandwidth_3db(p)
                if bw:
                    s["bw_3db_hz"] = bw
                for i in range(1, len(db)):
                    if db[i - 1] >= 0 > db[i]:
                        s["ugf_hz"] = res.x[i]
                        break
            summ[probe_names.get(p, p)] = s
        r.metrics[analysis] = summ
        r.metrics["points"] = len(res.x)
        r.summary = f"{analysis}: {len(res.x)} points; " + "; ".join(
            f"{k}: " + ", ".join(f"{a}={b:.4g}" for a, b in v.items()) for k, v in list(summ.items())[:3]
        )
    r.set("PASS")
    r.next = [
        f"mg measure vref {runio.rel(path)}"
        if any(p.upper() == "VREF" for p in ports)
        else f"mg layout generate {runio.rel(path)}"
    ]
    return r
