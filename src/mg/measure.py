"""Measurement recipes: the standard characterisation of a block type.

An agent designing a voltage reference should not have to rediscover how to
measure one — which sweep gives the temperature coefficient, how line
regulation is defined, where the bias current goes. These recipes encode
that once, on top of :class:`mg.analysis.Testbench`, and return plain
dictionaries of metrics whose names match the spec presets below.

    from mg.measure import measure_vref, SPEC_PRESETS
    m = measure_vref(netlist, corners="all")
    m["metrics"]["tc_ppm_c"], m["per_corner"]["ss"]["vref_v"]

The recipes work unchanged on extracted (PEX) netlists: they only need the
subcircuit's port names.

Metric names (voltage reference):
    vref_v            VREF at 27 C, nominal VDD, nominal corner
    tc_ppm_c          box-method TC over the temperature sweep, worst corner
    vref_t_min_v / vref_t_max_v   extremes of that sweep (nominal corner)
    line_reg_mv_v     max-min of VREF over the VDD window / window span
    dvref_line_mv     max-min of VREF over the VDD window
    ivdd_ua           supply current excluding the bias current
    ibias_sens_mv     largest VREF shift over the IBIAS sweep (info)
    psrr_db           VREF/VDD small-signal gain at 10 Hz (negative = good)
    startup_us        time for VREF to settle within 1 % after a VDD ramp
    vref_pvt_min_v / vref_pvt_max_v   over VDD x T x corners
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, List, Optional, Sequence

from mg.analysis import SimResult as SimResultT, Testbench, _parse_wrdata
from mg.specs import Spec

# ── spec presets and parsing ──────────────────────────────────────────

#: experiments/prompts/VREF.md, the gate the 13 earlier reference experiments used.
VREF_MD = [
    Spec("vref_v", "==", 1.20, " V", tol=0.05),
    Spec("tc_ppm_c", "<=", 300.0, " ppm/C"),
    Spec("line_reg_mv_v", "<=", 100.0, " mV/V"),
    Spec("dvref_line_mv", "<=", 60.0, " mV"),
    Spec("ivdd_ua", "<=", 300.0, " uA"),
]

#: Bandgap-grade stretch targets — reported, not used as the gate by default.
BANDGAP = [
    Spec("vref_v", "==", 1.20, " V", tol=0.024),
    Spec("tc_ppm_c", "<=", 50.0, " ppm/C"),
    Spec("line_reg_mv_v", "<=", 5.0, " mV/V"),
    Spec("psrr_db", "<=", -40.0, " dB"),
    Spec("startup_us", "<=", 100.0, " us"),
    Spec("ivdd_ua", "<=", 300.0, " uA"),
]

SPEC_PRESETS = {"vref_md": VREF_MD, "bandgap": BANDGAP}

#: The PDK family each preset was written for: both assume a 1.2 V reference on
#: GF180's 3.3 V supply. They are never applied to another PDK silently.
SPEC_PRESET_FAMILY = {"vref_md": "gf180", "bandgap": "gf180"}


def check_preset_pdk(spec: Any, family: Optional[str], pdk_name: str = "") -> None:
    """Refuse a GF180-calibrated preset on another PDK; an explicit spec is fine."""
    want = SPEC_PRESET_FAMILY.get(spec) if isinstance(spec, str) else None
    if want and family and family != want:
        raise ValueError(
            f"spec preset {spec!r} is a {want} target (1.2 V reference on a 3.3 V "
            f"supply) and is not applied to {pdk_name or family}; pass an explicit "
            f"spec for this PDK, e.g. --spec '{{\"vref_v\": \"== 1.2 +- 0.05\"}}'"
        )


_SHORT = re.compile(r"^\s*(>=|<=|==|~=|>|<)\s*([-+0-9.eE]+)\s*(?:(?:\+-|±)\s*([-+0-9.eE]+))?\s*(.*)$")


def parse_spec(spec: Any) -> List[Spec]:
    """A preset name, ``{name: {op, target, ...}}``, ``{name: "<= 300"}`` or a list.

    The string shorthand is what an agent writes most naturally:
    ``{"tc_ppm_c": "<= 300", "vref_v": "== 1.2 +- 0.05"}``.
    """
    if isinstance(spec, str):
        if spec in SPEC_PRESETS:
            return list(SPEC_PRESETS[spec])
        raise ValueError(f"unknown spec preset {spec!r}; presets: {sorted(SPEC_PRESETS)}")
    out: List[Spec] = []
    items = spec.items() if isinstance(spec, dict) else ((d["name"], d) for d in spec)
    for name, d in items:
        if isinstance(d, str):
            m = _SHORT.match(d)
            if not m:
                raise ValueError(f"spec {name}: cannot parse {d!r}; write e.g. '<= 300'")
            op, tgt, tol, unit = m.groups()
            out.append(
                Spec(
                    name,
                    op,
                    float(tgt),
                    (" " + unit.strip()) if unit.strip() else "",
                    tol=float(tol) if tol else None,
                )
            )
        elif isinstance(d, (int, float)):
            out.append(Spec(name, "==", float(d), tol=0.0))
        else:
            out.append(
                Spec(
                    name,
                    d.get("op", "<="),
                    float(d["target"]),
                    d.get("unit", ""),
                    tol=d.get("tol"),
                    weight=d.get("weight", 1.0),
                    required=d.get("required", True),
                )
            )
    return out


# ── helpers ───────────────────────────────────────────────────────────

#: ngspice's default RELTOL (1e-3) is +-1.2 mV on a 1.2 V reference — the
#: same size as the temperature drift being measured, and visible as steps
#: in a PEX temperature sweep. A reference is characterised at 1e-6.
PRECISION = (".options reltol=1e-6 vntol=1e-9 abstol=1e-15",)


_ECHO = re.compile(r"^mg_(\w+)\s*=\s*(.+)$", re.MULTILINE)


def _echoed(stdout: str) -> Dict[str, List[float]]:
    out: Dict[str, List[float]] = {}
    for m in _ECHO.finditer(stdout or ""):
        vals = []
        for tok in m.group(2).split():
            try:
                vals.append(float(tok))
            except ValueError:
                pass
        out[m.group(1)] = vals
    return out


def _role_ports(ports: Sequence[str], given: Optional[Dict[str, str]]) -> Dict[str, Optional[str]]:
    roles = {
        "vdd": ("VDD", "AVDD", "VCC", "VPWR"),
        "vss": ("VSS", "GND", "AVSS", "VGND"),
        "vref": ("VREF", "VOUT", "OUT", "REF"),
        "ibias": ("IBIAS", "IB", "IREF"),
    }
    out: Dict[str, Optional[str]] = {}
    upper = {p.upper(): p for p in ports}
    for role, names in roles.items():
        if given and given.get(role):
            out[role] = given[role]
            continue
        out[role] = next((upper[n] for n in names if n in upper), None)
    return out


def rail_bounded(v: float, vdd: float, margin: float = 0.3) -> bool:
    """False for a node voltage no passive circuit between 0 and VDD can have."""
    return -margin <= v <= vdd + margin


def _confirm_op(
    t: Testbench,
    op: Dict[str, float],
    wd: str,
    label: str,
    warnings: List[str],
    enabled: bool = True,
    *,
    stop_s=None,
) -> Dict[str, Any]:
    """Confirm a DC operating point against a supply ramp (Testbench.confirm_op).

    Returns {"op_confirmed": True|False|None, "op_ramp": {...}}; None means the
    confirmation was skipped or could not run. Never changes a measurement.
    """
    if not enabled:
        return {"op_confirmed": None}
    try:
        conf = t.confirm_op(
            op, workdir=os.path.join(wd, "ramp"), **({"stop_s": stop_s} if stop_s is not None else {})
        )
    except Exception as e:  # noqa: BLE001
        warnings.append(f"{label}operating-point confirmation could not run: {e}")
        return {"op_confirmed": None}
    if conf["confirmed"]:
        return {"op_confirmed": True}
    if conf.get("incomplete"):
        warnings.append(
            f"{label}OP_RAMP_INCOMPLETE: the supply ramp could not ramp every "
            f"supply ({', '.join(conf.get('unramped') or []) or 'none ramped'}); "
            f"the DC operating point is unconfirmed"
        )
        return {"op_confirmed": False, "op_ramp": conf["ramp"], "ramp_settled": False}
    if conf["differences"]:
        diff = "; ".join(f"{d['probe']}: op={d['op']:.6g}, ramp={d['ramp']:.6g}" for d in conf["differences"])
        warnings.append(
            f"{label}OP_UNCONFIRMED: the DC operating point disagrees with a "
            f"supply ramp ({diff}); ngspice's plain op may have returned a false "
            f"point, so the DC-derived metrics are not trustworthy"
        )
    else:
        warnings.append(
            f"{label}OP_RAMP_UNSETTLED: the supply ramp used to confirm the DC "
            f"operating point did not settle or produced no data"
        )
    return {
        "op_confirmed": False,
        "op_ramp": conf["ramp"],
        "ramp_settled": bool(conf.get("settled")) and bool(conf["differences"]),
    }


def _settle_time(t: Sequence[float], y: Sequence[float], tol: float = 0.01) -> Optional[float]:
    if not t:
        return None
    final = y[-1]
    band = abs(final) * tol
    last_out = None
    for ti, yi in zip(t, y):
        if abs(yi - final) > band:
            last_out = ti
    return 0.0 if last_out is None else last_out


# ── voltage reference ─────────────────────────────────────────────────


def measure_vref(
    netlist: str,
    *,
    pdk: Optional[str] = None,
    ports: Optional[Dict[str, str]] = None,
    vdd: Optional[float] = None,
    vdd_range: Optional[Sequence[float]] = None,
    temp_range: Sequence[float] = (-40.0, 125.0, 5.0),
    ibias: float = 20e-6,
    ibias_dir: str = "source",
    ibias_sweep: Sequence[float] = (10e-6, 20e-6, 30e-6),
    cl: str = "1p",
    corners: Any = None,
    quick: bool = False,
    workdir: Optional[str] = None,
    timeout: Optional[float] = None,
    confirm_op: bool = True,
) -> Dict[str, Any]:
    """Characterise a voltage reference. See the module docstring for metrics."""
    if timeout is None:
        from mg.config import tool_timeout

        timeout = tool_timeout("ngspice")
    if workdir is None:
        from mg.output_paths import new_run_directory

        workdir = str(new_run_directory("measurements", "vref"))
    from mg import pdk_profile

    cell = re.search(r"^\s*\.subckt\s+(\S+)", netlist, re.I | re.M).group(1)
    sub_ports = Testbench._ports_from_netlist(netlist, cell)
    roles = _role_ports(sub_ports, ports)
    for need in ("vdd", "vss", "vref"):
        if not roles[need]:
            raise ValueError(
                f"cannot find the {need.upper()} port among {sub_ports}; pass ports={{'{need}': '<name>'}}"
            )
    prof = pdk_profile.resolve(pdk) if pdk else Testbench._profile_for(None, netlist)
    vdd = float(vdd if vdd is not None else prof.supply_v)
    lo_v, hi_v = vdd_range or prof.supply_range
    t_lo, t_hi, t_step = (list(temp_range) + [5.0])[:3]
    if corners in (None, [], ()):
        corner_list = [prof.default_corner]
    elif corners == "all" or corners == ["all"]:
        corner_list = prof.corners
    else:
        corner_list = [prof.canonical_corner(c) for c in corners]
    use_ib = bool(roles["ibias"]) and ibias > 0
    sign = 1.0 if ibias_dir == "source" else -1.0

    def tb(corner: str, wd: str, supplies=None, isrc=None) -> Testbench:
        isources = {}
        if use_ib:
            isources[roles["ibias"]] = isrc if isrc is not None else sign * ibias
        return Testbench(
            netlist,
            cell,
            pdk=prof.name,
            corner=corner,
            supplies=supplies or {roles["vdd"]: vdd, roles["vss"]: 0.0},
            isources=isources,
            loads={roles["vref"]: cl},
            probes=[roles["vref"]],
            workdir=wd,
            timeout=timeout,
            extra_lines=PRECISION,
        )

    vref = roles["vref"]
    per: Dict[str, Dict[str, Any]] = {}
    data: Dict[str, Any] = {}
    warnings: List[str] = []
    for corner in corner_list:
        wd = os.path.join(workdir, corner)
        m: Dict[str, Any] = {}
        t = tb(corner, wd)
        # 1. nominal operating point and supply current
        r = t.run(
            ["op", f"echo \"mg_op = $&v({vref}) $&i(Vsupply0)\""],
            analysis="op",
            workdir=os.path.join(wd, "op"),
        )
        vals = _echoed(r.stdout).get("op", [])
        if len(vals) < 2:
            raise RuntimeError(
                f"[{corner}] operating point produced no data — see {os.path.join(wd, 'op')}/input.spice"
            )
        m["vref_v"] = vals[0]
        _oc = _confirm_op(
            t, {vref: vals[0], "i(Vsupply0)": vals[1]}, wd, f"[{corner}] ", warnings, confirm_op
        )
        m["op_confirmed"] = _oc["op_confirmed"]
        if "op_ramp" in _oc:
            m["op_ramp"] = _oc["op_ramp"]
        if not rail_bounded(vals[0], vdd):
            warnings.append(
                f"[{corner}] VREF = {vals[0]:.6g} V is outside the supply rails "
                f"(0..{vdd:g} V): the DC solution is a non-physical state (collapsed "
                f"or unconverged), so the metrics below do not characterise the "
                f"reference"
            )
        i_tot = abs(vals[1])
        m["ivdd_ua"] = max(i_tot - (ibias if (use_ib and sign < 0) else 0.0), 0.0) * 1e6
        # 2. temperature sweep
        rt = t.dc("temp", t_lo, t_hi, t_step)
        if rt.ok and rt.x:
            ys = rt.get(vref)
            span = (t_hi - t_lo) or 1.0
            m["tc_ppm_c"] = (max(ys) - min(ys)) / abs(m["vref_v"]) / span * 1e6
            m["vref_t_min_v"], m["vref_t_max_v"] = min(ys), max(ys)
            data.setdefault("temp_sweep", {})[corner] = {"t": rt.x, "vref": ys}
        else:
            warnings.append(f"[{corner}] temperature sweep produced no data")
        # 3. line regulation
        sweep_lo = min(lo_v, vdd) - 0.3
        step = 0.02
        rl = t.dc(roles["vdd"], sweep_lo, max(hi_v, vdd), step)
        if rl.ok and rl.x:
            win = [y for x, y in zip(rl.x, rl.get(vref)) if lo_v - 1e-9 <= x <= hi_v + 1e-9]
            if win:
                m["dvref_line_mv"] = (max(win) - min(win)) * 1e3
                m["line_reg_mv_v"] = m["dvref_line_mv"] / max(hi_v - lo_v, 1e-9)
            data.setdefault("line_sweep", {})[corner] = {"vdd": rl.x, "vref": rl.get(vref)}
        else:
            warnings.append(f"[{corner}] line sweep produced no data")
        # 4. PVT grid: VDD {lo, nom, hi} x T {lo, 27, hi}
        ctrl = []
        k = 0
        grid = []
        for v in (lo_v, vdd, hi_v):
            for temp in (t_lo, 27.0, t_hi):
                ctrl += [
                    f"alter Vsupply0 dc={v}",
                    f"option temp={temp}",
                    "op",
                    f"echo \"mg_pvt{k} = $&v({vref})\"",
                ]
                grid.append((v, temp))
                k += 1
        rp = t.run(ctrl, analysis="pvt", workdir=os.path.join(wd, "pvt"))
        ev = _echoed(rp.stdout)
        pvt = [ev.get(f"pvt{i}", [None])[0] for i in range(k)]
        if all(x is not None for x in pvt):
            m["vref_pvt_min_v"], m["vref_pvt_max_v"] = min(pvt), max(pvt)
            data.setdefault("pvt", {})[corner] = [
                {"vdd": g[0], "temp": g[1], "vref": x} for g, x in zip(grid, pvt)
            ]
        if not quick:
            # 5. IBIAS sensitivity
            if use_ib and ibias_sweep:
                ctrl = []
                for i, ib in enumerate(ibias_sweep):
                    ctrl += [f"alter Iisrc0 dc={sign * ib}", "op", f"echo \"mg_ib{i} = $&v({vref})\""]
                ri = t.run(ctrl, analysis="ibias", workdir=os.path.join(wd, "ibias"))
                ev = _echoed(ri.stdout)
                vs = [ev.get(f"ib{i}", [None])[0] for i in range(len(ibias_sweep))]
                if all(x is not None for x in vs):
                    m["ibias_sens_mv"] = max(abs(x - m["vref_v"]) for x in vs) * 1e3
                    m["vref_vs_ibias"] = dict(zip([f"{ib * 1e6:g}uA" for ib in ibias_sweep], vs))
            # 6. PSRR at 10 Hz
            try:
                tp = tb(corner, os.path.join(wd, "psrr"))
                ra = tp.ac(10, 1e6, points=10, ac_node=roles["vdd"])
                if ra.ok and ra.x:
                    mag = ra.get(vref)
                    m["psrr_db"] = 20 * math.log10(max(mag[0], 1e-12))
                    k1 = min(range(len(ra.x)), key=lambda i: abs(ra.x[i] - 1e3))
                    m["psrr_1k_db"] = 20 * math.log10(max(mag[k1], 1e-12))
            except Exception as e:  # noqa: BLE001
                warnings.append(f"[{corner}] PSRR: {e}")
            # 7. startup: VDD ramps 0 -> vdd in 10 us; IBIAS ramps with it
            ts = Testbench(
                netlist,
                cell,
                pdk=prof.name,
                corner=corner,
                supplies={roles["vdd"]: f"PWL(0 0 10u {vdd})", roles["vss"]: 0.0},
                isources=({roles["ibias"]: f"PWL(0 0 10u {sign * ibias})"} if use_ib else {}),
                loads={vref: cl},
                probes=[vref],
                workdir=os.path.join(wd, "startup"),
                timeout=timeout,
                extra_lines=PRECISION,
            )
            rs = ts.tran("0.1u", "200u")
            if rs.ok and rs.x:
                y = rs.get(vref)
                st = _settle_time(rs.x, y)
                m["startup_us"] = st * 1e6 if st is not None else None
                m["startup_final_v"] = y[-1]
                if abs(y[-1] - m["vref_v"]) > 0.05 * abs(m["vref_v"]):
                    warnings.append(
                        f"[{corner}] after the VDD ramp VREF settles at "
                        f"{y[-1]:.4f} V, not the DC solution {m['vref_v']:.4f} V "
                        f"— the reference may need a startup circuit"
                    )
                    m["startup_ok"] = False
                else:
                    m["startup_ok"] = True
        per[corner] = m

    nominal = per[corner_list[0]] if prof.default_corner not in per else per[prof.default_corner]
    agg: Dict[str, Any] = {"vref_v": nominal.get("vref_v")}
    for key in (
        "tc_ppm_c",
        "line_reg_mv_v",
        "dvref_line_mv",
        "ivdd_ua",
        "ibias_sens_mv",
        "startup_us",
        "psrr_db",
    ):
        vals = [p[key] for p in per.values() if p.get(key) is not None]
        if vals:
            agg[key] = max(vals)
    mins = [p["vref_pvt_min_v"] for p in per.values() if "vref_pvt_min_v" in p]
    maxs = [p["vref_pvt_max_v"] for p in per.values() if "vref_pvt_max_v" in p]
    if mins:
        agg["vref_pvt_min_v"], agg["vref_pvt_max_v"] = min(mins), max(maxs)
    if "vref_t_min_v" in nominal:
        agg["vref_t_min_v"], agg["vref_t_max_v"] = nominal["vref_t_min_v"], nominal["vref_t_max_v"]
    _ocs = [p.get("op_confirmed") for p in per.values()]
    if any(c is False for c in _ocs):
        agg["op_confirmed"] = False
    elif _ocs and all(c is True for c in _ocs):
        agg["op_confirmed"] = True
    if any(p.get("startup_ok") is False for p in per.values()):
        agg["startup_ok"] = False
    elif any("startup_ok" in p for p in per.values()):
        agg["startup_ok"] = True
    return {
        "metrics": agg,
        "per_corner": per,
        "corners": corner_list,
        "conditions": {
            "pdk": prof.name,
            "cell": cell,
            "ports": roles,
            "vdd": vdd,
            "vdd_window": [lo_v, hi_v],
            "temp_range": [t_lo, t_hi, t_step],
            "ibias_a": ibias if use_ib else 0.0,
            "ibias_dir": ibias_dir if use_ib else None,
            "cl": cl,
        },
        "data": data,
        "warnings": warnings,
    }


# ── amplifier ─────────────────────────────────────────────────────────


def _trim_input(probe, target, limit_uv):
    """Bracket the measured DC offset. Never assume the amplifier's polarity."""
    samples = []

    def sample(trim):
        value = probe(trim, len(samples))
        if not math.isfinite(value):
            raise ValueError("Invalid DC output during input trim")
        samples.append(dict(trim_uv=trim, vout_dc_v=value))
        return value - target

    error = sample(0.0)
    if abs(error) <= 0.001:
        return samples
    for bound in (limit_uv, -limit_uv):
        other = sample(bound)
        if abs(other) <= 0.001:
            return samples
        if error * other < 0:
            break
    else:
        raise ValueError("Output target not bracketed within the differential trim limit")
    start = 0.0
    for _ in range(24):
        mid = (start + bound) / 2
        residual = sample(mid)
        if abs(residual) <= 0.001:
            return samples
        if residual * error < 0:
            bound = mid
        else:
            start = mid
    raise ValueError("Input trim failed to converge within 1 mV of the requested output")


def measure_ota(
    netlist: str,
    *,
    out: str,
    inp: str,
    inn: Optional[str] = None,
    supplies: Optional[Dict[str, float]] = None,
    bias: Optional[Dict[str, float]] = None,
    vcm: Optional[float] = None,
    cl: str = "1p",
    pdk: Optional[str] = None,
    corner: Optional[str] = None,
    workdir: Optional[str] = None,
    timeout: Optional[float] = None,
    confirm_op: bool = True,
    temp: Optional[float] = None,
    target_vout: Optional[float] = None,
    trim_limit_uv: Optional[float] = None,
) -> Dict[str, Any]:
    """DC gain, -3 dB bandwidth, unity-gain frequency, phase margin, supply current."""
    if timeout is None:
        from mg.config import tool_timeout

        timeout = tool_timeout("ngspice")
    if workdir is None:
        from mg.output_paths import new_run_directory

        workdir = str(new_run_directory("measurements", "ota"))
    from mg import pdk_profile

    cell = re.search(r"^\s*\.subckt\s+(\S+)", netlist, re.I | re.M).group(1)
    sub_ports = Testbench._ports_from_netlist(netlist, cell)
    prof = pdk_profile.resolve(pdk) if pdk else Testbench._profile_for(None, netlist)
    if not supplies:
        roles = _role_ports(sub_ports, None)
        supplies = {roles["vdd"]: prof.supply_v, roles["vss"]: 0.0}
    vdd = max(supplies.values())
    vcm = vdd / 2 if vcm is None else vcm
    sources = dict(bias or {})
    sources[inp] = vcm
    if inn:
        sources[inn] = vcm
    if temp is not None and (type(temp) not in (int, float) or not math.isfinite(temp) or temp <= -273.15):
        raise ValueError("Temperature must be finite and above absolute zero")
    tb = Testbench(
        netlist,
        cell,
        pdk=prof.name,
        temp=temp,
        corner=corner or prof.default_corner,
        supplies=supplies,
        sources=sources,
        loads={out: cl},
        probes=[out],
        workdir=workdir,
        timeout=timeout,
        extra_lines=(".options reltol=1e-6 abstol=1e-14 vntol=1e-8",),
    )
    tb.validate_stimulus()
    samples = None
    if target_vout is not None or trim_limit_uv is not None:
        if not inn or inp.casefold() == inn.casefold():
            raise ValueError("Trim requires two distinct differential inputs")
        if not all(type(v) in (int, float) and math.isfinite(v) for v in (target_vout, trim_limit_uv)):
            raise ValueError("Provide finite target_vout and trim_limit_uv together")
        if not min(supplies.values()) < target_vout < vdd or trim_limit_uv <= 0:
            raise ValueError("Output target must be inside the supply rails and trim limit positive")
        if trim_limit_uv * 0.5e-6 > min(vdd - vcm, vcm - min(supplies.values())):
            raise ValueError("Differential input trim would exceed the supply rails")

        def probe(trim, index):
            tb.sources[inp] = vcm + trim * 0.5e-6
            tb.sources[inn] = vcm - trim * 0.5e-6
            check = tb.run(
                ["op", f'echo "mg_op = $&v({out})"'],
                analysis="op",
                workdir=os.path.join(workdir, f"trim_{index:02}"),
            )
            values = _echoed(check.stdout).get("op", [])
            if not values:
                raise ValueError("Missing DC output during input trim")
            return values[0]

        samples = _trim_input(probe, target_vout, trim_limit_uv)
    r = tb.run(
        ["op", f"echo \"mg_op = $&v({out}) $&i(Vsupply0)\""],
        analysis="op",
        workdir=os.path.join(workdir, "op"),
    )
    vals = _echoed(r.stdout).get("op", [])
    m: Dict[str, Any] = {}
    warnings_ota: List[str] = []
    if len(vals) >= 2 and all(map(math.isfinite, vals[:2])):
        m["vout_dc_v"] = vals[0]
        m["idd_ua"] = abs(vals[1]) * 1e6
        m["power_uw"] = abs(vals[1]) * vdd * 1e6
    else:
        m["op_confirmed"] = False
        warnings_ota.append("missing or invalid operating point")
    if samples:
        if "vout_dc_v" not in m or abs(m["vout_dc_v"] - target_vout) > 0.001:
            raise ValueError("Repeat DC operating point failed the 1 mV trim tolerance")
        m.update(trim_uv=samples[-1]["trim_uv"], target_vout=target_vout, trim_limit_uv=trim_limit_uv,
                 untrimmed_vout_dc_v=samples[0]["vout_dc_v"], trim_samples=samples,
                 output_error_mv=1000 * (m["vout_dc_v"] - target_vout))
    ra = tb.ac(1, 1e10, points=20, ac_node=inp)
    if ra.ok and ra.x and ra.x[-1] >= 9.99e9:
        mag = ra.get(out)
        re_p, im_p = ra.get(f"{out}.re"), ra.get(f"{out}.im")
        if any(
            len(series) != len(ra.x) or not all(map(math.isfinite, series)) for series in (mag, re_p, im_p)
        ):
            raise ValueError("invalid AC response")
        db = [20 * math.log10(max(v, 1e-15)) for v in mag]
        m["gain_db"] = db[0]
        bw = ra.bandwidth_3db(out)
        if bw is not None:
            m["bw_hz"] = bw
        ugf = None
        for i in range(1, len(db)):
            if db[i - 1] >= 0 > db[i]:
                t = db[i - 1] / (db[i - 1] - db[i])
                ugf = ra.x[i - 1] * (ra.x[i] / ra.x[i - 1]) ** t
                # Interpolate phase at the same log-frequency fraction used
                # for gain, including a wrap at +/-180 degrees.
                start = math.degrees(math.atan2(im_p[i - 1], re_p[i - 1]))
                end = math.degrees(math.atan2(im_p[i], re_p[i]))
                ph = start + t * ((end - start + 180) % 360 - 180)
                ph0 = math.degrees(math.atan2(im_p[0], re_p[0]))
                m["phase_margin_deg"] = 180.0 - abs(_unwrap(ph - ph0))
                break
        if ugf is not None:
            m["ugf_hz"] = ugf
    if "vout_dc_v" in m:
        # A high-gain amplifier can need milliseconds to settle open-loop.
        # Allow twelve dominant-pole time constants, bounded at 50 ms.
        from mg.analysis import RAMP_STOP, RAMP_TIME

        bw = m.get("bw_hz")
        stop_s = (
            min(0.05, max(RAMP_STOP, RAMP_TIME + 12 / (2 * math.pi * bw))) if bw and bw > 0 else RAMP_STOP
        )
        m["ramp_stop_s"] = stop_s
        _w: List[str] = []
        _oc = _confirm_op(
            tb, {out: vals[0], "i(Vsupply0)": vals[1]}, workdir, "", _w, confirm_op, stop_s=stop_s
        )
        m["op_confirmed"] = _oc["op_confirmed"]
        if "op_ramp" in _oc:
            m["op_ramp"] = _oc["op_ramp"]
        warnings_ota.extend(_w)
    return {
        "metrics": m,
        "conditions": {
            "pdk": prof.name,
            "cell": cell,
            "vcm": vcm,
            "supplies": supplies,
            "cl": cl,
            "corner": tb.corner,
            **({"temp": temp} if temp is not None else {}),
        },
        "warnings": warnings_ota,
    }


def _unwrap(deg: float) -> float:
    while deg <= -360:
        deg += 360
    while deg > 0:
        deg -= 360
    return deg


# ── regulator (LDO) ───────────────────────────────────────────────────
#
# Metric names (regulator), each reported as the worst case over the
# conditions it was measured at, with the conditions named under ``worst``:
#     vout_v            VOUT at the nominal sample (nominal corner/supply, 27 C, lightest load)
#     vout_min_v / vout_max_v   extremes over every confirmed sample
#     dropout_v         VDD - VOUT, largest over the grid
#     iq_ua             ground current at the lightest load (no load when 0 A is in loads)
#     line_reg_mv_v     |dVOUT/dVDD| between the lowest and highest supply, mV/V
#     load_reg_mv_ma    |dVOUT/dIload| between the lightest and heaviest load, mV/mA
#     loop_gain_db      DC loop gain (Tian/Middlebrook two-injection method), smallest
#     ugf_hz / pm_deg   loop unity-gain frequency and phase margin, smallest
#     undershoot_mv / overshoot_mv / settle_us   lightest -> heaviest load step
#
# Loop gain: the regulator's feedback loop is closed inside the subcircuit, so
# it is broken by editing the netlist: a 0 V series source is inserted at the
# VOUT terminal of the feedback resistor (auto-detected, or ``loop_break``).
# Tv = -v(A)/v(B) with a series AC voltage, Ti = -iA/(iA+1) with a shunt AC
# current into B, and T = (Tv*Ti - 1)/(Tv + Ti + 2) (Tian, 2001): exact for any
# single break, whatever the impedances either side.


class LdoUsageError(ValueError):
    """A bad regulator request (port map, grids): a usage error, not a simulator failure."""


LDO_DEFAULT_PORTS = {"vdd": "VDD", "vss": "VSS", "vref": "VREF", "vout": "VOUT"}
LDO_OPTIONAL_ROLES = ("enable", "bias", "sense", "vbias")

#: Metrics whose worst case is the largest / smallest value over the grid.
_WORST_HIGH = (
    "dropout_v",
    "iq_ua",
    "line_reg_mv_v",
    "load_reg_mv_ma",
    "undershoot_mv",
    "overshoot_mv",
    "settle_us",
)
_WORST_LOW = ("loop_gain_db", "pm_deg", "ugf_hz")


def bind_ldo_ports(sub_ports: Sequence[str], given: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Bind regulator roles to subcircuit ports BY NAME, never by position.

    The returned names carry the netlist's own spelling. Raises
    :class:`LdoUsageError` for an unknown role or a name that is not a port.
    """
    given = {k: v for k, v in dict(given or {}).items() if v}
    unknown = sorted(set(given) - set(LDO_DEFAULT_PORTS) - set(LDO_OPTIONAL_ROLES))
    if unknown:
        raise LdoUsageError(
            f"unknown port role(s) {unknown}; roles: {sorted(LDO_DEFAULT_PORTS) + list(LDO_OPTIONAL_ROLES)}"
        )
    want = {**LDO_DEFAULT_PORTS, **given}
    by_upper = {p.upper(): p for p in sub_ports}
    bound: Dict[str, str] = {}
    for role, name in want.items():
        hit = by_upper.get(str(name).upper())
        if hit is None:
            raise LdoUsageError(
                f"{role} is mapped to {name!r}, which is not a port of the subcircuit "
                f"(ports: {', '.join(sub_ports)}); pass ports={{'{role}': '<port name>'}}"
            )
        bound[role] = hit
    seen: Dict[str, str] = {}
    for role, name in bound.items():
        if name.upper() in seen:
            raise LdoUsageError(f"roles {seen[name.upper()]} and {role} are both mapped to port {name!r}")
        seen[name.upper()] = role
    return bound


def ldo_grid(
    corners: Sequence[str], supplies: Sequence[float], temps: Sequence[float], loads: Sequence[float]
) -> List[Dict[str, Any]]:
    """Every (corner, temperature, supply, load) condition, in run order."""
    return [
        {"corner": c, "temp": t, "vdd": v, "load_a": load_current}
        for c in corners
        for t in temps
        for v in supplies
        for load_current in loads
    ]


def _num(x: float) -> str:
    return repr(float(x)) if x else "0"


def _cond(s: Dict[str, Any]) -> Dict[str, Any]:
    return {k: s[k] for k in ("corner", "vdd", "temp", "load_a") if k in s}


def _fmt_cond(c: Dict[str, Any]) -> str:
    vdd = c.get("vdd")
    vtxt = f"{vdd[0]:g}..{vdd[1]:g}" if isinstance(vdd, (list, tuple)) else f"{vdd:g}"
    load = c.get("load_a")
    ltxt = (
        f"{load[0] * 1e3:g}..{load[1] * 1e3:g} mA"
        if isinstance(load, (list, tuple))
        else f"{load * 1e3:g} mA"
    )
    return f"corner={c.get('corner')}, VDD={vtxt} V, T={c.get('temp'):g} C, load={ltxt}"


# -- netlist surgery for the loop break ------------------------------------


def _subckt_lines(netlist: str, cell: str):
    """(start, end, entries): index of the .subckt and .ends lines and the body as
    logical element lines [(first_physical_index, last_physical_index, text)]."""
    lines = netlist.splitlines()
    start = end = None
    for i, ln in enumerate(lines):
        parts = ln.split()
        if (
            start is None
            and len(parts) > 1
            and parts[0].lower() == ".subckt"
            and parts[1].lower() == cell.lower()
        ):
            start = i
        elif start is not None and parts and parts[0].lower() == ".ends":
            end = i
            break
    if start is None or end is None:
        raise LdoUsageError(f".subckt {cell} (with its .ends) not found in the netlist")
    entries = []
    for i in range(start + 1, end):
        ln = lines[i]
        s = ln.strip()
        if not s or s[0] in "*;":
            continue
        if s.startswith("+") and entries:
            a, _, txt = entries[-1]
            entries[-1] = (a, i, txt + " " + s[1:].strip())
        else:
            entries.append((i, i, s))
    return lines, start, end, entries


def _element(text: str) -> Dict[str, Any]:
    """name, nodes, model and kind of one element line (X devices, M, R)."""
    toks = text.split()
    pre = [t for t in toks if "=" not in t]
    name = pre[0]
    kind, nodes, model = "other", [], ""
    if name[0].upper() == "X" and len(pre) >= 3:
        model = pre[-1]
        nodes = pre[1:-1]
    elif name[0].upper() in "MR":
        nodes = pre[1:5] if name[0].upper() == "M" else pre[1:3]
        model = pre[len(nodes) + 1] if len(pre) > len(nodes) + 1 else ""
    ml = model.lower()
    if "fet" in ml or name[0].upper() == "M":
        kind = "mos"
    elif "res" in ml or ml in ("ppolyf_u", "ppolyf_u_1k") or name[0].upper() == "R":
        kind = "res"
    return {"name": name, "nodes": nodes, "model": model, "kind": kind, "tokens": toks}


def find_loop_breaks(netlist: str, cell: str, vout: str, exclude: Sequence[str] = ()) -> List[Dict[str, str]]:
    """Feedback-sense resistors: one terminal on ``vout``, the other on a net that
    drives MOS gates and touches no MOS source/drain. Returns [{element, net}]."""
    _, _, _, entries = _subckt_lines(netlist, cell)
    els = [_element(t) for _, _, t in entries]
    skip = {x.upper() for x in exclude} | {vout.upper()}
    gate_nets, sd_nets = set(), set()
    for e in els:
        if e["kind"] == "mos" and len(e["nodes"]) >= 3:
            gate_nets.add(e["nodes"][1].upper())
            sd_nets.update(n.upper() for n in (e["nodes"][0], e["nodes"][2]))
    out = []
    for e in els:
        if e["kind"] != "res" or len(e["nodes"]) < 2:
            continue
        a, b = e["nodes"][0].upper(), e["nodes"][1].upper()
        for mine, other in ((a, b), (b, a)):
            if mine == vout.upper() and other not in skip and other in gate_nets and other not in sd_nets:
                out.append({"element": e["name"], "net": vout})
    return out


def kelvin_loop_break(netlist: str, cell: str, sense: str):
    """Find a unique series resistance at a dedicated extracted Kelvin terminal.

    A full-RC PEX deck can split the pad net before the feedback resistor.
    A branch, an active device or a missing series element requires an
    explicit loop break. Capacitive loading stays connected to the pad.
    """
    _, _, _, entries = _subckt_lines(netlist, cell)
    candidates = []
    for _, _, text in entries:
        tokens = text.split()
        if not tokens or tokens[0][0].upper() in "C.*":
            continue
        element = _element(text)
        if not any(n.upper() == sense.upper() for n in tokens[1:]):
            continue
        if (
            not element["name"].upper().startswith("R")
            or len(element["nodes"]) != 2
            or sum(n.upper() == sense.upper() for n in element["nodes"]) != 1
        ):
            return []
        candidates.append(dict(element=element["name"], net=sense))
    return candidates if len(candidates) == 1 else []


def insert_loop_break(netlist: str, cell: str, element: str, net: str, port_names: Sequence[str]) -> tuple:
    """Break the loop at ``element``'s ``net`` terminal; returns (netlist, info).

    The element's terminal moves to a new net B and ``Vloopprobe net B 0 V`` (AC
    amplitude set later) joins them; ``Iloopinj`` pushes a shunt current into B.
    """
    lines, start, end, entries = _subckt_lines(netlist, cell)
    hits = [x for x in entries if x[2].split()[0].lower() == element.lower()]
    if not hits:
        raise LdoUsageError(f"loop_break element {element!r} not found in .subckt {cell}")
    a, b, text = hits[0]
    toks = text.split()
    el = _element(text)
    new = "mg_lb_b"
    done = False
    for i in range(1, len(toks)):
        if "=" in toks[i]:
            break
        if i - 1 < len(el["nodes"]) and toks[i].upper() == net.upper():
            toks[i], done = new, True
            break
    if not done:
        raise LdoUsageError(f"element {element!r} has no terminal on net {net!r}")
    body = lines[:a] + [" ".join(toks)] + lines[b + 1 : end]
    body += [f"Vloopprobe {net} {new} dc 0 ac 0", f"Iloopinj 0 {new} dc 0 ac 0"]
    out = "\n".join(body + lines[end:]) + "\n"
    is_port = net.upper() in {p.upper() for p in port_names}
    info = {
        "element": element,
        "net": net,
        "new_net": new,
        "probe_a": net if is_port else f"xdut.{net.lower()}",
        "probe_b": f"xdut.{new}",
        "vsource": "v.xdut.vloopprobe",
        "isource": "i.xdut.iloopinj",
        "ibranch": "i(v.xdut.vloopprobe)",
    }
    return out, info


# -- pure analysis helpers --------------------------------------------------


def tian_loop_gain(va: Sequence[complex], vb: Sequence[complex], ia: Sequence[complex]) -> List[complex]:
    """T = (Tv*Ti - 1)/(Tv + Ti + 2) from the two injection runs.

    ``va``/``vb`` are the node phasors of the series-voltage run (Tv = -va/vb);
    ``ia`` is the current through the 0 V series source (A -> B) of the shunt-
    current run with a 1 A AC injection into B (Ti = -ia/(ia + 1)).
    """
    out = []
    for a, b, i in zip(va, vb, ia):
        tv = -a / b if b else complex("nan")
        ti = -i / (i + 1.0) if (i + 1.0) else complex("nan")
        out.append((tv * ti - 1.0) / (tv + ti + 2.0))
    return out


def loop_summary(freq: Sequence[float], t: Sequence[complex]) -> Dict[str, Any]:
    """loop_gain_db, ugf_hz, pm_deg (None when undefined) and notes for a loop-gain sweep."""
    out: Dict[str, Any] = {"loop_gain_db": None, "ugf_hz": None, "pm_deg": None, "notes": []}
    if not freq or len(freq) != len(t):
        out["notes"].append("no loop-gain data")
        return out
    db = [20 * math.log10(max(abs(x), 1e-30)) for x in t]
    ph, prev = [], None
    for x in t:
        p = math.degrees(math.atan2(x.imag, x.real))
        if prev is not None:
            while p - prev > 180:
                p -= 360
            while p - prev < -180:
                p += 360
        ph.append(p)
        prev = p
    out["loop_gain_db"] = db[0]
    if t[0].real < 0:
        out["notes"].append(
            "the low-frequency loop gain is negative (positive feedback, or the "
            "break is not in the feedback loop); phase margin is not reported"
        )
        return out
    for i in range(1, len(db)):
        if db[i - 1] >= 0 > db[i]:
            frac = db[i - 1] / (db[i - 1] - db[i])
            out["ugf_hz"] = freq[i - 1] * (freq[i] / freq[i - 1]) ** frac
            ph_u = ph[i - 1] + frac * (ph[i] - ph[i - 1])
            out["pm_deg"] = 180.0 + (ph_u - ph[0])
            return out
    out["notes"].append(
        "the loop gain never crosses 0 dB in the swept range"
        + (
            " (it is above 0 dB throughout: raise the sweep ceiling)"
            if db[-1] > 0
            else " (it is below 0 dB from the start: no regulation)"
        )
    )
    return out


def ldo_step_metrics(
    t: Sequence[float], y: Sequence[float], *, td: float, tr: float, pw: float, tf: float, tol: float = 0.01
) -> Dict[str, Any]:
    """Load-step response of VOUT for a pulse that rises at ``td`` (rise ``tr``), holds
    ``pw`` and falls (``tf``).

    undershoot_mv: how far VOUT dips below its pre-step value after the load rises.
    overshoot_mv: how far it rises above its final settled value after the load falls.
    settle_us: time from the start of an edge until VOUT stays within ``tol`` (fraction of
    the settled value) of that edge's settled value, the slower of the two edges. ``settled``
    is False (settle_us None) when a window ends before VOUT stops moving.
    """
    t_fall = td + tr + pw
    out: Dict[str, Any] = {"undershoot_mv": None, "overshoot_mv": None, "settle_us": None, "settled": False}

    def window(lo, hi):
        return [(a, b) for a, b in zip(t, y) if lo <= a <= hi]

    pre = window(td * 0.8, td)
    heavy = window(td, t_fall)
    after = window(t_fall, t[-1] if t else t_fall)
    if len(pre) < 1 or len(heavy) < 3 or len(after) < 3:
        return out
    y_pre = sum(b for _, b in pre[-3:]) / len(pre[-3:])
    n = max(3, len(heavy) // 20)
    y_heavy = sum(b for _, b in heavy[-n:]) / n
    m = max(3, len(after) // 20)
    y_end = sum(b for _, b in after[-m:]) / m
    out["undershoot_mv"] = max(0.0, y_pre - min(b for _, b in heavy)) * 1e3
    out["overshoot_mv"] = max(0.0, max(b for _, b in after) - y_end) * 1e3
    out["vout_pre_v"], out["vout_heavy_v"], out["vout_end_v"] = y_pre, y_heavy, y_end

    def settle(win, ref, t0):
        band = abs(ref) * tol
        tail = win[-max(3, len(win) // 10) :]
        if max(b for _, b in tail) - min(b for _, b in tail) > band:
            return None
        last = t0
        for a, b in win:
            if abs(b - ref) > band:
                last = a
        return last - t0

    s1, s2 = settle(heavy, y_heavy, td), settle(after, y_end, t_fall)
    if s1 is not None and s2 is not None:
        out["settled"] = True
        out["settle_us"] = max(s1, s2) * 1e6
    return out


def _worst_of(rows: Sequence[Dict[str, Any]], sense: str) -> Optional[Dict[str, Any]]:
    if not rows:
        return None
    return (max if sense == "high" else min)(rows, key=lambda r: r["value"])


def ldo_aggregate(rows: Dict[str, List[Dict[str, Any]]], nominal: Optional[Dict[str, Any]] = None) -> tuple:
    """(metrics, worst): the worst case of each row table and where it occurred."""
    metrics: Dict[str, Any] = {}
    worst: Dict[str, Any] = {}

    def put(name, row):
        if row is not None:
            metrics[name] = row["value"]
            worst[name] = {"value": row["value"], **row["conditions"]}

    if nominal is not None and nominal.get("vout_v") is not None:
        put("vout_v", {"value": nominal["vout_v"], "conditions": {**_cond(nominal), "nominal": True}})
    put("vout_min_v", _worst_of(rows.get("vout_v", []), "low"))
    put("vout_max_v", _worst_of(rows.get("vout_v", []), "high"))
    for name in _WORST_HIGH:
        put(name, _worst_of(rows.get(name, []), "high"))
    for name in _WORST_LOW:
        put(name, _worst_of(rows.get(name, []), "low"))
    return metrics, worst


def _badness(spec, v: float) -> float:
    if spec.op in (">=", ">"):
        return spec.target - v
    if spec.op in ("<=", "<"):
        return v - spec.target
    if spec.op == "==":
        return abs(v - spec.target)
    return abs(v - spec.target) / (abs(spec.target) or 1.0)


def ldo_spec_worst(rows: Dict[str, List[Dict[str, Any]]], specs: Sequence[Spec]) -> tuple:
    """(spec_metrics, failing): every spec is judged on every condition it was measured at.

    ``spec_metrics`` maps a spec name to the value at its worst condition (what the spec
    engine then evaluates); ``failing`` lists those worst conditions that miss the spec.
    """
    spec_metrics: Dict[str, float] = {}
    failing: List[Dict[str, Any]] = []
    for s in specs:
        rs = rows.get(s.name)
        if not rs:
            continue
        w = max(rs, key=lambda r: _badness(s, r["value"]))
        spec_metrics[s.name] = w["value"]
        if not s.check(w["value"]):
            failing.append(
                {
                    "metric": s.name,
                    "value": w["value"],
                    "op": s.op,
                    "target": s.target,
                    "unit": s.unit,
                    "conditions": w["conditions"],
                    "n_failing": sum(1 for r in rs if not s.check(r["value"])),
                    "n_samples": len(rs),
                }
            )
    return spec_metrics, failing


def _rows(samples: List[Dict[str, Any]], lmin: float) -> Dict[str, List[Dict[str, Any]]]:
    """Per-sample and per-group metric rows from the confirmed samples."""
    rows: Dict[str, List[Dict[str, Any]]] = {
        k: [] for k in ("vout_v", "dropout_v", "iq_ua", "line_reg_mv_v", "load_reg_mv_ma")
    }
    for s in samples:
        rows["vout_v"].append({"value": s["vout_v"], "conditions": _cond(s)})
        rows["dropout_v"].append({"value": s["dropout_v"], "conditions": _cond(s)})
        if s["load_a"] == lmin:
            rows["iq_ua"].append({"value": s["iq_ua"], "conditions": _cond(s)})
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for s in samples:
        groups.setdefault(("line", s["corner"], s["temp"], s["load_a"]), []).append(s)
        groups.setdefault(("load", s["corner"], s["temp"], s["vdd"]), []).append(s)
    for key, g in groups.items():
        kind, corner, temp, fixed = key
        axis = "vdd" if kind == "line" else "load_a"
        g = sorted(g, key=lambda s: s[axis])
        lo, hi = g[0], g[-1]
        if hi[axis] == lo[axis]:
            continue
        dv = abs(hi["vout_v"] - lo["vout_v"])
        if kind == "line":
            rows["line_reg_mv_v"].append(
                {
                    "value": dv / (hi["vdd"] - lo["vdd"]) * 1e3,
                    "conditions": {
                        "corner": corner,
                        "vdd": [lo["vdd"], hi["vdd"]],
                        "temp": temp,
                        "load_a": fixed,
                    },
                }
            )
        else:
            rows["load_reg_mv_ma"].append(
                {
                    "value": dv / (hi["load_a"] - lo["load_a"]),
                    "conditions": {
                        "corner": corner,
                        "vdd": fixed,
                        "temp": temp,
                        "load_a": [lo["load_a"], hi["load_a"]],
                    },
                }
            )
    return rows


# -- the recipe ------------------------------------------------------------


def _ldo_dc_grid(
    tb,
    *,
    corner_list,
    temp_list,
    supply_list,
    load_list,
    roles,
    enable_v,
    vbias_drop,
    vdd_p,
    vout,
    workdir,
    warnings,
):
    """Collect DC samples in one ngspice session per corner and temperature."""
    samples: List[Dict[str, Any]] = []
    for corner in corner_list:
        for temp in temp_list:
            wd = os.path.join(workdir, f"{corner}_T{temp:g}")
            t = tb(corner, temp, supply_list[0], wd)
            vsrc = t._source_name(vdd_p)
            esrc = t._source_name(roles["enable"]) if roles.get("enable") and enable_v is None else None
            ctrl, pts = [], []
            for vdd in supply_list:
                for load in load_list:
                    k = len(pts)
                    pts.append((vdd, load))
                    ctrl += [f"alter {vsrc} dc={_num(vdd)}"]
                    if roles.get("vbias"):
                        bias_source = t._source_name(roles["vbias"])
                        ctrl.append(f"alter {bias_source} dc={_num(max(0.0, vdd - vbias_drop))}")
                    if esrc:
                        ctrl += [f"alter {esrc} dc={_num(vdd)}"]
                    ctrl += [
                        f"alter Iisrc0 dc={_num(-load)}",
                        "op",
                        f"echo \"mg_pt{k} = $&v({vout}) $&i({vsrc})\"",
                    ]
            r = t.run(ctrl, analysis="ldo_op", workdir=os.path.join(wd, "op"))
            ev = _echoed(r.stdout)
            for k, (vdd, load) in enumerate(pts):
                vals = ev.get(f"pt{k}", [])
                s: Dict[str, Any] = {
                    "corner": corner,
                    "temp": temp,
                    "vdd": vdd,
                    "load_a": load,
                    "vout_v": None,
                    "op_confirmed": None,
                }
                if len(vals) >= 2:
                    idd = abs(vals[1])
                    s.update(vout_v=vals[0], idd_a=idd, iq_ua=(idd - load) * 1e6, dropout_v=vdd - vals[0])
                    if not rail_bounded(vals[0], vdd):
                        warnings.append(
                            f"[{_fmt_cond(_cond(s))}] VOUT = {vals[0]:.6g} V is "
                            f"outside the supply rails: a non-physical DC solution"
                        )
                else:
                    warnings.append(
                        f"[{_fmt_cond(_cond(s))}] the operating point produced no "
                        f"data — see {os.path.join(wd, 'op')}/input.spice"
                    )
                samples.append(s)
    if not any(s["vout_v"] is not None for s in samples):
        raise RuntimeError("no operating point converged on any condition — see " + workdir)
    return samples


def _confirm_ldo_samples(
    tb, samples, *, vdd_p, vout, supply_source, workdir, confirm_op, workers, ramp_fallback, warnings
):
    """Check startup against DC and exclude unconfirmed points from the aggregates."""
    from concurrent.futures import ThreadPoolExecutor

    def confirm(item):
        idx, s = item
        w: List[str] = []
        if s["vout_v"] is None:
            return idx, {"op_confirmed": None}, w
        wd = os.path.join(workdir, "confirm", f"p{idx}")
        t = tb(s["corner"], s["temp"], s["vdd"], wd, load=s["load_a"])
        oc = _confirm_op(
            t,
            {vout: s["vout_v"], f"i({t._source_name(vdd_p)})": -s["idd_a"]},
            wd,
            f"[{_fmt_cond(_cond(s))}] ",
            w,
            confirm_op,
        )
        return idx, oc, w

    n_workers = max(1, workers or min(4, os.cpu_count() or 1))
    if confirm_op:
        with ThreadPoolExecutor(max_workers=n_workers) as ex:
            results = list(ex.map(confirm, list(enumerate(samples))))
    else:
        results = [confirm(it) for it in enumerate(samples)]
    conf_warn: List[str] = []
    for idx, oc, w in results:
        samples[idx]["op_confirmed"] = oc["op_confirmed"]
        if "op_ramp" in oc:
            samples[idx]["op_ramp"] = oc["op_ramp"]
        conf_warn += w
    recovered: List[Dict[str, Any]] = []
    if confirm_op and ramp_fallback:
        for idx, oc, _w in results:
            sm_ = samples[idx]
            ramp = oc.get("op_ramp") or {}
            isrc = f"i({supply_source})"
            if oc["op_confirmed"] is False and oc.get("ramp_settled") and vout in ramp and isrc in ramp:
                recovered.append({**_cond(sm_), "vout_plain_v": sm_["vout_v"], "vout_v": ramp[vout]})
                idd = abs(ramp[isrc])
                sm_.update(
                    op_plain_v=sm_["vout_v"],
                    vout_v=ramp[vout],
                    idd_a=idd,
                    iq_ua=(idd - sm_["load_a"]) * 1e6,
                    dropout_v=sm_["vdd"] - ramp[vout],
                    recovered=True,
                )
    if recovered:
        warnings.append(
            f"{len(recovered)} operating point(s) disagreed with a settled supply "
            f"ramp and were taken from the ramp (OP_RECOVERED_FROM_RAMP; see "
            f"recovered[] and samples[].op_plain_v)"
        )
    warnings += conf_warn[:8]
    if len(conf_warn) > 8:
        warnings.append(
            f"... and {len(conf_warn) - 8} more operating-point confirmation warnings "
            f"(see samples[].op_confirmed)"
        )
    valid = [
        s
        for s in samples
        if s["vout_v"] is not None and (s["op_confirmed"] is not False or s.get("recovered"))
    ]
    unconfirmed = [
        {**_cond(s), "vout_v": s["vout_v"], "op_ramp": s.get("op_ramp")}
        for s in samples
        if s["op_confirmed"] is False and not s.get("recovered")
    ]
    if unconfirmed:
        warnings.append(
            f"{len(unconfirmed)} of {len(samples)} operating point(s) are unconfirmed "
            f"and excluded from every metric"
        )
    return valid, unconfirmed, recovered


def _ldo_dynamic_status(dyn, dgrid_all, load_list, dynamic, loop, step, lmin, lmax):
    """Compare delivered load steps and loop analyses against the requested grid."""
    exp_loop = len(dgrid_all) * len(load_list) if (dynamic != "none" and loop) else 0
    exp_step = len(dgrid_all) if (dynamic != "none" and step and lmax > lmin) else 0
    got_loop = sum(1 for d in dyn["loop"] if d.get("pm_deg") is not None)
    got_step = sum(1 for d in dyn["step"] if d.get("settled"))
    return {
        "loop_expected": exp_loop,
        "loop_delivered": got_loop,
        "step_expected": exp_step,
        "step_delivered": got_step,
        "incomplete": got_loop < exp_loop or got_step < exp_step,
    }


def _find_sample(samples, corner, vdd, temp, load):
    """The confirmed sample at one exact condition, or None."""
    want = (corner, vdd, temp, load)
    return next((s for s in samples if (s["corner"], s["vdd"], s["temp"], s["load_a"]) == want), None)


def _select_loop_break(netlist, cell, roles, sub_ports, loop_break, warnings):
    """Choose the feedback resistor and insert the probe. Returns (netlist, break) or (None, None)."""
    vout = roles["vout"]
    if loop_break:
        candidates = [loop_break]
    else:
        exclude = [roles["vdd"], roles["vss"], roles["vref"]]
        exclude += [roles[k] for k in LDO_OPTIONAL_ROLES if roles.get(k)]
        candidates = find_loop_breaks(netlist, cell, roles.get("sense", vout), exclude)
    if not candidates and roles.get("sense"):
        candidates = kelvin_loop_break(netlist, cell, roles["sense"])
    if len(candidates) == 1:
        net = candidates[0].get("net") or vout
        return insert_loop_break(netlist, cell, candidates[0]["element"], net, sub_ports)
    found = f"{len(candidates)} feedback-sense resistors" if candidates else "no feedback-sense resistor was"
    warnings.append(
        f"loop gain not measured: {found} found on VOUT"
        "; pass loop_break={'element': '<resistor>', 'net': '<net>'}"
    )
    return None, None


def _complex_signal(result, name):
    return [complex(re_, im) for re_, im in zip(result.signals[f"{name}.re"], result.signals[f"{name}.im"])]


def _measure_loop_gain(bench, brk, cond, samples, load_list, vout, fstart, fstop, workdir, warnings):
    """Tian two-injection loop gain at each load, only where the AC bias matches a confirmed point."""
    control = []
    for k, load in enumerate(load_list):
        control += [
            f"alter Iisrc0 dc={_num(-load)}",
            "op",
            f"echo \"mg_lop{k} = $&v({vout})\"",
            f"alter {brk['vsource']} ac=1",
            f"alter {brk['isource']} ac=0",
            f"ac dec 20 {fstart:g} {fstop:g}",
            f"wrdata lgv{k}.dat v({brk['probe_a']}) v({brk['probe_b']})",
            f"alter {brk['vsource']} ac=0",
            f"alter {brk['isource']} ac=1",
            f"ac dec 20 {fstart:g} {fstop:g}",
            f"wrdata lgi{k}.dat {brk['ibranch']}",
        ]
    run = bench.run(control, analysis="ldo_loop", workdir=workdir)
    levels = _echoed(run.stdout)
    results = []
    for k, load in enumerate(load_list):
        point = {**cond, "load_a": load}
        ref = _find_sample(samples, cond["corner"], cond["vdd"], cond["temp"], load)
        got = (levels.get(f"lop{k}") or [None])[0]
        if ref is None or got is None or abs(got - ref["vout_v"]) > 0.01:
            warnings.append(
                f"[{_fmt_cond(point)}] loop gain not reported: the AC operating point "
                f"(VOUT = {got}) does not match the confirmed point "
                f"({ref['vout_v'] if ref else 'none'}); LOOP_OP_MISMATCH"
            )
            continue
        res_v = SimResultT(analysis="ac", x_name="frequency")
        res_i = SimResultT(analysis="ac", x_name="frequency")
        _parse_wrdata(res_v, os.path.join(run.workdir, f"lgv{k}.dat"), "frequency", ["a", "b"], True)
        _parse_wrdata(res_i, os.path.join(run.workdir, f"lgi{k}.dat"), "frequency", ["ia"], True)
        if not res_v.x or not res_i.x or len(res_v.x) != len(res_i.x):
            warnings.append(f"[{_fmt_cond(point)}] loop gain produced no data — see {workdir}/input.spice")
            continue
        gain = tian_loop_gain(
            _complex_signal(res_v, "a"), _complex_signal(res_v, "b"), _complex_signal(res_i, "ia")
        )
        summary = loop_summary(res_v.x, gain)
        warnings.extend(f"[{_fmt_cond(point)}] {note}" for note in summary.pop("notes"))
        results.append({**point, **summary})
    return results


def _measure_load_step(bench, pulse, cond, ref, vout, settle_tol, warnings):
    """Load-step response, or None when it did not start from the confirmed point."""
    stop = pulse["td"] + pulse["tr"] + pulse["pw"] + pulse["tf"] + pulse["pw"]
    run = bench.tran(f"{max(stop / 6000, 1e-9):.3g}", f"{stop:g}")
    if not (run.ok and run.x):
        warnings.append(f"[{_fmt_cond(cond)}] the load-step transient produced no data")
        return None
    response = ldo_step_metrics(run.x, run.get(vout), **pulse, tol=settle_tol)
    before = response.get("vout_pre_v")
    if ref is None or before is None or abs(before - ref["vout_v"]) > 0.01:
        warnings.append(
            f"[{_fmt_cond(cond)}] load step not reported: the "
            f"transient starts from VOUT = {before}, "
            f"not the confirmed point; STEP_OP_MISMATCH"
        )
        return None
    if not response["settled"]:
        warnings.append(
            f"[{_fmt_cond(cond)}] the load-step response did not "
            f"settle within the {pulse['pw'] * 1e6:g} us windows; "
            f"settle_us not reported (raise step_window)"
        )
    return {**cond, **response}


def measure_ldo(
    netlist: str,
    *,
    pdk: Optional[str] = None,
    ports: Optional[Dict[str, str]] = None,
    vref: float = 1.2,
    corners: Any = None,
    supplies: Optional[Sequence[float]] = None,
    temps: Sequence[float] = (-40.0, 27.0, 125.0),
    loads: Sequence[float] = (0.0, 1e-3),
    cl: Optional[str] = None,
    enable_v: Optional[float] = None,
    ibias: float = 10e-6,
    vbias_drop: Optional[float] = None,
    dynamic: str = "nominal",
    loop: bool = True,
    step: bool = True,
    loop_break: Optional[Dict[str, str]] = None,
    step_tr: float = 1e-7,
    step_window: float = 150e-6,
    settle_tol: float = 0.01,
    fstart: float = 1.0,
    fstop: float = 1e9,
    workdir: Optional[str] = None,
    timeout: Optional[float] = None,
    confirm_op: bool = True,
    workers: Optional[int] = None,
    ramp_fallback: bool = True,
) -> Dict[str, Any]:
    """Characterise a regulator across corners x supplies x temperatures x loads.

    Terminals are bound by name from ``ports`` (defaults VDD VSS VREF VOUT; optional
    ``enable`` and ``bias``), so a PEX header in another order measures the same circuit.
    Every DC point is confirmed against a supply ramp; unconfirmed points are listed under
    ``unconfirmed`` and excluded from every metric, except that with ``ramp_fallback`` a point
    whose plain op disagrees with a SETTLED supply ramp is taken from the ramp (the state the
    circuit powers up into) and listed under ``recovered``; ngspice's plain op can return a
    false point on extracted netlists. See the section comment for metrics.
    """
    from mg import pdk_profile

    if timeout is None:
        from mg.config import tool_timeout

        timeout = tool_timeout("ngspice")
    m_cell = re.search(r"^\s*\.subckt\s+(\S+)", netlist, re.I | re.M)
    if not m_cell:
        raise LdoUsageError("no .subckt in the netlist")
    cell = m_cell.group(1)
    sub_ports = Testbench._ports_from_netlist(netlist, cell)
    roles = bind_ldo_ports(sub_ports, ports)  # before any simulation time is spent
    if ("vbias" in roles) != (vbias_drop is not None):
        raise LdoUsageError("specify both the vbias port and vbias_drop")
    if vbias_drop is not None and not 0 <= vbias_drop < float("inf"):
        raise LdoUsageError("vbias_drop must be finite and nonnegative")
    if dynamic not in ("nominal", "all", "none"):
        raise LdoUsageError(f"dynamic must be nominal, all or none, got {dynamic!r}")
    prof = pdk_profile.resolve(pdk) if pdk else Testbench._profile_for(None, netlist)
    if corners in (None, [], ()):
        corner_list = [prof.default_corner]
    elif corners == "all" or corners == ["all"]:
        corner_list = prof.corners
    else:
        corner_list = [prof.canonical_corner(c) for c in corners]
    nom_v = float(prof.supply_v)
    lo_v, hi_v = prof.supply_range
    supply_list = [float(v) for v in (supplies or sorted({lo_v, nom_v, hi_v}))]
    temp_list = [float(t) for t in temps]
    load_list = sorted({float(load_current) for load_current in loads})
    if not supply_list or not temp_list or not load_list:
        raise LdoUsageError("supplies, temps and loads must each hold at least one value")
    if any(v <= 0 for v in supply_list):
        raise LdoUsageError("supplies must be positive voltages")
    if any(load_current < 0 for load_current in load_list):
        raise LdoUsageError("loads are DC load currents in A and must be >= 0")
    if roles.get("bias") and ibias <= 0:
        raise LdoUsageError("a bias port needs ibias > 0")
    if workdir is None:
        from mg.output_paths import new_run_directory

        workdir = str(new_run_directory("measurements", "ldo"))
    grid = ldo_grid(corner_list, supply_list, temp_list, load_list)
    vdd_p, vss_p, vout, vref_p = roles["vdd"], roles["vss"], roles["vout"], roles["vref"]
    nominal_vdd = min(supply_list, key=lambda v: abs(v - nom_v))
    nominal_t = min(temp_list, key=lambda t: abs(t - 27.0))
    lmin, lmax = load_list[0], load_list[-1]
    warnings: List[str] = []

    def tb(corner, temp, vdd, wd, load=None, extra=(), netlist_text=None, load_expr=None):
        sup = {vdd_p: vdd, vss_p: 0.0, vref_p: float(vref)}
        # Connect feedback at the loaded pad. Track VDD under alter and ramp.
        extra = list(extra)
        if roles.get("sense"):
            extra.append(f"VmbgKelvin {roles['sense']} {vout} 0")
        if roles.get("vbias"):
            sup[roles["vbias"]] = max(0.0, vdd - vbias_drop)
        if roles.get("enable"):
            sup[roles["enable"]] = vdd if enable_v is None else float(enable_v)
        isrc = {vout: load_expr if load_expr is not None else -(load_list[0] if load is None else load)}
        if roles.get("bias"):
            isrc[roles["bias"]] = float(ibias)
        return Testbench(
            netlist_text or netlist,
            cell,
            pdk=prof.name,
            corner=corner,
            supplies=sup,
            isources=isrc,
            loads={vout: cl} if cl else {},
            probes=[vout],
            workdir=wd,
            timeout=timeout,
            temp=temp,
            extra_lines=list(PRECISION) + list(extra),
        )

    samples = _ldo_dc_grid(
        tb,
        corner_list=corner_list,
        temp_list=temp_list,
        supply_list=supply_list,
        load_list=load_list,
        roles=roles,
        enable_v=enable_v,
        vbias_drop=vbias_drop,
        vdd_p=vdd_p,
        vout=vout,
        workdir=workdir,
        warnings=warnings,
    )
    supply_source = tb(corner_list[0], temp_list[0], supply_list[0], workdir)._source_name(vdd_p)
    valid, unconfirmed, recovered = _confirm_ldo_samples(
        tb,
        samples,
        vdd_p=vdd_p,
        vout=vout,
        supply_source=supply_source,
        workdir=workdir,
        confirm_op=confirm_op,
        workers=workers,
        ramp_fallback=ramp_fallback,
        warnings=warnings,
    )

    # 3. rows and aggregates (per corner and overall)
    rows = _rows(valid, lmin)
    nominal_corner = prof.default_corner if prof.default_corner in corner_list else corner_list[0]
    nominal = _find_sample(valid, nominal_corner, nominal_vdd, nominal_t, lmin)

    # 4. dynamic analyses: loop gain and load step at the dynamic conditions
    dyn: Dict[str, List[Dict[str, Any]]] = {"loop": [], "step": []}
    dgrid = [
        (c, t_, v)
        for c in corner_list
        for t_ in temp_list
        for v in supply_list
        if dynamic == "all" or (v == nominal_vdd and t_ == nominal_t)
    ]
    enabled = dynamic != "none"
    brk_netlist = brk = None
    if enabled and loop:
        brk_netlist, brk = _select_loop_break(netlist, cell, roles, sub_ports, loop_break, warnings)

    def record(kind, names, results):
        for result in results:
            dyn[kind].append(result)
            cond = {k: result[k] for k in ("corner", "vdd", "temp", "load_a")}
            for name in names:
                if result.get(name) is not None:
                    rows.setdefault(name, []).append({"value": result[name], "conditions": cond})

    pulse = dict(td=20e-6, tr=step_tr, pw=step_window, tf=step_tr)
    for corner, temp, vdd in dgrid if enabled else ():
        wd = os.path.join(workdir, f"dyn_{corner}_T{temp:g}_V{vdd:g}")
        cond = {"corner": corner, "vdd": vdd, "temp": temp}
        ref = _find_sample(valid, corner, vdd, temp, lmin)
        nodeset = [f".nodeset v({vout})={ref['vout_v']!r}"] if ref else []
        if brk:
            bench = tb(corner, temp, vdd, wd, netlist_text=brk_netlist, extra=nodeset)
            record(
                "loop",
                ("loop_gain_db", "ugf_hz", "pm_deg"),
                _measure_loop_gain(
                    bench,
                    brk,
                    cond,
                    valid,
                    load_list,
                    vout,
                    fstart,
                    fstop,
                    os.path.join(wd, "loop"),
                    warnings,
                ),
            )
        if step and lmax > lmin:
            period = 2 * (pulse["td"] + step_tr + step_window + step_tr + step_window)
            expr = (
                f"PULSE({_num(-lmin)} {_num(-lmax)} {pulse['td']:g} {step_tr:g} {step_tr:g} "
                f"{step_window:g} {period:g})"
            )
            bench = tb(corner, temp, vdd, os.path.join(wd, "step"), load_expr=expr, extra=nodeset)
            result = _measure_load_step(
                bench, pulse, {**cond, "load_a": [lmin, lmax]}, ref, vout, settle_tol, warnings
            )
            record("step", ("undershoot_mv", "overshoot_mv", "settle_us"), [result] if result else [])

    dynamic_status = _ldo_dynamic_status(dyn, dgrid, load_list, dynamic, loop, step, lmin, lmax)
    metrics, worst = ldo_aggregate(rows, nominal)
    per_corner: Dict[str, Dict[str, Any]] = {}
    for c in corner_list:
        crow = {k: [r_ for r_ in v if r_["conditions"].get("corner") == c] for k, v in rows.items()}
        cnom = _find_sample(valid, c, nominal_vdd, nominal_t, lmin)
        per_corner[c] = ldo_aggregate(crow, cnom)[0]
    n_unc = len(unconfirmed)
    if n_unc:
        metrics["op_confirmed"] = False
    elif confirm_op and valid and all(s["op_confirmed"] is True and not s.get("recovered") for s in valid):
        metrics["op_confirmed"] = True
    if recovered:
        metrics["op_confirmed"] = False  # plain op did not confirm every counted point
        metrics["op_recovered"] = len(recovered)
    return {
        "metrics": metrics,
        "worst": worst,
        "rows": rows,
        "samples": samples,
        "unconfirmed": unconfirmed,
        "recovered": recovered,
        "dynamic_status": dynamic_status,
        "per_corner": per_corner,
        "dynamic": dyn,
        "corners": corner_list,
        "warnings": warnings,
        "conditions": {
            "pdk": prof.name,
            "cell": cell,
            "ports": roles,
            "vref": float(vref),
            "supplies": supply_list,
            "temps": temp_list,
            "loads_a": load_list,
            "corners": corner_list,
            "grid_size": len(grid),
            "n_samples": len(samples),
            "n_counted": len(valid),
            "n_confirmed": sum(1 for s in valid if s["op_confirmed"] is True and not s.get("recovered")),
            "n_recovered": len(recovered),
            "n_unverified": sum(1 for s in valid if s["op_confirmed"] is None),
            "cl": cl,
            "dynamic": dynamic,
            "loop_break": brk,
            "vbias_drop": vbias_drop,
        },
    }
