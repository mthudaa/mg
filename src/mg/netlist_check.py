"""Static netlist checks — everything that can be wrong before any tool runs.

An agent that writes a netlist gets its first feedback here, in well under a
second and without ngspice, Magic or gLayout. Every finding has a stable
``code``, a severity and, where there is one, the fix:

    UNKNOWN_MODEL        model is not in the PDK catalogue
    LAYOUT_UNSUPPORTED   model simulates but the layout engine cannot draw it
    TERMINAL_COUNT       wrong number of nodes for the model
    SIZE_RANGE           W or L outside the profile limits
    UNIT_MISSING         gf180 W/L written without a unit (W=2 means 2 m)
    UNIT_SUFFIX          sky130 W/L written with 'u' (sky130 is unitless um)
    BODY_TIE             PMOS body not on the supply / NMOS body not on ground
    INSTANCE_PREFIX      MOSFET named M1 instead of XM1
    MULTIPLIER           m=N on a MOSFET; nf=N matches and packs better
    BJT_NOT_SUBCKT       gf180 BJTs are subcircuits: write XQ1 c b e <model>
    FLOATING_NET         an internal net touches only one device terminal (error)
    FLOATING_GATE        internal MOS gates have no conductive bias connection
    NO_SUBCKT / MULTIPLE_SUBCKT / NESTED_INSTANCE / PARAM_UNSUPPORTED
    MIM_MIXED_STACKS     M2/M3 and M4/M5 MIM in one netlist (layout blocking)
    MIM_MIXED_DENSITY    different M2/M3 MIM models in one netlist (layout blocking)
    MIM_SIZE             M2/M3 MIM plate outside 5..100 um (layout blocking)
    ABOVE_TESTED_CEILING more nets or higher net degree than the regression covers
"""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from mg.spice_parser import _logical_lines, _instance_fields, _bjt_multiplicity_error
from mg.mos_rules import dimension_issue, positive_integer

_SI = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}
_VAL = re.compile(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|[tgkmunpf])?$", re.I)


def _length_um(text: str, unitless_um: bool) -> Tuple[Optional[float], bool]:
    """(value in um, had a unit suffix)."""
    m = _VAL.match(text.strip())
    if not m:
        return None, False
    v = float(m.group(1))
    suf = (m.group(2) or "").lower()
    if not suf:
        return (v if unitless_um else v * 1e6), False
    return v * _SI[suf] * 1e6, True


def _params(tokens: List[str]) -> Dict[str, str]:
    out = {}
    for t in tokens:
        if "=" in t:
            k, _, v = t.partition("=")
            out[k.strip().lower()] = v.strip()
    return out


def _passive_candidates(devices, unitless):
    """Report equal physical units for review without inferring ratio intent."""
    groups = defaultdict(list)
    for d in devices:
        if not d["layout"] or d["kind"] not in ("cap", "res"):
            continue
        params = d["params"]
        prefix = "c" if d["kind"] == "cap" else "r"
        dims = tuple(
            _length_um(params.get(prefix + "_" + key, params.get(key[0], "")), unitless)[0]
            for key in ("width", "length")
        )
        if all(v is not None and 0 < v < float("inf") for v in dims):
            groups[(d["kind"], d["model"].lower(), *dims)].append(d["name"])
    return [
        dict(
            kind=kind,
            model=model,
            devices=names,
            width_um=w,
            length_um=length_um,
            review=(
                "equal plate routing, fringe environment and perimeter dummies"
                if kind == "cap"
                else "equal contact counts, current orientation, end dummies and spacing"
            ),
        )
        for (kind, model, w, length_um), names in groups.items()
        if len(names) > 1
    ]


def expand_cap_multipliers(text, profile):
    """Lower capacitor m=N to named parallel units before placement and LVS."""
    if not re.search(r"\bm\s*=", text, re.I):
        return text
    lines = _logical_lines(text)
    occupied = {line.split()[0].lower() for line in lines if line}
    # Guard eager string expansion, independent of device count. The demo
    # applies its smaller request budget before this local code is reached.
    expansion_bytes = 64 * 1024 * 1024
    result = []
    changed = False
    for line in lines:
        tokens = line.split()
        if not tokens or tokens[0][0].upper() not in ("X", "C") or not re.search(r"\bm\s*=", line, re.I):
            result.append(line)
            continue
        fields, params = _instance_fields(tokens[1:])
        spec = profile.device(fields[-1]) if fields else None
        if not spec or spec.kind != "cap" or not spec.layout:
            result.append(line)
            continue
        count = params.get("m", "")
        if len(re.findall(r"\bm\s*=", line, re.I)) != 1 or not positive_integer(count):
            raise ValueError(f"{tokens[0]}: expected one positive integer capacitor m")
        # Preserve all other tokens and keep the original name on the first unit.
        rest = line[len(tokens[0]) :]
        rest = re.sub(r"\s+m\s*=\s*[0-9]+(?=\s|$)", "", rest, flags=re.I)
        if re.search(r"\bm\s*=", rest, re.I):
            raise ValueError(f"{tokens[0]}: malformed capacitor multiplier")
        changed = True
        if len(count) > len(str(expansion_bytes)):
            raise ValueError(f"{tokens[0]}: capacitor expansion exceeds 64 MiB")
        expansion_bytes -= (int(count) - 1) * (len((tokens[0] + rest).encode()) + len(count) + 4)
        if expansion_bytes < 0:
            raise ValueError(f"{tokens[0]}: capacitor expansion exceeds 64 MiB")
        for i in range(1, int(count) + 1):
            name = tokens[0] if i == 1 else f"{tokens[0]}__m{i}"
            if i > 1 and name.lower() in occupied:
                raise ValueError(f"{name}: capacitor unit name conflicts with an existing instance")
            occupied.add(name.lower())
            result.append(name + rest)
    return "\n".join(result) + "\n" if changed else text


_SKIP = object()  # an element line that never becomes a device


class _NetlistChecker:
    """One pass over a flat ``.subckt``. Each ``_check_*`` step appends to ``issues``."""

    def __init__(self, profile):
        self.profile = profile
        self.issues: List[Dict[str, Any]] = []
        self.devices: List[Dict[str, Any]] = []
        self.lumped: Dict[str, int] = defaultdict(int)
        self.alias_counts: Dict[str, int] = defaultdict(int)
        self.net_terms: Dict[str, List[str]] = defaultdict(list)
        self.net_roles = defaultdict(list)
        self.net_labels: Dict[str, str] = {}
        self.unitless = "unitless" in (profile.data.get("units", "") or "")
        self.scale_m: Optional[float] = None
        conv = profile.conventions
        self.fingers = conv.get("fingers", "nf")
        self.grounds = {n.upper() for n in conv.get("ground_names", ["VSS", "GND", "0"])}
        self.supplies = {n.upper() for n in conv.get("supply_names", ["VDD"])}

    def add(self, code, msg, sev="error", hint=None, **kw):
        d = {"code": code, "severity": sev, "message": msg}
        if hint:
            d["hint"] = hint
        d.update({k: v for k, v in kw.items() if v is not None})
        self.issues.append(d)

    def read_scale(self, lines):
        """``.option scale=<s>`` makes unitless lengths multiples of s metres.

        Magic extraction writes scale=5n and bare w=164 l=200, which are then
        not unit mistakes.
        """
        for line in lines:
            if line.lower().startswith(".option"):
                for t in line.split()[1:]:
                    k, _, v = t.partition("=")
                    if k.lower() == "scale" and _VAL.match(v.strip()):
                        scale_um, _ = _length_um(v, False)
                        self.scale_m = scale_um / 1e6 if scale_um is not None else None

    def read_body(self, lines):
        in_body = False
        for line in lines:
            low = line.lower()
            if low.startswith((".subckt", ".ends")):
                in_body = low.startswith(".subckt")
            elif low.startswith(".param"):
                self.add(
                    "PARAM_UNSUPPORTED",
                    ".param is not expanded by the layout flow; write literal values",
                    sev="warning",
                )
            elif in_body and not line.startswith("."):
                self.read_element(line)

    def read_element(self, line):
        toks = line.split()
        name = toks[0]
        letter = name[0].upper()
        fields = self._split_fields(name, letter, toks[1:])
        if fields is _SKIP:
            return
        nodes, model, prm = fields
        spec, alias = self._resolve_model(name, letter, model)
        dev = {
            "name": name,
            "model": model,
            "nodes": nodes,
            "kind": spec.kind if spec else None,
            "layout": bool(spec and spec.layout and alias is None),
            "params": prm,
        }
        if alias is not None:
            dev["alias_of"] = alias["device"]
        self.devices.append(dev)
        for i, n in enumerate(nodes):
            term = spec.terminals[i] if spec and i < len(spec.terminals) else f"pin{i + 1}"
            canonical = n.upper()
            self.net_labels.setdefault(canonical, n)
            self.net_terms[canonical].append(f"{name}.{term}")
            self.net_roles[canonical].append((spec.kind if spec else None, term))
        if spec is None:
            self._report_unknown_model(name, letter, model, nodes)
            return
        if not spec.layout and alias is None:
            self.add(
                "LAYOUT_UNSUPPORTED",
                f"{name}: {model} can be simulated but the "
                f"layout engine cannot draw it ({spec.note or 'not supported'})",
                sev="warning",
                device=name,
                hint="layout devices: " + ", ".join(self.profile.models(layout_only=True)),
            )
        self._check_terminal_count(name, model, nodes, spec)
        if spec.kind == "bjt":
            self._check_bjt(name, letter, nodes, prm, spec)
        elif spec.kind in ("nmos", "pmos"):
            if letter == "M" and alias is None:
                self.add(
                    "INSTANCE_PREFIX",
                    f"{name}: write MOSFETs as X{name} (subcircuit instance) for {self.profile.name}",
                    sev="warning",
                    device=name,
                )
            if self._check_mos_counts(name, model, prm):
                self._check_mos_size(name, model, prm, spec)
                self._check_mos_body(name, nodes, spec)

    def _split_fields(self, name, letter, tail):
        """Return (nodes, model, parameters) of one element, or ``_SKIP``."""
        pre = [t for t in tail if "=" not in t]
        prm = _params(tail)
        if letter in ("X", "Q"):
            pre, prm = _instance_fields(tail)
        if letter == "M":
            return pre[:4], (pre[4] if len(pre) > 4 else ""), prm
        model = pre[-1] if pre else ""
        if letter == "Q":
            spec = self.profile.device(model)
            self.add(
                "BJT_NOT_SUBCKT",
                f"{name}: BJTs in {self.profile.name} are subcircuits",
                hint=f"rename to X{name} and keep the node order "
                f"{' '.join(spec.terminals) if spec else 'c b e'}",
                device=name,
            )
        elif letter in ("R", "C") and len(pre) >= 3 and _VAL.match(model):
            # a lumped value (e.g. an extracted parasitic ``C0 a b 0.15f``), not a model
            self.lumped[letter] += 1
            return _SKIP
        elif letter not in ("X", "R", "C"):
            self.add(
                "UNSUPPORTED_ELEMENT",
                f"{name}: element type {letter!r} is not laid out by MG",
                sev="warning",
                device=name,
                hint=(
                    "Use a separately qualified RF macro with substrate and guard-ring "
                    "extraction, Q and self-resonance data."
                    if letter == "L"
                    else "Keep testbench elements outside the layout subcircuit."
                ),
            )
            return _SKIP
        return pre[:-1], model, prm

    def _resolve_model(self, name, letter, model):
        """Return (device spec, alias) from the catalogue.

        Aliases are extraction-form names (e.g. nfet_05v0 from Magic) that the
        PDK simulation library wraps around a catalogue device.
        """
        spec = self.profile.device(model)
        alias = self.profile.model_alias(model) if spec is None else None
        if alias is None:
            return spec, None
        self.alias_counts[model] += 1
        if alias.get("sim") == "subckt" and letter != "X":
            self.add(
                "ALIAS_REQUIRES_SUBCKT",
                f"{name}: {model} is a subcircuit wrapper "
                f"in {self.profile.name}; the instance must start with X",
                hint=f"rename to X{name}",
                device=name,
            )
        return self.profile.device(alias["device"]), alias

    def _report_unknown_model(self, name, letter, model, nodes):
        self.add(
            "UNKNOWN_MODEL",
            f"{name}: model {model!r} is not a {self.profile.name} device",
            hint="known models: " + ", ".join(self.profile.devices),
            device=name,
        )
        if letter == "X" and nodes and model.lower().startswith(("x", "sub")):
            self.add(
                "NESTED_INSTANCE",
                f"{name}: instance of a subcircuit; hierarchy is not flattened",
                device=name,
            )

    def _check_terminal_count(self, name, model, nodes, spec):
        want = spec.terminals
        if len(nodes) == len(want):
            return
        if len(nodes) == len(want) - 1 and want[-1] == "body":
            # a passive written without its bulk: the substrate is implied
            self.add(
                "TERMINAL_COUNT",
                f"{name}: {model} written with {len(nodes)} of its "
                f"{len(want)} terminals; the body is taken as the substrate",
                sev="warning",
                hint=f"write all of: {' '.join(want)} (body on ground)",
                device=name,
            )
        else:
            self.add(
                "TERMINAL_COUNT",
                f"{name}: {model} has {len(want)} terminals ({' '.join(want)}), the line gives {len(nodes)}",
                device=name,
            )

    def _check_bjt(self, name, letter, nodes, prm, spec):
        issue = _bjt_multiplicity_error(prm) if spec.fixed_cell else None
        if issue:
            self.add(
                "BJT_MULTIPLICITY",
                f"{name}: {issue}",
                device=name,
                hint="use literal par=1 and explicit unit BJT instances",
            )
        if letter != "X":
            return
        for term, net in zip(spec.terminals, nodes):
            if term in spec.substrate_terminals and net.upper() not in self.grounds:
                self.add(
                    "SUBSTRATE_TERMINAL",
                    f"{name}: terminal {term} is the substrate and must be on ground, not {net}",
                    device=name,
                )

    def _check_mos_counts(self, name, model, prm):
        """Check gate count and multiplicity. Sizes are not meaningful without them."""
        fingers = self.fingers
        wrong_key = "nf" if fingers == "ng" else "ng"
        if wrong_key in prm or not positive_integer(prm.get(fingers, "1")):
            self.add(
                "FINGER_COUNT",
                f"{name}: {model} requires a positive integer {fingers} for the gate count",
                device=name,
                hint=f"use {fingers}=1 or a larger integer",
            )
            return False
        if not positive_integer(prm.get("m", "1")):
            self.add("MOS_MULTIPLICITY", f"{name}: m must be a positive integer", device=name)
            return False
        return True

    def _check_mos_size(self, name, model, prm, spec):
        fingers = self.fingers
        for key, lo, hi in (("w", spec.w_min_um, spec.w_max_um), ("l", spec.l_min_um, spec.l_max_um)):
            val = self._size_um(name, key, prm.get(key))
            if val is None:
                continue
            label = key.upper()
            if key == "w":
                # SPICE W is the total width; the limits are per finger
                val /= float(prm.get(fingers, "1"))
                if prm.get(fingers) not in (None, "1"):
                    label += f"/{fingers}"
            issue = dimension_issue(label, val, lo, hi, self.profile.manufacturing_grid_um)
            if issue:
                code, reason = issue
                self.add(
                    code,
                    f"{name} ({model}): {reason}",
                    device=name,
                    hint=f"check W/{fingers} and L against {self.profile.name} model and grid",
                )
        if prm.get("m") not in (None, "1"):
            self.add(
                "MULTIPLIER",
                f"{name}: m={prm['m']}; prefer {fingers}=N (fingers) for matching and compactness",
                sev="info",
                device=name,
            )

    def _size_um(self, name, key, raw):
        """Read one dimension in microns. None means it was reported and cannot be checked."""
        key = key.upper()
        if raw is None:
            self.add("SIZE_MISSING", f"{name}: no {key}=", device=name)
            return None
        val, had_unit = _length_um(raw, self.unitless)
        if val is None:
            self.add("SIZE_UNPARSED", f"{name}: cannot read {key}={raw}", device=name)
            return None
        if self.unitless:
            if not had_unit:
                return val
            self.add(
                "UNIT_SUFFIX",
                f"{name}: {key}={raw} — {self.profile.name} sizes are unitless microns",
                hint=f"write {key}={raw.rstrip('uU')}",
                device=name,
            )
            return float(_VAL.match(raw).group(1))
        if had_unit:
            return val
        if self.scale_m is not None:
            return float(_VAL.match(raw.strip()).group(1)) * self.scale_m * 1e6
        self.add(
            "UNIT_MISSING",
            f"{name}: {key}={raw} has no unit and means {raw} m",
            hint=f"write {key}={raw}u",
            device=name,
        )
        return None

    def _check_mos_body(self, name, nodes, spec):
        if len(nodes) != 4:
            return
        body = nodes[3].upper()
        if spec.body_net == "ground" and body not in self.grounds:
            self.add(
                "BODY_TIE",
                f"{name}: NMOS body on {nodes[3]}, not ground ({'/'.join(sorted(self.grounds))})",
                sev="warning",
                device=name,
                hint="Independent NMOS bulk needs an isolated P-well and a supported "
                "deep N-well. Check junction bias throughout the operating range.",
            )
        if spec.body_net == "supply" and body not in self.supplies:
            self.add(
                "BODY_TIE",
                f"{name}: PMOS body on {nodes[3]}, not the supply ({'/'.join(sorted(self.supplies))})",
                sev="warning",
                device=name,
                hint="Hybrid routes an independent N-well tap to this terminal. "
                "Check junction bias throughout the operating range.",
            )

    def metrics(self, cell, ports):
        """Netlist metrics plus the optional sections that apply to this circuit."""
        out = _netlist_metrics(cell, ports, self.devices, self.net_terms, self.grounds | self.supplies)
        if any(i["code"] == "UNSUPPORTED_ELEMENT" for i in self.issues):
            out["layout_supported"] = False
        candidates = _passive_candidates(self.devices, self.unitless)
        if candidates:
            out["passive_matching_candidates"] = candidates
        if not any(issue["severity"] == "error" for issue in self.issues):
            from mg.centroid import candidates as centroid_candidates

            matches = centroid_candidates(self.devices, self.grounds, self.supplies, self.unitless)
            if matches:
                out["centroid_candidates"] = matches
        if self.alias_counts:
            out["extracted_model_aliases"] = {
                m: {"device": self.profile.model_alias(m)["device"], "count": c}
                for m, c in sorted(self.alias_counts.items())
            }
        if self.lumped:
            out["lumped_elements"] = dict(sorted(self.lumped.items()))
        return out


def check_netlist(text: str, profile) -> Dict[str, Any]:
    """Run every check. Returns ``{"issues": [...], "metrics": {...}, "devices": [...]}``."""
    check = _NetlistChecker(profile)
    try:
        text = expand_cap_multipliers(text, profile)
    except ValueError as exc:
        check.add("CAP_MULTIPLIER", str(exc))
    lines = _logical_lines(text)
    subckts = [line for line in lines if line.lower().startswith(".subckt")]
    if not subckts:
        check.add(
            "NO_SUBCKT",
            "no .subckt definition",
            hint="wrap the circuit in .subckt <name> <ports...> ... .ends",
        )
        return {"issues": check.issues, "metrics": {}, "devices": []}
    if len(subckts) > 1:
        check.add(
            "MULTIPLE_SUBCKT",
            f"{len(subckts)} .subckt blocks; MG lays out one "
            "flat subcircuit (nested .subckt are parsed but not flattened)",
            hint="flatten the hierarchy into one .subckt",
        )
    head = subckts[0].split()
    cell = head[1] if len(head) > 1 else "?"
    ports = [p for p in head[2:] if "=" not in p]
    check.read_scale(lines)
    check.read_body(lines)

    _report_model_usage(profile, check.lumped, check.alias_counts, check.add)
    _check_connectivity(ports, check.net_terms, check.net_roles, check.net_labels, check.add)
    _check_passive_layout(profile, check.devices, check.unitless, check.add)
    metrics = check.metrics(cell, ports)
    _check_tested_ceiling(metrics, profile.tested_ceiling, check.add)
    return {"issues": check.issues, "metrics": metrics, "devices": check.devices}


def _report_model_usage(profile, lumped, alias_counts, add):
    """Summarize unsupported lumped components and extracted model aliases."""
    for letter, count in sorted(lumped.items()):
        add(
            "LUMPED_ELEMENT",
            f"{count} lumped {'resistor' if letter == 'R' else 'capacitor'}"
            "(s) written with a value, not a model (extracted parasitics); not checked "
            "as devices and not laid out",
            sev="info",
            count=count,
            hint="lumped parasitics belong to extracted netlists; the layout flow draws model devices only",
        )
    for model, count in sorted(alias_counts.items()):
        entry = profile.model_alias(model)
        target = profile.device(entry["device"])
        limits = (
            "; the catalogue has no W/L limits for it"
            if target is not None
            and all(v is None for v in (target.w_min_um, target.w_max_um, target.l_min_um, target.l_max_um))
            else ""
        )
        add(
            "EXTRACTED_MODEL_ALIAS",
            f"{count} instance(s) of {model}: extraction-form "
            f"name, simulated as a {entry.get('sim', 'wrapper')} around "
            f"{entry['device']} in {profile.name}; terminals and kind checked against "
            f"{entry['device']}{limits}",
            sev="info",
            model=model,
            count=count,
            hint=entry.get("note") or "extracted netlists only; not a layout device",
        )


def _check_connectivity(ports, net_terms, net_roles, net_labels, add):
    """Identify unconnected ports, single-ended nets and missing gate bias paths."""
    port_set = {p.upper() for p in ports}
    for net, terms in net_terms.items():
        if net.upper() in port_set or net == "0":
            continue
        if len(terms) == 1:
            add(
                "FLOATING_NET",
                f"net {net_labels[net]} touches only {terms[0]}",
                net=net_labels[net],
                hint="connect this terminal or expose its required external input as a subcircuit port",
            )
        elif any(kind in ("nmos", "pmos") and terminal == "g" for kind, terminal in net_roles[net]):
            insulated = all(
                (kind in ("nmos", "pmos") and terminal == "g") or kind == "cap"
                for kind, terminal in net_roles[net]
            )
            if insulated:
                add(
                    "FLOATING_GATE",
                    f"internal net {net_labels[net]} connects only gates/capacitors and has no DC bias path",
                    net=net_labels[net],
                    hint="provide a conductive bias path or expose the control as a driven top-level port",
                )
    for p in ports:
        if p.upper() not in net_terms:
            add("UNUSED_PORT", f"port {p} connects to nothing", sev="warning", net=p)


def _check_passive_layout(profile, devices, unitless, add):
    """Apply the selected process limits to resistor and MIM plate dimensions."""
    if profile.name == "sky130A":
        from mg.sky_resistor import STOCK_MIN_UM

        banks = defaultdict(list)
        for d in devices:
            if d["layout"] and d["model"].lower().startswith("sky130_fd_pr__res_xhigh_po_"):
                length, _ = _length_um(d["params"].get("l", ""), unitless)
                if length is not None and 0 < length < STOCK_MIN_UM - 1e-9:
                    banks[d["model"], tuple(d["nodes"]), length].append(d["name"])
        for (_, _, length), group in banks.items():
            if length >= 0.50 - 1e-9:
                add(
                    "SKY_POLY_STOCK_LENGTH",
                    f"{group[0]} ({len(group)} parallel units): L={length:g} um leaves "
                    f"{length - 0.16:g} um of body, below the installed Magic 0.35 um rule.",
                    sev="warning", device=group[0],
                    hint="Review P+ poly.1a. Use L >= 0.51 um and recharacterize. For large 5p73 banks "
                         "try netlist check --resistor-alternative.",
                )
                continue
            add(
                "SKY_POLY_LENGTH",
                f"{group[0]} and its bank ({len(group)} units) are shorter than the PDK minimum: L={length:g} um",
                sev="warning",
                device=group[0],
                hint="Use L >= 0.50 um and recharacterize the revised schematic.",
            )
    # Use the same per-axis dimensions as the GF180 layout primitives.
    if profile.name == "gf180mcuD":
        from mg.passives import RES_MIN_WIDTH, HRES_MIN_WIDTH, CAP_MIN_SIZE, mim_model_stack

        for d in devices:
            if not d["layout"]:
                continue
            model = d["model"].lower()
            dims = {}
            if model in ("ppolyf_u", "ppolyf_u_1k"):
                dims["r_width"] = HRES_MIN_WIDTH if model == "ppolyf_u_1k" else RES_MIN_WIDTH
            elif d["kind"] == "cap" and mim_model_stack(model) == "m4m5":
                dims = {"c_width": CAP_MIN_SIZE, "c_length": CAP_MIN_SIZE}
            for param, minimum in dims.items():
                raw = d["params"].get(param, d["params"].get("w" if param.endswith("width") else "l"))
                if raw is None:
                    continue
                value, _ = _length_um(raw, unitless)
                if value is not None and value < minimum - 1e-9:
                    add(
                        "SIZE_RANGE",
                        f"{d['name']}: {param}={value:g}um is below the {model} minimum {minimum:g}um",
                        device=d["name"],
                        sev="error",
                    )

    # MIM capacitors: the stack decides which deck configuration can sign the
    # layout off, so a mix cannot be laid out and verified honestly.
    caps = [d for d in devices if d["kind"] == "cap" and d["layout"]]
    if caps and not profile.is_ihp:
        from mg import mim_m2m3
        from mg.passives import mim_model_stack, A_MIM8B_MAX_AREA, CAP_MIN_SIZE

        for code, msg in mim_m2m3.preflight_issues([d["model"] for d in caps]):
            add(code, msg, sev="warning")
        for d in caps:
            if mim_model_stack(d["model"]) != "m2m3":
                continue
            sizes = []
            for key in ("c_width", "c_length", "w", "l"):
                if key in d["params"]:
                    val, _ = _length_um(d["params"][key], unitless)
                    if val is not None:
                        sizes.append(val)
            if sizes and max(sizes) < CAP_MIN_SIZE - 1e-9:
                add(
                    "MIM_SIZE",
                    f"{d['name']}: MIM top plate {max(sizes):g}um is below the "
                    f"MIM.8a minimum ({CAP_MIN_SIZE:g}um edge, 25um^2)",
                    sev="warning",
                    device=d["name"],
                )
            if sizes and max(sizes) ** 2 > A_MIM8B_MAX_AREA + 1e-9:
                add(
                    "MIM_SIZE",
                    f"{d['name']}: MIM top plate {max(sizes):g}x{max(sizes):g}um "
                    f"exceeds the MIM.8b maximum {A_MIM8B_MAX_AREA:g}um^2",
                    sev="warning",
                    device=d["name"],
                    hint="use several capacitors in parallel",
                )


def _netlist_metrics(cell, ports, devices, net_terms, rails):
    """Measure connectivity on the same normalized nets used by validation."""
    mos = [d for d in devices if d["kind"] in ("nmos", "pmos")]
    degree = {n: len(t) for n, t in net_terms.items()}
    sig_deg = [d for n, d in degree.items() if n.upper() not in rails]
    kinds = defaultdict(int)
    for d in devices:
        kinds[d["kind"] or "unknown"] += 1
    return {
        "cell": cell,
        "ports": ports,
        "devices": len(devices),
        "by_kind": dict(kinds),
        "mos": len(mos),
        "nets": len(net_terms),
        "max_net_degree": max(degree.values()) if degree else 0,
        "max_signal_net_degree": max(sig_deg) if sig_deg else 0,
        "layout_supported": all(d["layout"] for d in devices) and bool(devices),
    }


def _check_tested_ceiling(metrics, ceil, add):
    """Warn about untested complexity without rejecting an otherwise legal circuit."""
    over = []
    if ceil:
        if metrics['nets'] > ceil.get("nets", 1e9):
            over.append(f"{metrics['nets']} nets > {ceil['nets']}")
        if metrics["max_net_degree"] > ceil.get("max_net_degree", 1e9):
            over.append(f"max net degree {metrics['max_net_degree']} > {ceil['max_net_degree']}")
    if over:
        add(
            "ABOVE_TESTED_CEILING",
            "beyond what the layout regression covers: " + "; ".join(over),
            sev="warning",
            hint="layout may still succeed; if routing fails, use placement hints or split the block",
        )


# Codes that check_netlist reports as warnings for simulation, but that the
# layout engine cannot honour: they are errors in the layout preflight.
_LAYOUT_BLOCKING = {
    "PARAM_UNSUPPORTED",
    "LAYOUT_UNSUPPORTED",
    "UNSUPPORTED_ELEMENT",
    "MIM_MIXED_STACKS",
    "MIM_MIXED_DENSITY",
    "MIM_SIZE",
    "EXTRACTED_MODEL_ALIAS",
    "LUMPED_ELEMENT",
}
_DEFAULT_HINTS = {
    "PARAM_UNSUPPORTED": "write literal values; .param and params: are not expanded by the layout flow",
    "PARAM_UNRESOLVED": "replace the expression with a literal value (e.g. nf=4, W=2u); .param is not expanded",
    "LAYOUT_UNSUPPORTED": "use a layout-capable device or remove it from the layout netlist",
    "UNSUPPORTED_ELEMENT": "the layout engine builds only MOSFETs, BJTs (as subcircuits), resistors and capacitors; remove sources and other elements",
    "MULTIPLE_SUBCKT": "flatten the hierarchy into one .subckt",
    "NESTED_INSTANCE": "flatten the hierarchy into one .subckt",
    "TERMINAL_COUNT": "give the device the number of nodes its model requires",
    "SIZE_RANGE": "keep W per finger and L within the profile limits",
    "SIZE_MISSING": "add W= and L= with explicit units",
    "SIZE_UNPARSED": "write W and L as a number with an optional unit suffix",
    "SUBSTRATE_TERMINAL": "tie the substrate terminal to ground",
    "MIM_MIXED_STACKS": "use only Metal2/Metal3 (cap_mim_*_m2m3_*) or only Metal4/Metal5 (cap_mim_*_m4m5_*) MIM capacitors in one layout",
    "MIM_MIXED_DENSITY": "use one cap_mim_*_m2m3_noshield model per layout",
    "MIM_SIZE": "keep the MIM top plate between 5um and 100um on a side",
    "LUMPED_ELEMENT": "remove lumped R/C values from the layout netlist; use model devices",
    "EXTRACTED_MODEL_ALIAS": "extraction-form models are simulation-only; lay out the catalogue device instead",
    "NO_SUBCKT": "wrap the circuit in .subckt <name> <ports...> ... .ends",
}


def validate_layout_netlist(text: str, profile) -> Dict[str, Any]:
    """Layout preflight: reject, before any device is generated, what the layout engine cannot preserve.

    Runs ``check_netlist`` on a normalised copy of ``text`` (spaces around ``=``
    removed), promotes layout-blocking findings to errors, and adds checks for
    unresolved device parameters and parameterised headers. Simulation-only
    findings stay warnings. Raises ``ValueError`` whose message contains every
    error code; otherwise returns the same shape as ``check_netlist``.
    """
    norm = re.sub(r"\s*=\s*", "=", text)
    result = check_netlist(norm, profile)
    issues = result["issues"]

    extra: List[Dict[str, Any]] = []
    lines = _logical_lines(norm)
    subckts = [line_text for line_text in lines if line_text.lower().startswith(".subckt")]
    if subckts:
        head = subckts[0].split()
        if any(t.lower().startswith("params") or "=" in t for t in head[2:]):
            extra.append(
                {
                    "code": "PARAM_UNSUPPORTED",
                    "severity": "error",
                    "message": "subckt header declares parameters (params:); "
                    "the layout flow does not expand them",
                }
            )
    for dev in result["devices"]:
        for key, value in dev["params"].items():
            if not _VAL.match(value.strip()):
                extra.append(
                    {
                        "code": "PARAM_UNRESOLVED",
                        "severity": "error",
                        "device": dev["name"],
                        "message": f"{dev['name']}: {key}={value} is not a literal value",
                    }
                )

    for issue in issues:
        if issue["code"] in _LAYOUT_BLOCKING:
            issue["severity"] = "error"
    issues.extend(extra)
    for issue in issues:
        if issue["severity"] == "error" and "hint" not in issue:
            issue["hint"] = _DEFAULT_HINTS.get(issue["code"], "fix this netlist line before layout")

    errors = [i for i in issues if i["severity"] == "error"]
    if errors:
        detail = "; ".join(f"{i['code']}: {i['message']} (hint: {i['hint']})" for i in errors)
        raise ValueError(f"layout preflight rejected the netlist ({len(errors)} error(s)): {detail}")
    return result
