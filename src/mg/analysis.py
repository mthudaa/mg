"""High-level SPICE analyses: operating point, DC, AC, transient, Monte Carlo, FFT.

``mg.simulation`` is the transport layer — it hands a deck to ngspice and gives
back files. This module is the part a person (or an agent) actually wants to
call: describe the circuit's supplies, stimulus and probes, pick an analysis,
and get structured numbers back.

    from mg.analysis import Testbench

    tb = Testbench(netlist, cell="ota_5t",
                   supplies={"vdd": 3.3, "vss": 0.0},
                   sources={"inp": 1.65, "inm": 1.65, "vb": 0.8},
                   probes=["out"])

    tb.op()                          # operating point
    tb.dc("inp", 0, 3.3, 0.01)       # DC sweep
    tb.ac(1, 1e9, points=50)         # AC sweep
    tb.tran("1n", "1u")              # transient
    tb.monte_carlo("op", runs=50)    # mismatch spread

Two things this module handles that are easy to get wrong by hand:

* GF180 models need ``design.ngspice`` included BEFORE the model library, or
  ngspice fails with an unhelpful "Formula() error".
* ngspice frequently exits non-zero even when the analysis succeeded, so a
  result is judged by whether it produced data, never by the exit code.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from mg.simulation import run_spice

__all__ = ["Testbench", "SimResult", "MonteCarloResult", "fft", "compare_op_ramp"]

# -- operating-point confirmation ------------------------------------------
# ngspice's plain `op` can return a false DC point on an extracted netlist (a
# VDD ramp of the same netlist settles elsewhere), so an operating point is
# confirmed against a supply-ramp transient: every supply is ramped from 0
# over RAMP_TIME, then held until RAMP_STOP; the mean of the last
# RAMP_SETTLE_FRACTION of the window is the ramp point.
RAMP_TIME = 20e-6
RAMP_STOP = 200e-6
RAMP_POINTS = 1000
RAMP_SETTLE_FRACTION = 0.10
# op and ramp agree when |op - ramp| <= abs + rel * max(|op|, |ramp|); sim.run
# compares the requested probes and every supply source current i(Vsupply<k>).
OP_RTOL = 0.02
OP_VABS = 5e-3  # volts
OP_IABS = 1e-9  # amps (probes i(...) and @device[...])
# the ramp has settled when the last window moves <= abs + rel * |mean|.
SETTLE_RTOL = 5e-3
SETTLE_VABS = 1e-3  # volts
SETTLE_IABS = 1e-9  # amps


# ── results ────────────────────────────────────────────────────────────


@dataclass
class SimResult:
    """One analysis run, parsed into columns."""

    analysis: str
    x_name: str = ""
    x: List[float] = field(default_factory=list)
    signals: Dict[str, List[float]] = field(default_factory=dict)
    scalars: Dict[str, float] = field(default_factory=dict)
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""
    workdir: str = ""
    deck: str = ""

    @property
    def ok(self) -> bool:
        """True when the run produced data.

        Deliberately not `returncode == 0`: ngspice exits non-zero after a
        `.control` block even on success, so the exit code says nothing.
        """
        return bool(self.scalars) or any(len(v) for v in self.signals.values())

    def get(self, name: str) -> List[float]:
        """Column for a probe, tolerant about v(out) vs out."""
        for key in (name, f"v({name})", name.strip("v()"), name.lower(), f"v({name.lower()})"):
            if key in self.signals:
                return self.signals[key]
        raise KeyError(f"{name!r} not in {sorted(self.signals)}")

    def value(self, name: str) -> float:
        """Single number for an operating point or a measured quantity."""
        for key in (name, f"v({name})", name.lower(), f"v({name.lower()})"):
            if key in self.scalars:
                return self.scalars[key]
        col = self.get(name)
        if len(col) == 1:
            return col[0]
        raise KeyError(f"{name!r} is not a scalar; it has {len(col)} points")

    def min(self, name):
        return min(self.get(name))

    def max(self, name):
        return max(self.get(name))

    def peak_to_peak(self, name) -> float:
        c = self.get(name)
        return max(c) - min(c)

    def cross(self, name: str, level: float, edge: str = "either") -> Optional[float]:
        """First x where the signal crosses `level`, linearly interpolated."""
        y = self.get(name)
        for i in range(1, len(y)):
            a, b = y[i - 1], y[i]
            if (a < level <= b and edge in ("either", "rise")) or (
                a > level >= b and edge in ("either", "fall")
            ):
                if b == a:
                    return self.x[i]
                t = (level - a) / (b - a)
                return self.x[i - 1] + t * (self.x[i] - self.x[i - 1])
        return None

    def gain_db(self, name: str) -> List[float]:
        """20*log10|signal| — for an AC sweep."""
        return [20 * math.log10(abs(v)) if v else -300.0 for v in self.get(name)]

    def bandwidth_3db(self, name: str) -> Optional[float]:
        """Frequency where the response falls 3 dB below its low-frequency value."""
        if self.analysis != "ac":
            return None
        db = self.gain_db(name)
        if not db:
            return None
        target = db[0] - 3.0
        for i in range(1, len(db)):
            if db[i] <= target:
                a, b = db[i - 1], db[i]
                t = 0.0 if b == a else (target - a) / (b - a)
                return self.x[i - 1] + t * (self.x[i] - self.x[i - 1])
        return None

    def summary(self) -> str:
        head = f"{self.analysis} | {'ok' if self.ok else 'NO DATA'}"
        if self.scalars:
            head += " | " + ", ".join(f"{k}={v:.6g}" for k, v in list(self.scalars.items())[:6])
        if self.signals:
            head += f" | {len(self.signals)} signal(s) x {len(self.x)} points"
        return head


@dataclass
class MonteCarloResult:
    """A set of runs plus the spread of each measured quantity."""

    runs: List[SimResult] = field(default_factory=list)
    measure: str = ""

    def values(self, name: str) -> List[float]:
        out = []
        for r in self.runs:
            try:
                out.append(r.value(name))
            except KeyError:
                continue
        return out

    def stats(self, name: str) -> Dict[str, float]:
        v = self.values(name)
        if not v:
            return {"n": 0}
        n = len(v)
        mean = sum(v) / n
        var = sum((x - mean) ** 2 for x in v) / (n - 1) if n > 1 else 0.0
        sd = math.sqrt(var)
        return {
            "n": n,
            "mean": mean,
            "sigma": sd,
            "min": min(v),
            "max": max(v),
            "sigma_over_mean": (sd / abs(mean)) if mean else float("nan"),
        }

    def summary(self, name: str) -> str:
        s = self.stats(name)
        if not s.get("n"):
            return f"{name}: no data"
        return (
            f"{name}: n={s['n']} mean={s['mean']:.6g} sigma={s['sigma']:.3g} "
            f"({100 * s['sigma_over_mean']:.2f}%) range=[{s['min']:.6g}, {s['max']:.6g}]"
        )


# ── FFT ────────────────────────────────────────────────────────────────


def fft(
    result: SimResult, signal: str, *, window: str = "hann", drop_dc: bool = True
) -> Tuple[List[float], List[float]]:
    """Single-sided amplitude spectrum of a transient signal.

    Returns (frequencies_hz, magnitudes). The transient is resampled onto a
    uniform grid first, because ngspice uses adaptive time steps and an FFT of
    unevenly spaced samples is meaningless.
    """
    if result.analysis != "tran":
        raise ValueError(f"fft needs a transient result, got {result.analysis!r}")
    import numpy as np

    t = np.asarray(result.x, dtype=float)
    y = np.asarray(result.get(signal), dtype=float)
    if t.size < 4:
        raise ValueError("not enough transient points for an FFT")

    n = int(2 ** math.floor(math.log2(t.size)))  # power of two
    tu = np.linspace(t[0], t[-1], n)
    yu = np.interp(tu, t, y)
    dt = float(tu[1] - tu[0])

    if window == "hann":
        w = np.hanning(n)
    elif window in (None, "none", "rect"):
        w = np.ones(n)
    else:
        raise ValueError(f"unknown window {window!r}")
    coherent_gain = w.mean()

    spec = np.fft.rfft((yu - yu.mean()) * w)
    mag = np.abs(spec) / (n * coherent_gain) * 2.0
    freq = np.fft.rfftfreq(n, dt)
    if drop_dc:
        freq, mag = freq[1:], mag[1:]
    return freq.tolist(), mag.tolist()


# ── testbench ──────────────────────────────────────────────────────────

_NUM = r"[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?"


def _capacitive_vsubs(text: str) -> bool:
    """Detect Magic's internal capacitor-only VSUBS in a flat PEX deck."""
    if not text.lstrip().startswith("* PEX produced on ") or "vsubs" not in text.lower():
        return False
    from mg.spice_parser import _logical_lines

    caps = subckts = ends = 0
    for line in _logical_lines(text):
        fields = line.lower().split()
        if not fields:
            continue
        if fields[0] == ".subckt":
            subckts += 1
            if "vss" not in fields[2:]:
                return False
        if fields[0] == ".ends":
            ends += 1
        if fields[0] == "r_mbg_vsubs_dc":
            return False
        if "vsubs" in fields:
            if not fields[0].startswith("c") or "vsubs" not in fields[1:3]:
                return False
            caps += 1
    return subckts == ends == 1 and caps > 0


class Testbench:
    """Wraps a subcircuit with supplies, stimulus and probes."""

    def __init__(
        self,
        netlist: str,
        cell: str,
        *,
        ports: Optional[Sequence[str]] = None,
        supplies: Optional[Dict[str, float]] = None,
        sources: Optional[Dict[str, object]] = None,
        probes: Optional[Sequence[str]] = None,
        loads: Optional[Dict[str, str]] = None,
        pdk_root: Optional[str] = None,
        corner: str = "typical",
        workdir: Optional[str] = None,
        timeout: Optional[float] = None,
        pdk: Optional[str] = None,
        temp: Optional[float] = None,
        isources: Optional[Dict[str, object]] = None,
        extra_lines: Sequence[str] = (),
        model_libs: Optional[Sequence[Tuple[str, str]]] = None,
        ngspice_threads: Optional[int] = None,
    ):
        self.netlist = netlist
        self.cell = cell
        self.supplies = dict(supplies or {})
        self.sources = dict(sources or {})
        self.probes = list(probes or [])
        self.loads = dict(loads or {})
        self.corner = corner
        if workdir is None:
            from mg.output_paths import new_run_directory

            workdir = str(new_run_directory("simulation", cell))
        self.workdir = workdir
        if timeout is None:
            from mg.config import tool_timeout

            timeout = tool_timeout("ngspice")
        self.timeout = timeout
        # GF180 gates device mismatch behind sw_stat_mismatch; the typical
        # corner leaves it at zero, so a Monte Carlo run on "typical" produces
        # identical samples. Set by monte_carlo(), not normally by hand.
        self.mismatch = False
        self.seed: Optional[int] = None
        self.ports = list(ports) if ports else self._ports_from_netlist(netlist, cell)

        # Optional extensions, all off by default so an existing call builds
        # exactly the deck it always did:
        #   temp        -> `.temp T`
        #   isources    -> {node: value} injects `value` amps INTO the node from
        #                  ground; {node: (from_node, value)} from another node
        #   extra_lines -> appended verbatim after the stimulus
        #   model_libs  -> [(path, section), ...] replaces the automatic choice
        self.temp = temp
        self.isources = dict(isources or {})
        self.extra_lines = list(extra_lines)
        self.model_libs = list(model_libs) if model_libs else None
        self.ngspice_threads = ngspice_threads

        self.profile = self._profile_for(pdk, netlist)
        self.vsubs_dc_return = self.profile.name == "gf180mcuD" and _capacitive_vsubs(netlist)
        self.corner = self.profile.canonical_corner(corner)
        env_root = os.environ.get("PDKPATH")
        if pdk_root:
            root = pdk_root
        elif env_root and os.path.basename(os.path.normpath(env_root)) == self.profile.name:
            root = env_root
        elif pdk is None and env_root and os.environ.get("PDK", self.profile.name) == self.profile.name:
            root = env_root
        else:
            root = str(self.profile.path())
        self.pdk_root = root
        self.pdk_models = os.path.join(root, self.profile.model_file_rel)
        design_rel = self.profile.design_file_rel
        self.pdk_design = os.path.join(root, design_rel) if design_rel else ""

    @staticmethod
    def _profile_for(pdk, netlist):
        """The PDK profile: explicit, else from the netlist's models, else env."""
        from mg import pdk_profile

        if pdk:
            return pdk_profile.resolve(pdk)
        try:
            return pdk_profile.for_netlist(netlist)
        except pdk_profile.IHPSelectionError:
            raise
        except pdk_profile.ProfileError:
            return pdk_profile.resolve()

    # -- deck construction --
    @staticmethod
    def _ports_from_netlist(netlist: str, cell: str) -> List[str]:
        from mg.spice_parser import _logical_lines

        for line in _logical_lines(netlist):
            parts = line.split()
            if len(parts) > 1 and parts[0].lower() == ".subckt" and parts[1].lower() == cell.lower():
                ports = []
                for part in parts[2:]:
                    if "=" in part or part.lower() == "params:":
                        break
                    ports.append(part)
                return ports
        raise ValueError(f".subckt {cell} not found in the netlist")

    def validate_stimulus(self) -> None:
        """Reject disconnected stimulus and missing control/bias sources.

        This is a structural precondition, independent of PDK files and the
        simulator. Follow local subcircuits and resistors so extracted gate
        wiring has the same requirements as schematic wiring. Outputs with
        drain/source connections and internal dynamic nodes need no source.
        Recheck at deck emission because callers may mutate ``sources``.
        """
        from mg.spice_parser import _logical_lines

        port_set = {str(p).lower() for p in self.ports}
        for label in ("supplies", "sources", "isources", "loads"):
            for node in getattr(self, label):
                if str(node).lower() not in port_set:
                    raise ValueError(
                        f"{label} node {node!r} is not a DUT top-level port; "
                        f"available ports: {', '.join(self.ports)}"
                    )
        for node, value in self.isources.items():
            if isinstance(value, (tuple, list)):
                if len(value) != 2:
                    raise ValueError(f"current source for {node!r} needs (from_node, value)")
                origin = str(value[0]).lower()
                if origin != "0" and origin not in port_set:
                    raise ValueError(
                        f"current source return {value[0]!r} is not a DUT top-level port; "
                        f"available ports: {', '.join(self.ports)}"
                    )

        definitions = {}
        current = None
        for line in _logical_lines(self.netlist):
            parts = line.split()
            if parts[0].lower() == ".subckt":
                current = parts[1].lower()
                definitions[current] = (self._ports_from_netlist(self.netlist, current), [])
            elif parts[0].lower() == ".ends":
                current = None
            elif current is not None and not parts[0].startswith("."):
                definitions[current][1].append(parts)

        parent, controls, conductive = {}, set(), set()
        current_nodes = set()

        def find(node):
            parent.setdefault(node, node)
            if parent[node] != node:
                parent[node] = find(parent[node])
            return parent[node]

        def join(a, b):
            parent[find(a)] = find(b)

        def visit(cell, nodes, path, stack):
            if cell in stack:
                raise ValueError(f"cannot validate stimulus through recursive subcircuit {cell!r}")
            formal, devices = definitions[cell]
            if len(formal) != len(nodes):
                raise ValueError(f"subcircuit {cell!r} expects {len(formal)} ports, got {len(nodes)}")
            mapping = dict(zip((p.lower() for p in formal), nodes))

            def net(name):
                name = name.lower()
                return "0" if name == "0" else mapping.get(name, path + name)

            for parts in devices:
                bare = []
                for token in parts[1:]:
                    if "=" in token or token.lower() == "params:":
                        break
                    bare.append(token)
                kind = parts[0][0].lower()
                model = bare[-1].lower() if bare else ""
                if kind == "x" and model in definitions:
                    visit(model, [net(n) for n in bare[:-1]], path + parts[0].lower() + ".", stack + (cell,))
                elif kind == "m" or (kind == "x" and re.search(r"nfet|pfet|nmos|pmos", model)):
                    if len(bare) < 5:
                        raise ValueError(f"cannot validate MOS terminals of {parts[0]!r}")
                    drain, gate, source, body = (net(n) for n in bare[:4])
                    controls.update((gate, body))
                    conductive.update((drain, source))
                elif kind == "r" or (kind == "x" and re.search(r"polyf|^r[mn]\d", model)):
                    if len(bare) >= 2:
                        join(net(bare[0]), net(bare[1]))
                elif kind == "c" or (kind == "x" and "cap" in model):
                    continue  # capacitance does not establish a gate's DC bias
                elif kind == "v":
                    if len(bare) >= 2:
                        join(net(bare[0]), net(bare[1]))
                elif kind == "i":
                    current_nodes.update(net(n) for n in bare[:2])
                else:
                    # Other active devices can establish a DC operating point.
                    count = 3 if kind == "q" or "pnp" in model or "npn" in model else 2
                    conductive.update(net(n) for n in bare[:count])

        visit(self.cell.lower(), [str(p).lower() for p in self.ports], "xdut.", ())
        driven = {"0"} | {str(p).lower() for p in self.supplies} | {str(p).lower() for p in self.sources}
        injected = current_nodes | {str(p).lower() for p in self.isources}
        for value in self.isources.values():
            if isinstance(value, (tuple, list)):
                injected.add(str(value[0]).lower())
        # Explicit extra-line bias networks remain supported. Resistive paths
        # to a driven node count; a capacitor attached to a gate does not.
        extra = _logical_lines("\n".join(self.extra_lines))
        dac_models = {
            match[1].lower()
            for line in extra
            if (match := re.match(r"\.model\s+(\S+)\s+dac_bridge\b", line, re.I))
        }
        for line in extra:
            # Only the analog output vector of a declared XSPICE DAC is driven.
            if dac_models and (bridge := re.fullmatch(r"A\S+\s+\[[^]]+\]\s+\[([^]]+)\]\s+(\S+)", line, re.I)):
                if bridge[2].lower() in dac_models:
                    driven.update(bridge[1].lower().split())
            parts = line.split()
            if len(parts) >= 4 and parts[0][0].lower() in ("v", "r"):
                join(parts[1].lower(), parts[2].lower())
            elif len(parts) >= 4 and parts[0][0].lower() == "i":
                injected.update(p.lower() for p in parts[1:3])
        control_roots = {find(n) for n in controls}
        conductive_roots = {find(n) for n in conductive}
        driven_roots = {find(n) for n in driven}
        injected_roots = {find(n) for n in injected}
        missing = [
            p
            for p in self.ports
            if find(p.lower()) not in driven_roots
            and (
                (find(p.lower()) in control_roots and find(p.lower()) not in conductive_roots)
                or (p.lower() in {"ibias", "iref", "ib"} and find(p.lower()) not in injected_roots)
            )
        ]
        if missing:
            raise ValueError(
                f"undriven DUT input/bias port(s): {', '.join(missing)}; "
                "provide voltage sources/supplies for gate/body controls or current injection for conductive bias ports"
            )
        port_roots = {find(p.lower()) for p in self.ports}
        floating = sorted(n for n in controls if find(n) not in conductive_roots | driven_roots | port_roots)
        if floating:
            raise ValueError(
                "floating internal MOS control/bias net(s): "
                + ", ".join(floating)
                + "; provide a conductive bias path or expose a driven top-level port"
            )

    def _core(self) -> str:
        """The subcircuit with any .lib line stripped — we add our own."""
        keep = [
            line_text
            for line_text in self.netlist.splitlines()
            if not line_text.strip().lower().startswith((".lib", ".include"))
        ]
        if self.profile.family == "gf180" and not self.mismatch:
            from mg.model_fingers import model_fingers

            keep = [
                model_fingers(line, self.profile)
                if i + 1 == len(keep) or not keep[i + 1].lstrip().startswith("+")
                else line
                for i, line in enumerate(keep)
            ]
        if self.vsubs_dc_return:
            # Give the isolated capacitance reference a DC solution without
            # shorting it to VSS or changing the archived extraction.
            end = next(i for i, line in enumerate(keep) if re.match(r"^\s*\.ends\b", line, re.I))
            keep.insert(end, "R_mbg_vsubs_dc VSUBS VSS 1e12")
        return "\n".join(keep).strip()

    @staticmethod
    def is_ground(node: str) -> bool:
        return node.casefold() in ("0", "gnd")

    def _stimulus(self) -> List[str]:
        self.validate_stimulus()
        lines = []
        for prefix, values in (("Vsupply", self.supplies), ("Vsrc", self.sources)):
            for i, (node, val) in enumerate(values.items()):
                # ngspice aliases GND to node 0. Even a zero-volt source
                # from ground to itself makes the MNA system singular.
                if self.is_ground(node):
                    if float(val) != 0.0:
                        raise ValueError(f"Cannot drive ngspice ground {node} above or below zero")
                    continue
                lines.append(f"{prefix}{i} {node} 0 {val}")
        for node, spec in self.loads.items():
            lines.append(f"C_load_{node} {node} 0 {spec}")
        for i, (node, val) in enumerate(self.isources.items()):
            src, value = val if isinstance(val, (tuple, list)) else ("0", val)
            # ngspice: current flows from n+ through the source to n-, so
            # `I src node` pushes `value` amps into `node`.
            lines.append(f"Iisrc{i} {src} {node} {value}")
        lines.extend(self.extra_lines)
        return lines

    # -- model libraries --
    def device_kinds(self) -> List[str]:
        """Device kinds in the circuit, from the profile's device catalogue."""
        kinds = []
        for line in self._core().splitlines():
            parts = line.split()
            if not parts or parts[0].startswith((".", "*", "+")):
                continue
            if parts[0][0].lower() == "d" and len(parts) >= 4:
                section = self.profile.data.get("ngspice", {}).get("sections", {}).get("diode", {})
                if parts[3].lower() in section.get("models", ()) and "diode" not in kinds:
                    kinds.append("diode")
            for tok in parts[1:]:
                if "=" in tok:
                    break
                spec = self.profile.device(tok)
                kind = (spec.sim if self.profile.is_ihp else spec.kind) if spec else None
                if kind and kind not in kinds:
                    kinds.append(kind)
        return kinds

    def lib_lines(self) -> List[str]:
        """`.lib` lines for this circuit: one section per device kind present.

        A MOS-only circuit gets exactly the single `.lib <models> <corner>`
        line this class always wrote. A bandgap with PNPs and poly resistors
        on gf180 additionally gets `bjt_<corner>` and `res_<corner>` — the
        sections that define those devices, which the MOS corners do not.
        """
        if self.model_libs:
            return [f".lib '{path}' {sec}" for path, sec in self.model_libs]
        if self.profile.is_ihp:
            root = os.path.dirname(self.pdk_models)
            return [
                f".lib '{os.path.join(root, file)}' {section}"
                for file, section in self.profile.model_sections(self.device_kinds(), self.corner)
            ]
        sections = self.profile.lib_sections(self.device_kinds(), self.corner)
        available = self._available_sections()
        if available:
            missing = [sec for sec in sections if sec not in available]
            if missing:
                raise ValueError(
                    f"model library {self.pdk_models} has no section(s) "
                    f"{missing} for corner {self.corner!r}; available: "
                    f"{sorted(available)}"
                )
        return [f".lib '{self.pdk_models}' {sec}" for sec in sections]

    _SECTION_CACHE: Dict[str, List[str]] = {}

    def _available_sections(self) -> List[str]:
        if not os.path.isfile(self.pdk_models):
            return []
        if self.pdk_models not in Testbench._SECTION_CACHE:
            from mg.pdk_profile import scan_lib_sections

            Testbench._SECTION_CACHE[self.pdk_models] = scan_lib_sections(self.pdk_models)
        return Testbench._SECTION_CACHE[self.pdk_models]

    def build_deck(self, analysis_lines: Sequence[str], control: Sequence[str]) -> str:
        """Assemble a complete, runnable ngspice deck."""
        self.validate_stimulus()
        if not os.path.isfile(self.pdk_models):
            raise FileNotFoundError(f"PDK models not found at {self.pdk_models} — set PDK_ROOT/PDKPATH")
        head = []
        if self.pdk_design and os.path.isfile(self.pdk_design):
            # must come before the model library or the models fail to evaluate
            head.append(f".include '{self.pdk_design}'")
        head.extend(self.lib_lines())
        mc = self.profile.data["ngspice"].get("monte_carlo")
        if self.mismatch:
            if mc:
                # sky130: the model files multiply every mismatch term by
                # mc_mm_switch (sw_stat_mismatch is a GF180 switch).
                head.append(f".param {mc['mismatch_param']}=1")
            else:
                head.append(".param sw_stat_mismatch=1")
        if self.seed is not None:
            # ngspice's AGAUSS in a model card ignores `set seed`; only the
            # `.option seed` form makes a run reproducible.
            head.append(f".option seed={self.seed}")
        if self.temp is not None:
            head.append(f".temp {self.temp}")

        inst = f"Xdut {' '.join(self.ports)} {self.cell}"
        body = head + ["", self._core(), ""] + self._stimulus() + [inst, ""]
        body += list(analysis_lines)
        pre = []
        # In a concurrent PVT sweep ngspice's own worker pool can saturate
        # the host. Keep the default for standalone simulations.
        threads = os.environ.get("MG_NGSPICE_THREADS")
        if self.ngspice_threads is not None:
            threads = str(self.ngspice_threads)
        if threads is None and self.profile.is_ihp:
            # Keep small OSDI devices fast when several corners run concurrently.
            threads = "1"
        if threads is not None:
            if not threads.isascii() or not threads.isdecimal() or not 1 <= int(threads) <= 256:
                raise ValueError("MG_NGSPICE_THREADS must be an integer from 1 to 256")
            pre.append(f"set num_threads={int(threads)}")
        body += [".control"] + pre + list(control) + [".endc", ".end", ""]
        return "\n".join(body)

    # -- running --
    def _run(
        self,
        analysis: str,
        deck: str,
        x_name: str,
        probes: Sequence[str],
        workdir: Optional[str] = None,
        datfile: Optional[str] = None,
        complex_data: bool = False,
    ) -> SimResult:
        wd = workdir or self.workdir
        init = self.profile.simulator_init(self.pdk_root)
        if init:
            # ngspice reads .spiceinit from its working directory; sky130
            # needs `set ngbehavior=hsa` or its model library fails to parse.
            os.makedirs(wd, exist_ok=True)
            with open(os.path.join(wd, ".spiceinit"), "w") as f:
                f.write("\n".join(init) + "\n")
        r = run_spice(deck, workdir=wd, timeout=self.timeout, fmt="dat")
        res = SimResult(
            analysis=analysis,
            x_name=x_name,
            returncode=r["returncode"],
            stdout=r.get("stdout", ""),
            stderr=r.get("stderr", ""),
            workdir=r.get("workdir", ""),
            deck=deck,
        )
        _parse_print(res, probes)
        paths = list(r.get("dat_paths") or [])
        # Read the file THIS analysis wrote. Testbenches reuse one workdir, so
        # ac.dat/dc.dat/tran.dat pile up side by side and taking the first
        # path silently returned a previous analysis's data — the transient
        # came back holding the DC sweep, with the output node missing.
        if datfile:
            want = [p for p in paths if os.path.basename(p) == datfile]
            paths = want or ([] if any(os.path.basename(p) in _DAT_NAMES for p in paths) else paths)
        for path in paths:
            _parse_wrdata(res, path, x_name, probes, complex_data)
            break
        return res

    # -- analyses --
    def op(self) -> SimResult:
        """Operating point: one value per probe."""
        probes = self.probes or self.ports
        ctrl = ["op"] + [f"print {_vec(p)}" for p in probes]
        return self._run("op", self.build_deck([], ctrl), "", probes)

    def dc(self, source_node: str, start: float, stop: float, step: float) -> SimResult:
        """Sweep a source and record the probes.

        ``source_node`` is a node driven by ``sources`` or ``supplies`` (a
        supply sweep gives line regulation), a source name, or ``"temp"``
        for a temperature sweep in degrees C.
        """
        vname = self._source_name(source_node)
        # Default to every port, not just the swept source: recording only
        # the stimulus tells you what you already know and leaves the
        # response — the reason for the sweep — out of the result.
        probes = self.probes or self.ports or [source_node]
        ctrl = [f"dc {vname} {start} {stop} {step}", f"wrdata dc.dat {' '.join(_vec(p) for p in probes)}"]
        x_name = "temp" if vname == "temp" else "v_sweep"
        return self._run("dc", self.build_deck([], ctrl), x_name, probes, datfile="dc.dat")

    def _source_name(self, node: str) -> str:
        """The ngspice source driving ``node`` (or ``temp``)."""
        if self.is_ground(node):
            raise ValueError("Cannot sweep ngspice ground")
        if node.lower() == "temp":
            return "temp"
        for prefix, mapping in (("Vsrc", self.sources), ("Vsupply", self.supplies)):
            for i, port in enumerate(mapping):
                if port.lower() == node.lower():
                    return f"{prefix}{i}"
        return node

    def run(
        self,
        control: Sequence[str],
        *,
        analysis: str = "custom",
        x_name: str = "",
        probes: Sequence[str] = (),
        datfile: Optional[str] = None,
        complex_data: bool = False,
        workdir: Optional[str] = None,
    ) -> SimResult:
        """Run arbitrary ngspice control lines against this testbench.

        The public form of what the measurement recipes need: the deck is
        built exactly as for the canned analyses (models, stimulus, DUT), and
        ``print``/``wrdata`` output is parsed into the result.
        """
        return self._run(
            analysis,
            self.build_deck([], control),
            x_name,
            list(probes),
            workdir=workdir,
            datfile=datfile,
            complex_data=complex_data,
        )

    def ac(
        self,
        fstart: float,
        fstop: float,
        points: int = 20,
        variation: str = "dec",
        ac_node: Optional[str] = None,
    ) -> SimResult:
        """AC sweep. The stimulus node is given an AC magnitude of 1."""
        node = ac_node or (list(self.sources)[0] if self.sources else None)
        if node is None:
            raise ValueError("ac() needs a source node to excite")
        probes = self.probes or self.ports or [node]
        deck = self.build_deck(
            [],
            [
                f"ac {variation} {points} {fstart} {fstop}",
                f"wrdata ac.dat {' '.join(_vec(p) for p in probes)}",
            ],
        )
        # Give the chosen source an AC magnitude of 1. The old pattern only
        # matched a single-token value, so a source written "DC 1.2" kept an
        # AC magnitude of zero and the sweep came back all zeros — a silent
        # wrong answer. Match the line, not the value, and refuse to run if
        # the source is not there at all.
        # The excited node may be a supply as well as a source: AC on VDD,
        # read at the output, is the PSRR transfer function.
        vname = self._source_name(node)
        deck, n = re.subn(
            rf"^({re.escape(vname)}\s+{re.escape(node)}\s+0\s+.*)$",
            r"\1 AC 1",
            deck,
            flags=re.MULTILINE | re.IGNORECASE,
        )
        if n != 1:
            raise RuntimeError(
                f"ac(): could not attach an AC magnitude to source "
                f"'{vname}' on node '{node}'. Without it every result is "
                f"zero, so this fails instead of returning one."
            )
        return self._run("ac", deck, "frequency", probes, datfile="ac.dat", complex_data=True)

    def tran(self, step: str, stop: str, start: str = "0") -> SimResult:
        """Transient analysis."""
        probes = self.probes or self.ports
        ctrl = [f"tran {step} {stop} {start}", f"wrdata tran.dat {' '.join(_vec(p) for p in probes)}"]
        return self._run("tran", self.build_deck([], ctrl), "time", probes, datfile="tran.dat")

    def ramp_plan(
        self, probes: Sequence[str], *, stop_s: float = RAMP_STOP
    ) -> Tuple[str, List[str], List[str]]:
        """(deck, ramped, unramped) for the supply-ramp transient.

        Every nonzero supply given as a bare number becomes
        PWL(0 0 RAMP_TIME V) followed by a hold until stop_s; sources and loads are left as they are.
        ``ramped`` and ``unramped`` list supply nodes; a supply is unramped when
        it is nonzero but not a bare number (e.g. a PWL or "DC 1.2" spec): the
        transient then starts from the operating point and proves nothing.
        """
        if not math.isfinite(stop_s) or stop_s < RAMP_STOP:
            raise ValueError("ramp must extend to at least RAMP_STOP")
        ctrl = [
            f"tran {stop_s / RAMP_POINTS:.6g} {stop_s:.6g}",
            f"wrdata tran.dat {' '.join(_vec(p) for p in probes)}",
        ]
        deck = self.build_deck([], ctrl)
        ramped: List[str] = []

        def ramp(m):
            try:
                v = float(m.group(3))
            except ValueError:
                return m.group(0)
            if v == 0.0:
                return m.group(0)
            ramped.append(m.group(2))
            return f"{m.group(1)} {m.group(2)} 0 PWL(0 0 {RAMP_TIME:.6g} {v!r})"

        deck = re.sub(r"^(Vsupply\d+)\s+(\S+)\s+0\s+(\S+)\s*$", ramp, deck, flags=re.MULTILINE)
        unramped = []
        for node, val in self.supplies.items():
            if node in ramped:
                continue
            try:
                if float(val) == 0.0:
                    continue
            except (TypeError, ValueError):
                pass
            unramped.append(node)
        return deck, ramped, unramped

    def ramp_deck(self, probes: Sequence[str]) -> str:
        """The deck of :meth:`ramp_plan`."""
        return self.ramp_plan(probes)[0]

    def confirm_op(
        self, op: Dict[str, float], workdir: Optional[str] = None, *, stop_s: float = RAMP_STOP
    ) -> Dict[str, object]:
        """Confirm operating-point values ``op`` (probe -> value) against a
        supply ramp; see :func:`compare_op_ramp`. ``error`` is set, and
        ``confirmed`` is False, when ngspice produced no ramp data."""
        probes = list(op)
        wd = workdir or os.path.join(self.workdir, "ramp")
        os.makedirs(wd, exist_ok=True)
        deck, ramped, unramped = self.ramp_plan(probes, stop_s=stop_s)
        deck_path = os.path.join(wd, "ramp_input.spice")
        with open(deck_path, "w") as f:
            f.write(deck)
        res = self._run("tran", deck, "time", probes, workdir=wd, datfile="tran.dat")
        if not res.x:
            tail = "\n".join((res.stdout or "").splitlines()[-6:] + (res.stderr or "").splitlines()[-6:])
            return {
                "confirmed": False,
                "settled": False,
                "ramp": {},
                "differences": [],
                "unsettled": [],
                "missing": sorted(op),
                "error": tail or "no ramp data",
                "deck": deck_path,
                "ramped": ramped,
                "unramped": unramped,
                "incomplete": bool(unramped) or not ramped,
            }
        out = compare_op_ramp(op, res)
        if not math.isfinite(res.x[-1]) or res.x[-1] < stop_s * 0.99999:
            out.update(confirmed=False, settled=False, error="truncated ramp transient")
        out["deck"] = deck_path
        out["ramped"], out["unramped"] = ramped, unramped
        # A transient that starts from the operating point itself confirms
        # nothing: with no supply ramped, or a nonzero supply left unramped,
        # the result is incomplete, never confirmed.
        out["incomplete"] = bool(unramped) or not ramped
        if out["incomplete"]:
            out["confirmed"] = False
        return out

    def monte_carlo(
        self,
        analysis: str = "op",
        runs: int = 25,
        corner: str = "statistical",
        mismatch: bool = True,
        **kwargs,
    ) -> MonteCarloResult:
        """Repeat an analysis with fresh device-mismatch draws.

        GF180 expresses mismatch as `delvto = mis_vth * sw_stat_mismatch`, so
        two things are needed for the samples to actually differ: a corner that
        carries the statistical parameters, and sw_stat_mismatch enabled. Just
        re-seeding the typical corner returns the same number every run — the
        mismatch term is multiplied by zero.
        """
        mc = self.profile.data["ngspice"].get("monte_carlo")
        if mc:
            if corner == "statistical":
                corner = mc["corner"]  # sky130 has no statistical corner section
        elif "statistical" not in self.profile.data["ngspice"]["sections"]["mos"]["corners"]:
            # Never run a nominal corner under a Monte Carlo label.
            raise ValueError(
                f"Monte Carlo is NOT AVAILABLE on {self.profile.name}: it has no "
                f"statistical corner section and no mismatch switch in its profile"
            )
        out = MonteCarloResult(measure=analysis)
        fn = {"op": self.op, "dc": self.dc, "ac": self.ac, "tran": self.tran}[analysis]
        base_wd, base_corner, base_mm, base_seed = (self.workdir, self.corner, self.mismatch, self.seed)
        self.corner, self.mismatch = corner, mismatch
        try:
            for i in range(runs):
                self.workdir = os.path.join(base_wd, f"mc{i:03d}")
                self.seed = i + 1
                out.runs.append(fn(**kwargs))
        finally:
            self.workdir, self.corner = base_wd, base_corner
            self.mismatch, self.seed = base_mm, base_seed
        return out


# ── parsing ────────────────────────────────────────────────────────────


def _is_current(probe: str) -> bool:
    p = probe.strip().lower()
    return p.startswith("i(") or p.startswith("@")


def compare_op_ramp(op: Dict[str, float], ramp: SimResult) -> Dict[str, object]:
    """Compare operating-point values with the end state of a supply ramp.

    ``op`` maps probe -> value; ``ramp`` is the transient result holding the
    same probes. Returns ``confirmed`` (every probe agrees), ``settled``
    (the last RAMP_SETTLE_FRACTION of the window is flat), the ``ramp``
    values, the probes that ``differences`` between op and ramp (with both
    values and the tolerance) and the ``unsettled`` probes.
    """
    out: Dict[str, object] = {
        "confirmed": False,
        "settled": True,
        "ramp": {},
        "differences": [],
        "unsettled": [],
        "missing": [],
    }
    if not ramp.x:
        out["settled"] = False
        out["missing"] = sorted(op)
        return out
    t_end = ramp.x[-1]
    t0 = ramp.x[0]
    cut = t_end - RAMP_SETTLE_FRACTION * (t_end - t0)
    for probe, ov in op.items():
        try:
            y = ramp.get(probe)
        except KeyError:
            out["missing"].append(probe)
            continue
        win = [v for t, v in zip(ramp.x, y) if t >= cut]
        if len(y) != len(ramp.x) or len(win) < 2 or not all(map(math.isfinite, win)):
            out["missing"].append(probe)
            continue
        mean = sum(win) / len(win)
        cur = _is_current(probe)
        out["ramp"][probe] = mean
        s_tol = (SETTLE_IABS if cur else SETTLE_VABS) + SETTLE_RTOL * abs(mean)
        if max(win) - min(win) > s_tol:
            out["unsettled"].append(probe)
        tol = (OP_IABS if cur else OP_VABS) + OP_RTOL * max(abs(ov), abs(mean))
        if not (math.isfinite(ov) and abs(ov - mean) <= tol):
            out["differences"].append({"probe": probe, "op": ov, "ramp": mean, "tol": tol})
    out["settled"] = not out["unsettled"] and not out["missing"]
    out["confirmed"] = out["settled"] and not out["differences"]
    return out


def _vec(probe: str) -> str:
    """A node name as an ngspice vector; expressions like i(Vsupply0) pass through."""
    return probe if "(" in probe or probe.startswith("@") else f"v({probe})"


def _parse_print(res: SimResult, probes: Sequence[str]) -> None:
    """Pull `name = value` lines out of ngspice's stdout."""
    for m in re.finditer(rf"^\s*([@\w()\.\[\]#:/+-]+)\s*=\s*({_NUM})\s*$", res.stdout or "", re.MULTILINE):
        res.scalars[m.group(1).lower()] = float(m.group(2))


_DAT_NAMES = {"dc.dat", "ac.dat", "tran.dat"}


def _parse_wrdata(
    res: SimResult, path: str, x_name: str, probes: Sequence[str], complex_data: bool = False
) -> None:
    """Read an ngspice `wrdata` file.

    wrdata repeats the sweep variable before every probe, so the stride
    depends on whether the data is real or complex:

        real (dc/tran)  x y   x y   x y    -> stride 2
        complex (ac)    x re im  x re im   -> stride 3

    Parsing an AC file with the real stride silently produced phantom signals
    (`col4`, `col5`) and put an imaginary part where a voltage belonged, so
    the two cases are handled separately. For AC the magnitude is stored under
    the probe name, with the real and imaginary parts kept alongside as
    `<name>.re` / `<name>.im` for anyone who needs phase.
    """
    if not os.path.isfile(path):
        return
    xs: List[float] = []
    cols: List[List[float]] = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line[0] in "#*@":
                continue
            try:
                vals = [float(v) for v in line.split()]
            except ValueError:
                continue
            if not vals:
                continue
            xs.append(vals[0])
            if complex_data and len(vals) >= 3:
                ys = [(vals[i], vals[i + 1]) for i in range(1, len(vals) - 1, 3)]
            elif len(vals) > 2:
                ys = vals[1::2]
            else:
                ys = vals[1:]
            while len(cols) < len(ys):
                cols.append([])
            for i, v in enumerate(ys):
                cols[i].append(v)
    if not xs:
        return
    res.x = xs
    res.x_name = x_name
    for i, col in enumerate(cols):
        name = probes[i] if i < len(probes) else f"col{i}"
        if complex_data:
            re_p = [c[0] for c in col]
            im_p = [c[1] for c in col]
            mag = [math.hypot(a, b) for a, b in col]
            res.signals[f"{name}.re"] = re_p
            res.signals[f"{name}.im"] = im_p
            col = mag
        res.signals[name] = col
        res.signals[f"v({name})"] = col
