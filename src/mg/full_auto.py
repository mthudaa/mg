"""Bounded pre-layout and post-extraction optimization of supplied SPICE."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from mg.flow import DesignFlow, DesignPoint, Failure, FlowConfig, FlowHooks, FlowResult, Outcome
from mg.netlist_check import validate_layout_netlist
from mg.output_paths import new_run_directory
from mg.pdk_profile import for_netlist
from mg.specs import Spec, format_spec_table

__all__ = [
    "AutoStatus",
    "DesignRequest",
    "SignoffGate",
    "SignoffResult",
    "FullAutoConfig",
    "FullAutoResult",
    "run_full_auto",
]


class AutoStatus:
    SUCCESS = "SUCCESS"  # tapeout-ready
    NOT_CONVERGED = "NOT_CONVERGED"
    TOOL_FAILURE = "TOOL_FAILURE"
    CONFIGURATION_FAILURE = "CONFIGURATION_FAILURE"
    VERIFICATION_FAILURE = "VERIFICATION_FAILURE"
    SPEC_INFEASIBLE = "SPEC_INFEASIBLE"


@dataclass
class DesignRequest:
    """Verified subcircuit identity and explicit measurement targets."""

    cell: str
    pdk: str
    specs: List[Spec]

    def as_dict(self) -> Dict[str, object]:
        return asdict(self)


# ── sign-off gate ─────────────────────────────────────────────────────

#: Conditions that cannot be waived by configuration. Physical verification
#: and the artifacts it applies to are what "tapeout ready" *means*; a gate
#: that can be configured to skip DRC can report TAPEOUT_READY for a layout
#: nobody checked, which is precisely the false sign-off this module exists
#: to prevent.
NON_WAIVABLE = (
    "require_drc_clean",
    "require_lvs_match",
    "require_pex_extraction",
    "require_pex_specs",
    "require_gds",
    "require_pex_netlist",
    "require_drc_signoff",
)


@dataclass
class SignoffGate:
    """What "tapeout ready" means, stated explicitly and per design class.

    Optional analyses default to *not required*; when they are not required
    they are reported `NOT RUN` and no claim is made about them. Turning one
    on without running it fails the gate rather than passing it silently.

    The conditions in :data:`NON_WAIVABLE` are forced on at construction —
    they describe verification, not preference.
    """

    require_prelayout_specs: bool = True
    require_pex_specs: bool = True
    require_drc_clean: bool = True
    #: Dual-engine DRC: KLayout (sign-off authority, GF180 foundry deck) and
    #: Magic (independent complementary check) must both be clean and must
    #: agree. A Magic-only result no longer satisfies tapeout readiness.
    require_drc_signoff: bool = True
    require_lvs_match: bool = True
    require_pex_extraction: bool = True
    require_gds: bool = True
    require_pex_netlist: bool = True
    require_report: bool = True
    require_corners: bool = False
    require_monte_carlo: bool = False

    def __post_init__(self):
        forced = [n for n in NON_WAIVABLE if not getattr(self, n, True)]
        for n in forced:
            object.__setattr__(self, n, True)
        self.forced_on = forced  # reported, so the override is visible


@dataclass
class SignoffResult:
    conditions: List[Dict[str, object]] = field(default_factory=list)
    passed: bool = False

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.conditions.append({"condition": name, "status": status, "detail": detail})

    @property
    def failures(self) -> List[Dict[str, object]]:
        return [c for c in self.conditions if c["status"] == "FAIL"]

    @property
    def not_run(self) -> List[Dict[str, object]]:
        return [c for c in self.conditions if c["status"] == "NOT RUN"]

    def as_dict(self) -> Dict[str, object]:
        return {"passed": self.passed, "conditions": self.conditions}

    def table(self) -> str:
        w = max((len(c["condition"]) for c in self.conditions), default=10)
        return "\n".join(
            f"  {c['condition']:<{w}}  {c['status']:<8}" + (f"  {c['detail']}" if c["detail"] else "")
            for c in self.conditions
        )


# ── configuration and result ──────────────────────────────────────────


@dataclass
class FullAutoConfig:
    gate: SignoffGate = field(default_factory=SignoffGate)
    outdir: Optional[str] = None  # allocated per invocation, even when reusing this config
    isolation: Optional[str] = None
    verbosity: int = 1
    #: The bounded search prioritises convergence over wall-clock. Two PEX
    #: iterations was a root cause of spurious NOT_CONVERGED results: on the
    #: regression inverter the passing design was one step past where the old
    #: budget stopped. Iteration is still bounded, and `patience` ends a run
    #: that has genuinely stopped improving well before the hard limit.
    max_pre_iterations: int = 12
    max_pex_iterations: int = 12
    patience: int = 4
    #: Candidates measured per PEX iteration (branch-and-compare).
    candidates_per_iteration: int = 3
    #: normal | high | exhaustive — search effort, applied by `for_effort`.
    effort: str = "normal"

    @classmethod
    def for_effort(cls, effort: str = "normal", **kw) -> "FullAutoConfig":
        """Preset search budgets. Effort buys iterations and branching."""
        presets = {
            "normal": dict(
                max_pre_iterations=12, max_pex_iterations=12, candidates_per_iteration=3, patience=4
            ),
            "high": dict(
                max_pre_iterations=20, max_pex_iterations=20, candidates_per_iteration=4, patience=6
            ),
            "exhaustive": dict(
                max_pre_iterations=30, max_pex_iterations=30, candidates_per_iteration=5, patience=8
            ),
        }
        if effort not in presets:
            raise ValueError(f"unknown effort {effort!r}; expected one of {sorted(presets)}")
        return cls(effort=effort, **{**presets[effort], **kw})


@dataclass
class FullAutoResult:
    status: str = AutoStatus.CONFIGURATION_FAILURE
    request: Optional[DesignRequest] = None
    flow: Optional[FlowResult] = None
    signoff: Optional[SignoffResult] = None
    package: Dict[str, str] = field(default_factory=dict)
    report_path: str = ""
    message: str = ""
    elapsed: float = 0.0

    @property
    def tapeout_ready(self) -> bool:
        return self.status == AutoStatus.SUCCESS

    def as_dict(self) -> Dict[str, object]:
        return {
            "status": self.status,
            "tapeout_ready": self.tapeout_ready,
            "message": self.message,
            "elapsed": round(self.elapsed, 3),
            "request": self.request.as_dict() if self.request else None,
            "flow": self.flow.as_dict() if self.flow else None,
            "signoff": self.signoff.as_dict() if self.signoff else None,
            "package": self.package,
        }


def run_full_auto(
    hooks: FlowHooks,
    *,
    netlist: str,
    specs: Sequence[Spec],
    cell: Optional[str] = None,
    config: Optional[FullAutoConfig] = None,
    pdk: Optional[str] = None,
) -> FullAutoResult:
    """Run a supplied SPICE subcircuit against explicit numeric specifications.

    The hooks provide the simulation, layout and optional tuning operations.
    Validate the inputs before invoking any hook or allocating a run.
    """
    if not isinstance(netlist, str):
        raise TypeError("netlist must be SPICE text")
    names = re.findall(r"^[ \t]*\.subckt[ \t]+(\S+)", netlist, re.I | re.M)
    if len(names) != 1 or not re.search(r"^[ \t]*\.ends\b", netlist, re.I | re.M):
        raise ValueError("one complete SPICE .subckt is required")
    if cell is not None and cell.casefold() != names[0].casefold():
        raise ValueError("cell must match the SPICE .subckt")
    if not isinstance(specs, Sequence) or not specs or not all(isinstance(spec, Spec) for spec in specs):
        raise ValueError("supply a non-empty sequence of Spec targets")
    profile = for_netlist(netlist, requested=pdk)
    validate_layout_netlist(netlist, profile)
    if not isinstance(hooks, FlowHooks):
        raise TypeError("supply FlowHooks for simulation and layout")
    req = DesignRequest(cell=names[0], pdk=profile.name, specs=list(specs))
    cfg = replace(config or FullAutoConfig())
    if cfg.isolation is not None and cfg.isolation not in ("dnwell", "unified_dnwell", "auto"):
        raise ValueError("isolation must be dnwell, unified_dnwell or auto")
    cfg.outdir = (
        str(Path(cfg.outdir).expanduser().resolve()) if cfg.outdir else str(new_run_directory("full_auto"))
    )
    started = time.time()
    res = FullAutoResult(request=req)
    os.makedirs(cfg.outdir, exist_ok=True)
    flow_cfg = FlowConfig(
        specs=req.specs,
        outdir=cfg.outdir,
        max_pre_iterations=cfg.max_pre_iterations,
        max_pex_iterations=cfg.max_pex_iterations,
        patience=cfg.patience,
        candidates_per_iteration=cfg.candidates_per_iteration,
        verbosity=cfg.verbosity,
    )

    flow = DesignFlow(hooks, flow_cfg).run(
        DesignPoint(
            cell=req.cell, netlist=netlist, layout={"isolation": cfg.isolation} if cfg.isolation else {}
        )
    )
    res.flow = flow

    # The report itself is one of the required artifacts.
    res.report_path = _write_report(cfg, res)
    res.signoff = _evaluate_gate(cfg, flow)
    res.status, res.message = _classify(flow, res.signoff)
    if res.status == AutoStatus.SUCCESS:
        res.package = _package(cfg, flow, res)
    res.report_path = _write_report(cfg, res)
    res.elapsed = time.time() - started
    _finalise(res, cfg)
    return res


def _evaluate_gate(cfg: FullAutoConfig, flow: FlowResult) -> SignoffResult:
    g, s = cfg.gate, SignoffResult()
    layout = flow.final_layout

    def cond(required: bool, name: str, ok: Optional[bool], detail: str = ""):
        if not required:
            s.add(name, "NOT REQUIRED", detail)
        elif ok is None:
            s.add(name, "NOT RUN", detail or "not evaluated")
        else:
            s.add(name, "PASS" if ok else "FAIL", detail)

    # The specs below come from the BEST iteration; the verification rows
    # come from a layout. Assert they are the same iteration, or the gate is
    # joining two different designs.
    best_layout = getattr(flow, "best_pex_layout", None) or layout
    consistent = (
        flow.best_pex_iteration is None or best_layout is layout or flow.best_pex_iteration == len(flow.pex)
    )
    s.add(
        "artifact consistency",
        "PASS" if consistent else "FAIL",
        ""
        if consistent
        else f"specs are from iteration {flow.best_pex_iteration} but the "
        f"packaged layout is from iteration {len(flow.pex)}",
    )
    layout = best_layout

    cond(g.require_prelayout_specs, "pre-layout specs", bool(flow.best_pre and flow.best_pre.passed))
    cond(
        g.require_pex_specs,
        "PEX specs",
        bool(flow.best_pex and flow.best_pex.passed),
        "" if flow.best_pex else "no PEX simulation completed",
    )
    cond(g.require_drc_clean, "DRC clean", (layout.drc == Outcome.PASS) if layout else None)

    # Dual-DRC sign-off. Recorded by the pipeline when both engines ran; an
    # absent verdict is NOT RUN, never an implicit pass.
    signoff = ((layout.raw or {}).get("drc_signoff") or {}) if layout else {}
    verdict = signoff.get("verdict")
    cond(
        g.require_drc_signoff,
        "DRC sign-off (Magic + KLayout)",
        (verdict == "PASS") if verdict else None,
        f"{verdict}: {signoff.get('reason', '')}"
        if verdict and verdict != "PASS"
        else ("dual-engine DRC did not run" if not verdict else ""),
    )
    cond(g.require_lvs_match, "LVS match", (layout.lvs == Outcome.PASS) if layout else None)
    cond(
        g.require_pex_extraction,
        "PEX extraction",
        (layout.pex_extraction == Outcome.PASS) if layout else None,
    )
    cond(g.require_gds, "final GDS", bool(layout and layout.gds_path and os.path.isfile(layout.gds_path)))
    cond(
        g.require_pex_netlist,
        "final PEX netlist",
        bool(layout and layout.pex_netlist and os.path.isfile(layout.pex_netlist)),
    )

    # Analyses that were never run are reported as such, never as passes.
    cond(g.require_corners, "PVT corners", None if g.require_corners else None, "not part of this flow")
    cond(
        g.require_monte_carlo,
        "Monte Carlo / mismatch",
        None if g.require_monte_carlo else None,
        "not part of this flow",
    )
    # Checked, not asserted. This used to be a literal True, evaluated
    # before the report was even written.
    report_path = os.path.join(cfg.outdir, "final_design_report.md")
    cond(
        g.require_report,
        "design report",
        os.path.isfile(report_path) and os.path.getsize(report_path) > 0,
        "" if os.path.isfile(report_path) else "not written yet",
    )

    s.passed = not s.failures and not s.not_run
    return s


def _classify(flow: FlowResult, gate: SignoffResult) -> tuple:
    if flow is None:
        return AutoStatus.CONFIGURATION_FAILURE, "the flow never ran"
    if flow.failure == Failure.TOOL_FAILURE:
        return AutoStatus.TOOL_FAILURE, flow.message
    if flow.failure == Failure.CONFIGURATION_FAILURE:
        return AutoStatus.CONFIGURATION_FAILURE, flow.message
    if flow.failure == Failure.VERIFICATION_FAILURE:
        return AutoStatus.VERIFICATION_FAILURE, flow.message
    if gate.passed and flow.status == Outcome.PASS:
        return AutoStatus.SUCCESS, "all sign-off conditions met"
    if flow.status in (Outcome.NOT_CONVERGED, Outcome.FAIL):
        return AutoStatus.NOT_CONVERGED, flow.message or "specifications not met"
    return (
        AutoStatus.NOT_CONVERGED,
        "sign-off gate not satisfied: " + ", ".join(c["condition"] for c in (gate.failures + gate.not_run)),
    )


def _package(cfg: FullAutoConfig, flow: FlowResult, res: FullAutoResult) -> Dict[str, str]:
    """Collect the tapeout deliverables. Only files that actually exist."""
    final = os.path.join(cfg.outdir, "final")
    os.makedirs(final, exist_ok=True)
    out: Dict[str, str] = {}
    # Package the layout whose metrics are reported.
    layout = getattr(flow, "best_pex_layout", None) or flow.final_layout
    if layout:
        for key, src in (("gds", layout.gds_path), ("pex_spice", layout.pex_netlist)):
            if src and os.path.isfile(src):
                dst = os.path.join(final, os.path.basename(src))
                shutil.copy2(src, dst)
                out[key] = dst
        raw = layout.raw or {}
        for key in ("drc", "lvs"):
            rp = (raw.get(key) or {}).get("report_path")
            if rp and os.path.isfile(rp):
                dst = os.path.join(final, os.path.basename(rp))
                shutil.copy2(rp, dst)
                out[f"{key}_report"] = dst
    hist = os.path.join(cfg.outdir, "history.json")
    if os.path.isfile(hist):
        dst = os.path.join(final, "iteration_history.json")
        shutil.copy2(hist, dst)
        out["iteration_history"] = dst
    return out


def _matching_section(gds_path: Optional[str]) -> str:
    """The matching report the layout stage wrote beside the GDS, if any.

    ``<cell>.matching.md`` (mg.matching.report) says how each matched group
    was drawn, what the pattern leaves under a test gradient and, once
    measured, the offset. It is embedded as it stands — headings demoted —
    so the design report cannot disagree with the layout's own record.
    """
    if not gds_path:
        return ""
    path = os.path.splitext(gds_path)[0] + ".matching.md"
    if not os.path.isfile(path):
        return ""
    out = []
    with open(path) as f:
        for line in f.read().splitlines():
            if line.startswith("# "):
                continue
            out.append("#### " + line[3:] if line.startswith("## ") else line)
    return "\n".join(out).strip()


def _write_report(cfg: FullAutoConfig, res: FullAutoResult) -> str:
    """Design report on success; non-convergence report otherwise."""
    os.makedirs(cfg.outdir, exist_ok=True)
    path = os.path.join(cfg.outdir, "final_design_report.md")
    flow, req, gate = res.flow, res.request, res.signoff
    L: List[str] = []
    ok = res.status == AutoStatus.SUCCESS

    L.append(f"# {'Design Report' if ok else 'Non-Convergence Report'} — {req.cell if req else 'design'}")
    L.append("")
    L.append(f"**Status:** `{res.status}`  |  **Tapeout ready:** {'YES' if ok else 'NO'}")
    if res.message:
        L.append(f"\n{res.message}")

    L.append("\n## 1. SPICE input and specifications\n")
    if req:
        L.append(f"Subcircuit `{req.cell}` on `{req.pdk}`")
        for spec in req.specs:
            L.append(f"- `{spec.name}` {spec.op} {spec.target:g}{spec.unit}")

    if flow:
        L.append("\n## 2. Pre-Layout Optimization\n")
        L.append(f"Iterations: {len(flow.pre_layout)}")
        for r in flow.pre_layout:
            L.append(f"- iteration {r.iteration}: {'PASS' if r.spec_pass else 'FAIL'} (score {r.score})")
        if flow.best_pre:
            L.append("\n```text\n" + format_spec_table(flow.best_pre) + "\n```")

        L.append("\n## 3. Physical Design and Verification\n")
        if flow.final_layout:
            L.append(f"- DRC: `{flow.final_layout.drc}`")
            L.append(f"- LVS: `{flow.final_layout.lvs}`")
            L.append(f"- PEX extraction: `{flow.final_layout.pex_extraction}`")
            matching = _matching_section(flow.final_layout.gds_path)
            if matching:
                L.append("\n### Matched devices\n")
                L.append(matching)

        L.append("\n## 4. Pre-layout vs PEX Degradation\n")
        if flow.degradation:
            for d in flow.degradation:
                L.append(f"- {d.describe()}")
        else:
            L.append("_no comparison available_")

        L.append("\n## 5. PEX-Aware Optimization\n")
        L.append(f"Iterations: {len(flow.pex)}")
        for r in flow.pex:
            L.append(
                f"- iteration {r.iteration}: DRC {r.drc} · LVS {r.lvs} · "
                f"PEX {r.pex_extraction} · sim {r.pex_simulation} · "
                f"specs {'PASS' if r.spec_pass else 'FAIL'} "
                f"(score {r.score})"
            )
        if flow.best_pex_iteration:
            L.append(f"\nBest iteration: **{flow.best_pex_iteration}**")
        if flow.best_pex:
            L.append("\n```text\n" + format_spec_table(flow.best_pex) + "\n```")

    L.append("\n## 6. Sign-Off Gate\n")
    if gate:
        L.append("```text\n" + gate.table() + "\n```")
        if gate.not_run:
            L.append("\nConditions reported `NOT RUN` were not evaluated. No claim is made about them.")

    if not ok:
        L.append("\n## 7. What to do next\n")
        if flow and flow.best_pex:
            for f in flow.best_pex.failures:
                L.append(f"- `{f.name}` still misses: {f.value:.4g} vs {f.op} {f.target:.4g}{f.unit}")
    if res.package:
        L.append("\n## 8. Tapeout Files\n")
        for k, v in sorted(res.package.items()):
            L.append(f"- `{k}`: `{v}`")

    with open(path, "w") as f:
        f.write("\n".join(L) + "\n")
    return path


def _finalise(res: FullAutoResult, cfg: FullAutoConfig) -> None:
    with open(os.path.join(cfg.outdir, "full_auto_result.json"), "w") as f:
        json.dump(res.as_dict(), f, indent=2, default=str)
        f.write("\n")
    if cfg.verbosity >= 1:
        print("\n[SIGNOFF]")
        if res.signoff:
            print(res.signoff.table())
        print(f"\nSTATUS: {res.status}" + ("  (TAPEOUT_READY)" if res.tapeout_ready else ""))
        if res.report_path:
            print(f"Report: {res.report_path}")
