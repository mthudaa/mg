"""Dual-engine DRC: KLayout as sign-off, Magic as an independent check.

Two engines look at the *same* GDS and their results are reconciled, because
they do not check the same things. Magic's checks come from the
``.magicrc``/techfile rules it happens to implement; KLayout runs the GF180
rule deck the PDK ships (``libs.tech/klayout/tech/drc/gf180mcu.drc``), which
is the foundry-authored deck. Where that deck is available it is the
sign-off authority; Magic remains valuable precisely because it is a
*different* implementation and catches different mistakes.

Three rules the reconciliation exists to enforce:

**A tool error is never zero violations.** A KLayout run that could not read
the layout, or a deck that is missing, reports ``ERROR`` /
``NOT_CONFIGURED`` — never ``CLEAN``. Silence from a checker is not a pass.

**Disagreement is a result, not noise.** Magic failing while KLayout is clean
is reported as ``DRC_DISAGREEMENT`` and blocks sign-off. The two decks差
differ, so a disagreement means somebody has to look — not that the
convenient answer wins.

**Counts are not comparable.** The engines implement different rule sets, so
the reconciliation compares *statuses* and preserves each engine's rule
breakdown separately. It never subtracts one violation count from the other.
"""

from __future__ import annotations

import os
import re
import shutil
import shlex
import sys
import tempfile
from pathlib import Path
import textwrap
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence

from mg import config as _config
from mg import mim_m2m3 as _mim_m2m3

__all__ = [
    "DRCStatus",
    "SignoffVerdict",
    "DRCResult",
    "DRCSignoff",
    "MagicDRC",
    "KLayoutDRC",
    "get_engine",
    "reconcile",
    "run_dual_drc",
    "klayout_deck",
    "foundry_runner",
    "MIN_KLAYOUT_VERSION",
    "sky130_klayout_deck",
    "SKY130_DECK_REL",
    "SKY130_ENABLED",
    "SKY130_DISABLED",
]

#: The GF180 deck warns that parallel workers before this release are unsafe
#: (KLayout issue #2339), so this is the floor for a sign-off run.
MIN_KLAYOUT_VERSION = (0, 30, 9)

#: Rule groups that are properties of a finished *die*, not of a leaf cell.
#: "Metal1 coverage over the entire die shall be >30%" is satisfied by fill
#: insertion during chip assembly; a standalone 11x30um analog block cannot
#: meet it and is not defective for failing it. Excluding them for cell-level
#: sign-off is a scope decision, not a relaxation — run CHIP_DECKS on the
#: assembled top level, where the rules genuinely apply.
CELL_DECKS = "all,-density,-dummy"
CHIP_DECKS = "all"

#: PDK variant -> deck `variant` switch. gf180mcuD is the project target.
_VARIANTS = {
    "gf180mcua": "A",
    "gf180mcub": "B",
    "gf180mcuc": "C",
    "gf180mcud": "D",
    "gf180mcue": "E",
    "gf180mcuf": "F",
}


#: sky130A: the foundry-derived KLayout deck shipped in the PDK, relative to
#: the PDK root. The profile (``verification.klayout_deck``) names it too.
SKY130_DECK_REL = "libs.tech/klayout/drc/sky130A_mr.drc"

#: The deck's switches, passed explicitly because its defaults are hostile:
#: ``feol``/``beol``/``offgrid`` default to FALSE when omitted (the deck would
#: run nothing and still write an empty, "clean" report) while ``seal``
#: defaults to TRUE. Every switch is therefore set on every run, and the run
#: is only believed if the deck's own log echoes feol/beol back as true.
#:
#: Enabled: the full block-level rule set -- FEOL (diff/tap/poly/wells/implants/
#: licon/npc/resistor and device layers), BEOL (li, mcon, met1-met5, via-via4,
#: pad/rdl) and OFFGRID (5 nm grid and angle rules).
SKY130_ENABLED = ("feol", "beol", "offgrid")
#: Disabled, with the reason, recorded in the result so a PASS cannot be read
#: as having covered them.
SKY130_DISABLED = (
    "seal: seal-ring rules apply to a die border, a standalone block has none",
    "floating_met: 'floating metal must touch a via' is a chip-assembly check "
    "(unconnected fill/dummy metal); block routing is checked by LVS and the "
    "internal connectivity verifier instead",
    "sram_exclude: false = no cell is excluded from nwell.6/nsd/psd rules",
    "density: sky130A_mr.drc has no density rules (they live in separate "
    "met_min_ca_density.lydrc/sky130A.lydrc decks, which need a whole die with "
    "fill); not run, so a block PASS says nothing about metal density",
)


def _is_sky130(pdk) -> bool:
    return str(pdk or "").lower().startswith("sky130")


class DRCStatus:
    CLEAN = "CLEAN"
    FAIL = "FAIL"
    ERROR = "ERROR"  # the tool ran but could not produce a verdict
    SKIP = "SKIP"
    NOT_CONFIGURED = "NOT_CONFIGURED"  # no engine / no rule deck


class SignoffVerdict:
    PASS = "PASS"
    FAIL = "FAIL"
    DISAGREEMENT = "DRC_DISAGREEMENT"
    ERROR = "ERROR"
    NOT_CONFIGURED = "CONFIGURATION_FAILURE"


@dataclass
class DRCResult:
    """One engine's verdict on one GDS, with the provenance to prove it."""

    engine: str
    status: str = DRCStatus.NOT_CONFIGURED
    violations: int = -1
    rules: Dict[str, int] = field(default_factory=dict)
    report_path: Optional[str] = None
    log_path: Optional[str] = None
    tool: str = ""
    tool_version: str = ""
    deck: str = ""
    gds_path: str = ""
    gds_sha256: str = ""
    elapsed: float = 0.0
    message: str = ""
    raw: Dict[str, object] = field(default_factory=dict)
    #: which foundry deck configuration produced the verdict (KLayout only):
    #: variant, metal stack, MIM option and run modes
    deck_config: Optional[Dict[str, object]] = None

    @property
    def clean(self) -> bool:
        return self.status == DRCStatus.CLEAN

    @property
    def conclusive(self) -> bool:
        """Did this engine actually reach a verdict?"""
        return self.status in (DRCStatus.CLEAN, DRCStatus.FAIL)

    def as_dict(self) -> Dict[str, object]:
        return {
            "engine": self.engine,
            "status": self.status,
            "violations": self.violations,
            "rules": self.rules,
            "report_path": self.report_path,
            "log_path": self.log_path,
            "tool": self.tool,
            "tool_version": self.tool_version,
            "deck": self.deck,
            "gds": self.gds_path,
            "gds_sha256": self.gds_sha256,
            "elapsed": round(self.elapsed, 3),
            "message": self.message,
            "compatibility": self.raw.get("compatibility"),
            "magic_decks": self.raw.get("magic_decks"),
            "primary_deck": self.raw.get("primary_deck"),
            "deck_config": self.deck_config,
            "run_modes": self.raw.get("run_modes"),
            "deep_discrepancy": self.raw.get("deep_discrepancy"),
            "flat_run": self.raw.get("flat_run"),
            "deck_error": self.raw.get("deck_error"),
            "passes": self.raw.get("passes"),
            "reports": self._report_paths(),
        }

    def _report_paths(self) -> List[str]:
        """Every report file behind the verdict (additive; the per-violation
        detail in :mod:`mg.drc_detail` reads these)."""
        paths = [str(p) for p in (self.raw.get("reports") or []) if p]
        for part in (self.raw.get("mode_results") or {}).values():
            if isinstance(part, dict) and part.get("report"):
                paths.append(str(part["report"]))
        if self.report_path:
            paths.append(str(self.report_path))
        return list(dict.fromkeys(paths))

    def summary(self) -> str:
        if self.status == DRCStatus.CLEAN:
            return f"{self.engine}: CLEAN"
        if self.status == DRCStatus.FAIL:
            top = sorted(self.rules.items(), key=lambda kv: -kv[1])[:3]
            detail = ", ".join(f"{r} x{n}" for r, n in top)
            return f"{self.engine}: FAIL ({self.violations} violation(s))" + (
                f" — {detail}" if detail else ""
            )
        return f"{self.engine}: {self.status} — {self.message}"


@dataclass
class DRCSignoff:
    """The reconciled result of every engine that ran."""

    verdict: str = SignoffVerdict.NOT_CONFIGURED
    primary: Optional[DRCResult] = None  # the sign-off authority
    results: List[DRCResult] = field(default_factory=list)
    reason: str = ""
    gds_sha256: str = ""

    @property
    def passed(self) -> bool:
        return self.verdict == SignoffVerdict.PASS

    def get(self, engine: str) -> Optional[DRCResult]:
        for r in self.results:
            if r.engine == engine:
                return r
        return None

    def as_dict(self) -> Dict[str, object]:
        return {
            "verdict": self.verdict,
            "reason": self.reason,
            "primary": self.primary.engine if self.primary else None,
            "gds_sha256": self.gds_sha256,
            "results": [r.as_dict() for r in self.results],
        }

    def report(self) -> str:
        L = ["DRC Verification", "================", ""]
        for r in self.results:
            L.append(f"{r.engine}:")
            L.append(f"  Status      {r.status}")
            if r.violations >= 0:
                L.append(f"  Violations  {r.violations}")
            if r.tool_version:
                L.append(f"  Tool        {r.tool} ({r.tool_version})")
            if r.deck:
                L.append(f"  Deck        {r.deck}")
            if r.deck_config:
                dc = r.deck_config
                if dc.get("family") == "sky130":
                    L.append(
                        f"  Config      sky130 deck, enabled "
                        f"{','.join(dc.get('enabled', []))}; seal ring, "
                        f"floating-metal and density checks off (block scope)"
                    )
                else:
                    L.append(
                        f"  Config      variant {dc.get('variant')}, MIM option "
                        f"{dc.get('mim_option')}, {dc.get('metal_level')}, "
                        f"modes {','.join(dc.get('modes', []))}"
                    )
            if r.message:
                L.append(f"  Note        {r.message}")
            hints = []
            for rule, n in sorted(r.rules.items(), key=lambda kv: -kv[1])[:8]:
                L.append(f"    {rule:<24} {n}")
                hint = rule_hint(rule)
                if hint:
                    hints.append((rule, hint))
            # A rule whose threshold depends on extracted connectivity is
            # reported with WHY it fired, because the obvious reading sends
            # you to the wrong fix (see CONNECTIVITY_DEPENDENT_RULES).
            for rule, hint in hints:
                L.append(f"  Why {rule}:")
                for line in textwrap.wrap(hint, 68):
                    L.append(f"    {line}")
            L.append("")
        L.append("Final:")
        L.append(f"  {self.verdict}")
        if self.reason:
            L.append(f"  Reason: {self.reason}")
        return "\n".join(L)


# ── deck discovery ────────────────────────────────────────────────────

#: Rules whose threshold depends on EXTRACTED CONNECTIVITY, not on geometry
#: alone. The GF180 deck computes these with `conn_space`, which extracts
#: nets and filters out same-net pairs (helper.rb: `get_nets` then
#: `unconn_errors_check`), so the same physical spacing is legal or illegal
#: depending on whether the two shapes are electrically joined.
#:
#: These are the rules where the obvious reaction is the wrong one. Reading
#: "Min. Nwell Space [Different potential]: 1.4um" as a placement problem
#: leads to spreading the wells, which costs area and does not address the
#: cause: on a normal analog block every PMOS bulk belongs on VDD, and once
#: the supply actually reaches every nwell tap the equi-potential threshold
#: applies instead and the violation disappears with nothing moved.
CONNECTIVITY_DEPENDENT_RULES = {
    "NW.2b_LV": (
        "nwell spacing at DIFFERENT potential (1.4um; equi-potential is "
        "0.6um). The deck decides 'different' by extracting nets, so this "
        "usually means two nwells are NOT electrically joined — most often "
        "because VDD never reached their taps — rather than that they are "
        "too close. Check that every PMOS bulk is connected to the supply "
        "BEFORE moving any device: connecting them applies the 0.6um "
        "threshold instead."
    ),
    "NW.2b_MV": (
        "nwell spacing at different potential, 5V rules (1.7um; "
        "equi-potential is 0.74um). Same cause and same first check as "
        "NW.2b_LV."
    ),
    "NW.2a_LV": (
        "nwell spacing at EQUI-potential (0.6um). Unlike NW.2b this is a "
        "genuine spacing violation between wells that ARE connected."
    ),
}


def rule_hint(rule: str) -> Optional[str]:
    """Why a rule fired, when the rule name alone is misleading."""
    return CONNECTIVITY_DEPENDENT_RULES.get((rule or "").strip().strip("'\""))


def klayout_deck(cfg=None) -> Optional[str]:
    """Path to the GF180 KLayout DRC deck shipped with the PDK, if present.

    ``MG_KLAYOUT_DECK`` overrides it, so a user can point at a newer deck
    without reinstalling the PDK.
    """
    override = os.environ.get("MG_KLAYOUT_DECK")
    if override:
        return override if os.path.isfile(override) else None
    cfg = cfg or _config.pdk_config()
    cand = cfg.path / "libs.tech" / "klayout" / "tech" / "drc" / "gf180mcu.drc"
    return str(cand) if cand.is_file() else None


def sky130_klayout_deck(cfg=None) -> Optional[str]:
    """Path to the sky130A KLayout DRC deck (``sky130A_mr.drc``), if present.

    The profile names the deck; ``MG_KLAYOUT_DECK`` is deliberately ignored
    here because it exists to point at a GF180 deck and would otherwise make
    a sky130 run silently use the wrong rules.
    """
    cfg = cfg or _config.pdk_config()
    rel = SKY130_DECK_REL
    try:
        from mg import pdk_profile

        rel = pdk_profile.load(cfg.pdk).verification.get("klayout_deck") or rel
    except Exception:  # noqa: BLE001
        pass
    cand = Path(cfg.path) / rel
    return str(cand) if cand.is_file() else None


def foundry_runner(cfg=None):
    """Split-deck installation; an explicit deck override never falls back."""
    if os.environ.get("MG_KLAYOUT_DECK"):
        return None
    cfg = cfg or _config.pdk_config()
    runner = Path(cfg.path) / "libs.tech/klayout/drc/run_drc.py"
    return str(runner) if runner.is_file() and (runner.parent / 'rule_decks/main.drc').is_file() else None


def _deck_digest(path: str) -> str:
    """Hash of every file a deck run reads (entry point, helpers, rule decks)."""
    from mg.pdk_profile import foundry_deck_digest

    try:
        return foundry_deck_digest(path) or ""
    except OSError:
        return ""


def _variant_for(pdk: str) -> Optional[str]:
    return _VARIANTS.get((pdk or "").lower())


def _digest(path: str) -> str:
    from mg.flow_runtime import file_digest

    return file_digest(path)


def _file_sha256(path: str) -> str:
    """Full sha256 of a file ("" if unreadable)."""
    import hashlib

    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


# ── engines ───────────────────────────────────────────────────────────


class DRCEngine:
    name = "base"

    def available(self) -> tuple:
        """(ok, reason)."""
        raise NotImplementedError

    def run(self, gds_path: str, cell_name: str, workdir: str, timeout: Optional[int] = None) -> DRCResult:
        raise NotImplementedError


class MagicDRC(DRCEngine):
    """Magic's techfile-driven DRC — the independent complementary check."""

    name = "magic"

    def available(self) -> tuple:
        info = _config.resolve_magic()
        return (info.ok, "" if info.ok else info.reason)

    def run(self, gds_path, cell_name, workdir, timeout=None) -> DRCResult:
        from mg.checks import run_drc as _magic_drc

        cfg = _config.pdk_config()
        res = DRCResult(
            engine=self.name, gds_path=gds_path, gds_sha256=_digest(gds_path), deck=str(cfg.magic_techfile)
        )
        info = _config.resolve_magic(cfg)
        if not info.ok:
            res.status, res.message = DRCStatus.NOT_CONFIGURED, info.reason
            return res
        res.tool, res.tool_version = info.path or "", info.version_string
        t0 = time.time()
        try:
            raw = _magic_drc(
                gds_path,
                cell_name=cell_name,
                workdir=workdir,
                timeout=timeout or _config.tool_timeout("magic"),
            )
        except Exception as e:  # noqa: BLE001
            res.status = DRCStatus.ERROR
            res.message = f"{type(e).__name__}: {e}"
            res.elapsed = time.time() - t0
            return res
        res.elapsed = time.time() - t0
        res.report_path = raw.get("report_path")
        res.log_path = raw.get("log_path")
        res.raw = raw
        if raw.get("compatibility") and raw.get("primary_deck") != "installed":
            res.deck = raw["compatibility"].get("patched_tech", res.deck)
            res.tool = raw["compatibility"].get("engine", res.tool)
        status = raw.get("status")
        count = raw.get("error_count", -1)
        if raw.get("layout_load_errors"):
            res.status = DRCStatus.ERROR
            res.message = "; ".join(raw["layout_load_errors"])
        elif status in ("TIMEOUT", "ERROR") or count is None or count < 0:
            res.status = DRCStatus.ERROR
            res.message = raw.get("summary", "Magic DRC did not produce a count")
        else:
            res.violations = int(count)
            res.status = DRCStatus.CLEAN if count == 0 else DRCStatus.FAIL
            for rule in raw.get("rules_violated") or []:
                res.rules[rule] = res.rules.get(rule, 0) + 1
        return res


def _cells_text(cells: dict) -> str:
    return ", ".join(f"{c} x{n}" for c, n in sorted(cells.items())) or "none"


def deep_discrepancy_issues(drc_signoff) -> List[Dict[str, object]]:
    """KLAYOUT_DEEP_DISCREPANCY issue dicts for a sign-off dict's deep-only markers.

    ``severity`` is ``warning`` when every deep-only marker sits in a PDK
    library cell (the verdict is the flat run's) and ``error`` when some sit in
    the top cell or another designer cell (the deep FAIL is kept).
    """
    out = []
    for e in (drc_signoff or {}).get("results") or []:
        dd = e.get("deep_discrepancy") if isinstance(e, dict) else None
        if not dd:
            continue
        rules = "; ".join(
            f"{k} (deep {v['deep']}, flat {v['flat']}; foundry cells: "
            f"{_cells_text(v.get('foundry_cells') or {})}"
            + (f"; designer cells: {_cells_text(v['designer_cells'])}" if v.get("designer_cells") else "")
            + ")"
            for k, v in dd["rules"].items()
        )
        common = {
            "rules": dd["rules"],
            "deep_report": dd.get("deep_report"),
            "flat_report": dd.get("flat_report"),
            "klayout_version": dd.get("klayout_version"),
        }
        if dd.get("verdict_kept") == "deep":
            out.append(
                {
                    "code": "KLAYOUT_DEEP_DISCREPANCY",
                    "severity": "error",
                    "message": (
                        f"KLayout deep mode reported markers that the flat run of the "
                        f"same deck did not, and some are deep-only markers in designer "
                        f"cells ({', '.join(dd.get('designer_cells') or [])}); the deep "
                        f"FAIL is kept. Rules: {rules}"
                    ),
                    "designer_cells": dd.get("designer_cells"),
                    **common,
                    "hint": "open deep_report in KLayout at those cells; a deep-only marker "
                    "outside the PDK library cells is treated as a real violation",
                }
            )
        else:
            out.append(
                {
                    "code": "KLAYOUT_DEEP_DISCREPANCY",
                    "severity": "warning",
                    "message": (
                        f"KLayout deep mode reported {dd['deep_violations']} marker(s) "
                        f"that the flat run of the same deck on the same GDS did not; "
                        f"all deep-only markers sit in PDK library cells, so the verdict "
                        f"uses the flat run ({dd['flat_violations']} violation(s)). "
                        f"Rules: {rules}"
                    ),
                    **common,
                    "hint": "deep-only markers inside the PDK's own library cells are treated "
                    "as deep-mode artifacts; open deep_report in KLayout to inspect "
                    "them",
                }
            )
    return [{k: v for k, v in i.items() if v is not None} for i in out]


def _foundry_prefixes() -> tuple:
    """Library-cell name prefixes of the active PDK, from its profile."""
    try:
        from mg import pdk_profile

        return tuple(pdk_profile.load(_config.pdk_config().pdk).foundry_cell_prefixes)
    except Exception:  # noqa: BLE001
        return ()


def _deep_only_by_cell(deep: dict, flat_rules: dict, prefixes) -> dict:
    """Per rule where deep reported more markers than flat: where they sit.

    ``{rule: {deep, flat, foundry_cells, designer_cells, designer_deep_only}}``.
    ``foundry_cells`` / ``designer_cells`` map cell name to the number of deep
    markers of that rule in it. A cell is a foundry cell only when its name
    starts with one of ``prefixes`` and it is not the top cell. The deep-only
    excess (deep minus flat) can be explained by foundry cells only up to the
    number of markers they hold; the rest, ``designer_deep_only``, is in the
    top or another cell. Markers whose cell cannot be read are counted as the
    designer cell ``<unattributed>`` (never assumed to be foundry content).
    """
    from mg import drc_detail

    by_rule: Dict[str, Dict[str, int]] = {}
    foundry: Dict[str, set] = {}
    for rpt in deep.get("reports") or ([deep.get("report")] if deep.get("report") else []):
        for it in drc_detail.parse_lyrdb_items(rpt):
            cell = it.get("cell") or "<unattributed>"
            is_foundry = it.get("frame") == "cell-local" and any(cell.startswith(p) for p in prefixes if p)
            by_rule.setdefault(it["rule"], {}).setdefault(cell, 0)
            by_rule[it["rule"]][cell] += 1
            if is_foundry:
                foundry.setdefault(it["rule"], set()).add(cell)
    out = {}
    for rule, n in sorted(deep["rules"].items()):
        flat_n = flat_rules.get(rule, 0)
        if n <= flat_n:
            continue
        cells = dict(by_rule.get(rule, {}))
        if sum(cells.values()) < n:
            cells["<unattributed>"] = cells.get("<unattributed>", 0) + n - sum(cells.values())
        f_cells = {c: k for c, k in cells.items() if c in foundry.get(rule, ())}
        d_cells = {c: k for c, k in cells.items() if c not in f_cells}
        designer_only = max(0, (n - flat_n) - sum(f_cells.values()))
        out[rule] = {
            "deep": n,
            "flat": flat_n,
            "foundry_cells": f_cells,
            "designer_cells": d_cells if designer_only else {},
            "designer_deep_only": designer_only,
        }
    return out


class KLayoutDRC(DRCEngine):
    """The GF180 foundry rule deck, run headlessly — the sign-off authority.

    Invocation follows the deck's own documented contract:

        klayout -b -r gf180mcu.drc -rd input=<gds> -rd report=<out.lyrdb>
                -rd topcell=<cell> -rd variant=<A..F> -rd run_mode=deep

    The result is a KLayout RDB (``.lyrdb``) database, which is preserved
    alongside the parsed summary — it is what a human opens in KLayout to see
    the markers, and throwing it away would make the failure unactionable.
    """

    name = "klayout"

    def available(self) -> tuple:
        info = _config.resolve_klayout()
        if not info.ok:
            return (False, info.reason)
        cfg = _config.pdk_config()
        if cfg.pdk.startswith("ihp-"):
            path = cfg.path / "libs.tech/klayout/tech/drc" / (cfg.pdk + ".drc")
            return (True, "") if path.is_file() else (False, f"Missing IHP DRC deck {path}")
        if _is_sky130(cfg.pdk):
            if not sky130_klayout_deck():
                return (
                    False,
                    f"the sky130A KLayout DRC deck was not found at "
                    f"$PDKPATH/{SKY130_DECK_REL}. Reinstall the PDK with "
                    f"./install.sh --stage pdk.",
                )
            return (True, "")
        if info.version and tuple(info.version[:3]) < MIN_KLAYOUT_VERSION:
            return (
                False,
                f"KLayout {info.version_string} is older than "
                f"{'.'.join(map(str, MIN_KLAYOUT_VERSION))}, which the "
                f"GF180 deck requires for parallel runs "
                f"(KLayout issue #2339).",
            )
        deck = klayout_deck()
        if not deck and not foundry_runner():
            return (
                False,
                "the GF180 KLayout DRC deck was not found under "
                "$PDKPATH/libs.tech/klayout/tech/drc/gf180mcu.drc. "
                "Set MG_KLAYOUT_DECK, or reinstall the PDK with "
                "./install.sh --stage pdk.",
            )
        return (True, "")

    def __init__(self, decks: Optional[str] = None):
        #: Which rule groups to run. Defaults to cell scope; override with
        #: MG_KLAYOUT_DECKS or by passing decks="all" for a full die.
        self.decks = decks or os.environ.get("MG_KLAYOUT_DECKS", CELL_DECKS)

    def run(self, gds_path, cell_name, workdir, timeout=None) -> DRCResult:
        cfg = _config.pdk_config()
        if cfg.pdk.startswith("ihp-"):
            return self._run_ihp(cfg, gds_path, cell_name, workdir, timeout)
        if _is_sky130(cfg.pdk):
            return self._run_sky130(cfg, gds_path, cell_name, workdir, timeout)
        deck = klayout_deck(cfg)
        res = DRCResult(engine=self.name, gds_path=gds_path, gds_sha256=_digest(gds_path), deck=deck or "")
        ok, why = self.available()
        if not ok:
            res.status, res.message = DRCStatus.NOT_CONFIGURED, why
            return res

        info = _config.resolve_klayout()
        res.tool, res.tool_version = info.path or "", info.version_string
        res.raw["decks"] = self.decks
        variant = _variant_for(cfg.pdk)
        if not variant:
            res.status = DRCStatus.NOT_CONFIGURED
            res.message = (
                f"no GF180 deck variant is defined for PDK {cfg.pdk!r}; expected one of {sorted(_VARIANTS)}"
            )
            return res

        os.makedirs(workdir, exist_ok=True)
        mim = self._mim_config(res, cfg, gds_path, cell_name)
        if res.status == DRCStatus.ERROR:
            return res
        if mim is not None:
            return self._run_mim_a(res, mim, cfg, info, gds_path, cell_name, workdir, timeout)
        res.deck_config = _mim_m2m3.ordinary_deck_config(variant)
        if not deck:
            return self._run_foundry_signoff(
                res, foundry_runner(cfg), info, variant, gds_path, cell_name, workdir, timeout
            )
        res.deck_config = dict(
            res.deck_config, deck=deck, deck_kind="monolithic", deck_sha256=_deck_digest(deck)
        )
        return self._run_deck_signoff(res, deck, info, variant, gds_path, cell_name, workdir, timeout)

    def _run_deck_signoff(self, res, deck, info, variant, gds_path, cell_name, workdir, timeout, extra_rd=()):
        """Monolithic deck sign-off: deep run, flat re-run when deep reports violations.

        Same policy as the split runner (:meth:`_run_foundry_signoff`): the flat
        run decides only for deep-only markers inside foundry library cells.
        """

        def run(r, mode):
            return self._run_deck(
                r, deck, info, variant, gds_path, cell_name, workdir, timeout, mode=mode, extra_rd=extra_rd
            )

        return self._deep_flat_signoff(res, info, run)

    def _run_deck(
        self, res, deck, info, variant, gds_path, cell_name, workdir, timeout, mode="deep", extra_rd=()
    ):
        """One mode of the monolithic GF180 deck (``deep`` or ``flat``).

            klayout -b -r gf180mcu.drc -rd input=<gds> -rd report=<out.lyrdb>
                    -rd topcell=<cell> -rd variant=<A..F> -rd run_mode=<mode>

        ``extra_rd`` adds explicit option overrides (``metal_top`` etc.).

        Flat mode runs as two passes, ``decks=<selection>,-antenna`` and
        ``decks=antenna``, whose reports are merged: KLayout 0.30.10 with the
        2fdf40d5 deck aborts at the first ``nets`` call after the antenna decks
        have run in the same flat session ("The given layer is not an original
        layer used in netlist extraction"), which cut a run off after 317 of
        ~750 rules. Deep mode is a single pass. Either way a pass that logs an
        ERROR, exits non-zero or writes no report is an engine failure
        (``KLAYOUT_DECK_ERROR``), never a verdict.
        """
        if mode not in ("deep", "flat"):
            res.status, res.message = DRCStatus.ERROR, f"unsupported KLayout run mode {mode!r}"
            return res
        res.deck = deck
        passes = [("", self.decks)]
        if mode == "flat":
            split = _split_antenna(self.decks)
            if split:
                passes = [(".main", split[0]), (".antenna", split[1])]
        subs = []
        for suffix, decks in passes:
            sub = DRCResult(
                engine=self.name,
                gds_path=res.gds_path,
                gds_sha256=res.gds_sha256,
                deck=deck,
                tool=res.tool,
                tool_version=res.tool_version,
            )
            self._run_deck_pass(
                sub,
                deck,
                info,
                variant,
                gds_path,
                cell_name,
                workdir,
                timeout,
                mode=mode,
                extra_rd=extra_rd,
                decks=decks,
                suffix=suffix,
                stage_suffix=suffix.lstrip("."),
            )
            subs.append((suffix, decks, sub))
        res.elapsed = sum(s.elapsed for _, _, s in subs)
        res.log_path = subs[0][2].log_path
        passes_info = [
            {
                "decks": d,
                "status": s.status,
                "violations": s.violations,
                "report": s.report_path,
                "log": s.log_path,
                "command": s.raw.get("command"),
                "message": s.message,
            }
            for _, d, s in subs
        ]
        res.raw["passes"] = passes_info
        bad = [s for _, _, s in subs if not s.conclusive]
        if bad:
            first = bad[0]
            res.status = DRCStatus.ERROR
            res.message = "; ".join(s.message for s in bad if s.message) or first.message
            res.violations, res.rules, res.report_path = -1, {}, first.report_path
            res.raw["reports"] = [s.report_path for _, _, s in subs if s.report_path]
            res.raw["deck_error"] = first.raw.get("deck_error") or {
                "code": "KLAYOUT_DECK_ERROR",
                "mode": mode,
                "error": res.message,
            }
            res.log_path = first.log_path
            return res
        if len(subs) == 1:
            only = subs[0][2]
            res.status, res.violations, res.rules = only.status, only.violations, only.rules
            res.report_path, res.message = only.report_path, only.message
            res.raw["reports"] = [only.report_path]
            return res
        merged = os.path.join(workdir, f"{cell_name}.klayout.{mode}.lyrdb")
        try:
            merge_lyrdb([s.report_path for _, _, s in subs], merged)
            violations, rules = parse_lyrdb(merged)
        except Exception as e:  # noqa: BLE001
            res.status = DRCStatus.ERROR
            res.message = f"could not merge the {mode} KLayout passes: {e}"
            res.violations, res.rules = -1, {}
            return res
        res.report_path = merged
        res.raw["reports"] = [merged]
        res.violations, res.rules = violations, rules
        res.status = DRCStatus.CLEAN if violations == 0 else DRCStatus.FAIL
        return res

    def _run_deck_pass(
        self,
        res,
        deck,
        info,
        variant,
        gds_path,
        cell_name,
        workdir,
        timeout,
        *,
        mode,
        extra_rd,
        decks,
        suffix="",
        stage_suffix="",
    ):
        from mg.checks import run_tool

        stem = f"{cell_name}.klayout" + ("" if mode == "deep" else f".{mode}") + suffix
        report = os.path.join(workdir, stem + ".lyrdb")
        argv = [
            info.path,
            "-b",
            "-r",
            deck,
            "-rd",
            f"input={os.path.abspath(gds_path)}",
            "-rd",
            f"report={report}",
            "-rd",
            f"topcell={cell_name}",
            "-rd",
            f"variant={variant}",
            "-rd",
            f"run_mode={mode}",
            "-rd",
            f"decks={decks}",
            "-rd",
            f"threads={os.environ.get('MG_KLAYOUT_THREADS', 'max')}",
            # workers=1: the deck warns that parallel runners below
            # KLayout 0.30.9 hit issue #2339, and one worker is safe on
            # every supported version.
            "-rd",
            "workers=1",
        ]
        for key, value in extra_rd:
            argv += ["-rd", f"{key}={value}"]
        res.raw["command"] = list(argv)

        stage = "klayout_drc" if mode == "deep" else f"klayout_drc_{mode}"
        if stage_suffix:
            stage += f"_{stage_suffix}"
        t0 = time.time()
        st = run_tool(
            "klayout", argv, stage=stage, workdir=workdir, timeout=timeout or _config.tool_timeout("klayout")
        )
        res.elapsed = time.time() - t0
        res.log_path = st.get("log")
        blob = st.get("output", "")

        if st["status"] == "TIMEOUT":
            res.status = DRCStatus.ERROR
            res.message = st.get("message", "KLayout DRC timed out")
            return res
        if st["status"] == "ERROR":
            res.status = DRCStatus.ERROR
            res.message = st.get("message", "KLayout could not be launched")
            return res

        # The deck can die half way (non-zero exit, `ERROR:` / RuntimeError in
        # the log) and still leave a report holding the markers found so far.
        # Such a run reached no verdict: it is neither clean nor a FAIL to be
        # trusted, and it must never clear a deep marker.
        failure = deck_failure(blob, st.get("returncode"), mode=mode, log=res.log_path)
        if failure:
            res.status = DRCStatus.ERROR
            res.violations, res.rules = -1, {}
            res.message = failure["message"]
            res.raw["deck_error"] = failure
            if os.path.isfile(report):
                res.report_path = report  # partial evidence, not a verdict
            return res

        # A missing or unparsable database is an ERROR, never a clean run.
        # This is the specific failure mode that must not look like zero
        # violations: KLayout exits 0 on some input errors.
        if not os.path.isfile(report):
            res.status = DRCStatus.ERROR
            res.message = (
                "KLayout produced no report database — the layout "
                "was probably not read. " + _first_error(blob)
            )
            return res
        try:
            violations, rules = parse_lyrdb(report)
        except Exception as e:  # noqa: BLE001
            res.status = DRCStatus.ERROR
            res.message = f"could not parse {os.path.basename(report)}: {e}"
            return res

        res.report_path = report
        res.raw["reports"] = [report]
        res.violations = violations
        res.rules = rules
        res.status = DRCStatus.CLEAN if violations == 0 else DRCStatus.FAIL
        return res

    def _run_ihp(self, cfg, gds_path, cell_name, workdir, timeout):
        """Run the variant's main tables flat for cell-level verification."""
        from mg.checks import run_tool

        deck = str(cfg.path / "libs.tech/klayout/tech/drc" / (cfg.pdk + ".drc"))
        res = DRCResult(engine=self.name, gds_path=gds_path, gds_sha256=_digest(gds_path), deck=deck)
        ok, why = self.available()
        if not ok:
            res.status, res.message = DRCStatus.NOT_CONFIGURED, why
            return res
        info = _config.resolve_klayout()
        res.tool, res.tool_version = info.path, info.version_string
        res.deck_config = dict(family="ihp", variant=cfg.pdk, tables="main", run_mode="flat")
        report = os.path.abspath(os.path.join(workdir, f"{cell_name}.ihp.lyrdb"))
        if os.path.exists(report):
            res.status, res.message = DRCStatus.ERROR, "IHP DRC requires a fresh report path"
            return res
        argv = [
            info.path,
            "-b",
            "-r",
            deck,
            "-rd",
            f"input={os.path.abspath(gds_path)}",
            "-rd",
            "tables=main",
            "-rd",
            "run_mode=flat",
            "-rd",
            "threads=1",
            "-rd",
            f"report={report}",
        ]
        if cell_name:
            argv += ["-rd", f"topcell={cell_name}"]
        start = time.monotonic()
        st = run_tool(
            "klayout",
            argv,
            stage="klayout_drc",
            workdir=workdir,
            timeout=timeout or _config.tool_timeout("klayout"),
        )
        res.elapsed, res.log_path = time.monotonic() - start, st.get("log")
        blob = st.get("output", "")
        markers = (
            "FEOL enabled: true",
            "BEOL enabled: true",
            "OFFGRID enabled: true",
            "KLayout DRC run for tables 'main' completed in",
        )
        if (
            st["status"] in ("TIMEOUT", "ERROR")
            or st.get("returncode") != 0
            or not all(m in blob for m in markers)
        ):
            res.status, res.message = DRCStatus.ERROR, "Incomplete IHP DRC. " + _first_error(blob)
            return res
        try:
            res.violations, res.rules = parse_lyrdb(report)
        except Exception as exc:
            res.status, res.message = DRCStatus.ERROR, f"Invalid IHP DRC report: {exc}"
            return res
        res.report_path = report
        res.raw["reports"] = [report]
        res.status = DRCStatus.FAIL if res.violations else DRCStatus.CLEAN
        return res

    def _run_sky130(self, cfg, gds_path, cell_name, workdir, timeout) -> DRCResult:
        """Run ``sky130A_mr.drc``; the result is only trusted if the deck finished.

            klayout -b -r sky130A_mr.drc -rd input=<gds> -rd top_cell=<cell>
                    -rd report=<out.lyrdb> -rd feol=true -rd beol=true
                    -rd offgrid=true -rd seal=false -rd floating_met=false
                    -rd sram_exclude=false -rd thr=<n>

        This deck names its top cell ``top_cell`` (GF180 uses ``topcell``) and
        has no variant/decks/run_mode switches. It never calls ``exit``, so
        the report database is the verdict -- but KLayout also writes an empty
        database when the script dies early, so a clean verdict additionally
        needs: exit 0, a parsable report, the deck's closing ``release`` line
        and feol/beol echoed as true. Anything less is ERROR.

        The deck is hierarchical (``deep``). A deep FAIL is re-run flat with a
        run-local copy of the deck and reconciled like GF180
        (:meth:`_deep_flat_signoff`); see :meth:`_run_sky130_deck`.
        """
        deck = sky130_klayout_deck(cfg)
        res = DRCResult(engine=self.name, gds_path=gds_path, gds_sha256=_digest(gds_path), deck=deck or "")
        res.deck_config = {
            "family": "sky130",
            "pdk": cfg.pdk,
            "deck": deck,
            "enabled": list(SKY130_ENABLED),
            "disabled": list(SKY130_DISABLED),
        }
        ok, why = self.available()
        if not ok:
            res.status, res.message = DRCStatus.NOT_CONFIGURED, why
            return res
        info = _config.resolve_klayout()
        res.tool, res.tool_version = info.path or "", info.version_string
        os.makedirs(workdir, exist_ok=True)
        res.deck_config.update(
            modes=["deep"], klayout_version=info.version_string, installed_deck_sha256=_file_sha256(deck)
        )
        flat_deck: Dict[str, object] = {}

        def run(r, mode):
            if mode == "deep":
                return self._run_sky130_deck(r, info, deck, gds_path, cell_name, workdir, timeout, "deep")
            copy, why = self._sky130_flat_deck(deck, workdir, flat_deck)
            if copy is None:  # flat not run: the deep FAIL stands
                r.status, r.message = DRCStatus.ERROR, why
                return r
            r.deck = copy
            return self._run_sky130_deck(r, info, copy, gds_path, cell_name, workdir, timeout, "flat")

        res = self._deep_flat_signoff(res, info, run)
        if flat_deck and isinstance(res.raw.get("flat_run"), dict):
            res.raw["flat_run"].update(
                {k: v for k, v in flat_deck.items() if k != "flat_deck"}, deck=flat_deck.get("flat_deck")
            )
            res.deck_config = dict(
                res.deck_config,
                flat_deck=flat_deck.get("flat_deck"),
                flat_deck_sha256=flat_deck.get("deck_sha256"),
                installed_deck_sha256=flat_deck.get("installed_deck_sha256"),
            )
        return res

    def _sky130_flat_deck(self, deck, workdir, out: Dict[str, object]):
        """Write the run-local flat copy of the sky130A deck; ``(path, why)``.

        The deck selects hierarchical mode with exactly one line ``deep`` and
        has no switch for it, so the copy replaces that one line with ``flat``.
        When the line does not occur exactly once the copy is not made
        (``path`` is ``None``) and the caller keeps the deep FAIL. The installed
        deck is only read. ``out`` receives the paths and sha256 digests.
        """
        out["installed_deck_sha256"] = _file_sha256(deck)
        try:
            text = Path(deck).read_text()
        except OSError as e:
            return None, f"could not read the installed sky130A deck: {e}"
        n = len(re.findall(r"(?m)^deep[ \t]*$", text))
        if n != 1:
            return None, (
                f"the installed sky130A deck has {n} line(s) matching '^deep$' "
                f"(exactly 1 is needed to make a flat copy), so no flat re-run "
                f"was made"
            )
        copy = os.path.join(workdir, "sky130A_mr.flat.drc")
        Path(copy).write_text(re.sub(r"(?m)^deep[ \t]*$", "flat", text))
        out.update(flat_deck=copy, deck_sha256=_file_sha256(copy))
        return copy, ""

    def _run_sky130_deck(self, res, info, deck, gds_path, cell_name, workdir, timeout, mode):
        """One run of a sky130A deck (the installed one for ``deep``, the copy for ``flat``)."""
        from mg.checks import run_tool

        suffix = "" if mode == "deep" else f".{mode}"
        report = os.path.join(workdir, f"{cell_name}.klayout{suffix}.lyrdb")
        if os.path.exists(report):
            os.remove(report)  # a stale report must never be read as this run's
        thr = os.environ.get("MG_KLAYOUT_THREADS", "1")
        thr = thr if thr.isdigit() and int(thr) > 0 else str(min(4, os.cpu_count() or 1))
        argv = [
            info.path,
            "-b",
            "-r",
            deck,
            "-rd",
            f"input={os.path.abspath(gds_path)}",
            "-rd",
            f"top_cell={cell_name}",
            "-rd",
            f"report={report}",
            "-rd",
            "feol=true",
            "-rd",
            "beol=true",
            "-rd",
            "offgrid=true",
            "-rd",
            "seal=false",
            "-rd",
            "floating_met=false",
            "-rd",
            "sram_exclude=false",
            "-rd",
            f"thr={thr}",
        ]
        t0 = time.time()
        st = run_tool(
            "klayout",
            argv,
            stage="klayout_drc" if mode == "deep" else f"klayout_drc_{mode}",
            workdir=workdir,
            timeout=timeout or _config.tool_timeout("klayout"),
        )
        res.elapsed = time.time() - t0
        res.log_path = st.get("log")
        blob = st.get("output", "") or ""
        if st["status"] in ("TIMEOUT", "ERROR"):
            res.status = DRCStatus.ERROR
            res.message = st.get("message", f"KLayout {st['status'].lower()}")
            return res
        if st.get("returncode") not in (0, None):
            res.status = DRCStatus.ERROR
            res.message = f"KLayout exited {st.get('returncode')} running the sky130A deck. " + _first_error(
                blob
            )
            return res
        if not os.path.isfile(report):
            res.status = DRCStatus.ERROR
            res.message = (
                "KLayout produced no report database -- the layout "
                "was probably not read. " + _first_error(blob)
            )
            return res
        missing = [
            m
            for m in (r"(?m)^\s*feol:\s*true\b", r"(?m)^\s*beol:\s*true\b", r"(?m)^release\s+\S+")
            if not re.search(m, blob)
        ]
        if missing:
            res.status = DRCStatus.ERROR
            res.message = (
                "the sky130A deck did not run to completion (its "
                "switch echo or closing 'release' line is missing "
                "from the output). " + _first_error(blob)
            )
            return res
        try:
            violations, rules = parse_lyrdb(report)
        except Exception as e:  # noqa: BLE001
            res.status = DRCStatus.ERROR
            res.message = f"could not parse {os.path.basename(report)}: {e}"
            return res
        res.report_path = report
        res.raw["reports"] = [report]
        res.violations, res.rules = violations, rules
        res.status = DRCStatus.CLEAN if violations == 0 else DRCStatus.FAIL
        return res

    def _mim_config(self, res, cfg, gds_path, cell_name):
        """Deck configuration for a layout with a Metal2/Metal3 MIM, else ``None``.

        Sets ``res`` to ERROR when the layout cannot be signed off with one
        configuration (mixed M2/M3 and M4/M5 plates). Layouts without an M2/M3
        MIM return before anything else here runs, so they are verified
        exactly as before.
        """
        if (cfg.pdk or "").lower() != "gf180mcud":
            return None
        try:
            stacks = _mim_m2m3.detect_cap_stacks(gds_path, cell_name)
            res.raw["mim_stacks"] = stacks
            if not stacks.get("m2m3"):
                return None
            from mg import pdk_profile

            return _mim_m2m3.deck_config(pdk_profile.load(cfg.pdk), stacks)
        except Exception as exc:  # noqa: BLE001
            res.status = DRCStatus.ERROR
            res.message = f"MIM stack check: {type(exc).__name__}: {exc}"
            return None

    def _run_mim_a(self, res, mim, cfg, info, gds_path, cell_name, workdir, timeout):
        """Sign off an M2/M3 MIM layout: foundry MIM option A, every mode.

        The verdict is only as good as the configuration, so it is stated in
        ``deck_config`` and the layout must be clean in *each* mode (deep and
        flat: an earlier finding is that either can see what the other misses).
        Variant D / MIM option B is never used here: its MIMTM.3 requires a
        Metal4 bottom plate and would fail every M2/M3 capacitor.
        """
        res.raw["mim_a"] = True
        # An explicit MG_KLAYOUT_DECK is never trusted to carry the MIM option
        # switch (it may be any deck), so it cannot sign off option A. Otherwise
        # the installed monolithic deck (open_pdks 2fdf40d5 and later, variant F
        # is one of its presets) is used, else the split runner of earlier
        # releases (run_drc.py --variant=F).
        deck = None if deck_is_monolithic() else klayout_deck(cfg)
        runner = None if (deck or deck_is_monolithic()) else foundry_runner(cfg)
        if not deck and not runner:
            res.status = DRCStatus.NOT_CONFIGURED
            res.message = (
                "an M2/M3 MIM layout is signed off with the installed foundry "
                "deck at variant=F (gf180mcu.drc -rd variant=F, or the split "
                "runner run_drc.py --variant=F); neither was usable, and an "
                "explicit MG_KLAYOUT_DECK has no MIM option A switch that "
                "MG can set"
            )
            res.deck_config = dict(mim, status="not run")
            return res
        entry = deck or runner

        def run_mode(sub, mode):
            if deck:
                # explicit values as well as the preset, so a changed preset
                # cannot silently change the sign-off configuration
                extra = tuple((k, mim[k]) for k in ("metal_top", "mim_option", "metal_level") if mim.get(k))
                return self._run_deck(
                    sub,
                    deck,
                    info,
                    mim["variant"],
                    gds_path,
                    cell_name,
                    workdir,
                    timeout,
                    mode=mode,
                    extra_rd=extra,
                )
            return self._run_foundry(
                sub, runner, info, mim["variant"], gds_path, cell_name, workdir, timeout, mode=mode
            )

        parts = []
        for mode in mim.get("modes", ["deep", "flat"]):
            sub = DRCResult(
                engine=self.name,
                gds_path=res.gds_path,
                gds_sha256=res.gds_sha256,
                deck=res.deck,
                tool=res.tool,
                tool_version=res.tool_version,
            )
            sub.raw.update(res.raw)
            run_mode(sub, mode)
            parts.append((mode, sub))
        res.elapsed = sum(p.elapsed for _, p in parts)
        res.deck = entry
        res.log_path = parts[0][1].log_path
        res.report_path = parts[0][1].report_path
        res.rules = {}
        for mode, p in parts:
            for rule, n in p.rules.items():
                res.rules[rule] = max(res.rules.get(rule, 0), n)
        res.violations = sum(max(p.violations, 0) for _, p in parts)
        res.raw["mode_results"] = {
            m: {
                "status": p.status,
                "violations": p.violations,
                "report": p.report_path,
                "log": p.log_path,
                "message": p.message,
                "tables": p.raw.get("tables"),
            }
            for m, p in parts
        }
        bad = [m for m, p in parts if not p.conclusive]
        failed = [m for m, p in parts if p.status == DRCStatus.FAIL]
        if bad:
            res.status = DRCStatus.ERROR
            res.message = "; ".join(f"{m}: {p.message}" for m, p in parts if not p.conclusive)
            res.raw["deck_error"] = next(
                (p.raw["deck_error"] for m, p in parts if p.raw.get("deck_error")), None
            )
        elif failed:
            res.status = DRCStatus.FAIL
        else:
            res.status = DRCStatus.CLEAN
        res.deck_config = dict(
            mim,
            deck=entry,
            deck_kind="monolithic" if deck else "split_runner",
            deck_sha256=_deck_digest(entry),
            stacks=res.raw.get("mim_stacks"),
            decks=self.decks,
            per_mode={m: {"status": p.status, "violations": p.violations} for m, p in parts},
            statement=(
                "foundry KLayout deck, variant %s (%s metal, MIM option %s, %s), "
                "modes %s. NOT a variant D / MIM option B verdict: variant D "
                "cannot accept a Metal2/Metal3 MIM (MIMTM.3)"
                % (
                    mim["variant"],
                    mim.get("metal_top"),
                    mim["mim_option"],
                    mim.get("metal_level"),
                    "+".join(mim.get("modes", [])),
                )
            ),
        )
        return res

    def _run_foundry_signoff(self, res, runner, info, variant, gds_path, cell_name, workdir, timeout):
        """Foundry sign-off: deep run, and a flat re-run when deep reports violations.

        KLayout's deep (hierarchical) mode can report markers that the flat run
        of the same deck on the same GDS does not (observed: DF.6_MV, PL.5a_MV,
        PL.5b_MV inside unmodified foundry standard cells). The flat run decides
        only for deep-only markers that sit in the PDK's own library cells (name
        prefixes from the profile's ``foundry_cell_prefixes``, never the top
        cell). Those are recorded as ``raw["deep_discrepancy"]`` (per rule:
        deep/flat counts and the cells holding the deep-only markers), which the
        agent layer turns into a KLAYOUT_DEEP_DISCREPANCY warning. A deep-only
        marker in the top cell or in any other (designer) cell, or one whose cell
        cannot be read from the deep report, keeps the deep FAIL
        (``verdict_kept: "deep"``). Flat violations stay violations. If the flat
        run cannot reach a verdict the deep FAIL is kept and the reason is
        stated: there is never a PASS without a flat result.
        """

        def run(r, mode):
            return self._run_foundry(
                r, runner, info, variant, gds_path, cell_name, workdir, timeout, mode=mode
            )

        return self._deep_flat_signoff(res, info, run)

    def _deep_flat_signoff(self, res, info, run):
        """Deep run, flat re-run on FAIL, and the deep/flat reconciliation (GF180 and sky130A).

        ``run(result, mode)`` fills a :class:`DRCResult` from one KLayout run in
        ``mode`` ("deep" or "flat"); a flat run that cannot start reports ERROR
        with its reason. The policy is the one documented on
        :meth:`_run_foundry_signoff`.
        """
        run(res, "deep")
        res.raw["run_modes"] = ["deep"]
        res.raw["klayout_version"] = info.version_string
        if res.deck_config is not None:
            res.deck_config = dict(res.deck_config, klayout_version=info.version_string)
        if res.status != DRCStatus.FAIL:
            return res
        deep = {
            "status": res.status,
            "violations": res.violations,
            "rules": dict(res.rules),
            "report": res.report_path,
            "reports": list(res.raw.get("reports") or []),
            "log": res.log_path,
        }
        flat = DRCResult(
            engine=self.name,
            gds_path=res.gds_path,
            gds_sha256=res.gds_sha256,
            deck=res.deck,
            tool=res.tool,
            tool_version=res.tool_version,
        )
        flat.raw.update(
            {
                k: v
                for k, v in res.raw.items()
                if k not in ("reports", "run_modes", "scratch", "tables", "passes", "deck_error")
            }
        )
        run(flat, "flat")
        res.raw["run_modes"] = ["deep", "flat"]
        res.raw["deep_run"] = deep
        res.raw["flat_run"] = {
            "status": flat.status,
            "violations": flat.violations,
            "rules": dict(flat.rules),
            "report": flat.report_path,
            "log": flat.log_path,
            "message": flat.message,
            "deck_error": flat.raw.get("deck_error"),
            "passes": flat.raw.get("passes"),
        }
        if res.deck_config is not None:
            res.deck_config = dict(
                res.deck_config, modes=["deep", "flat"], verdict_mode="flat" if flat.conclusive else "deep"
            )
        if not flat.conclusive:
            # Never PASS without the flat result: the deep FAIL stands.
            res.message = (
                f"deep mode reported {deep['violations']} violation(s); the flat "
                f"re-run of the same deck could not reach a verdict "
                f"({flat.status}: {flat.message or 'no message'}), so the deep "
                f"FAIL is kept"
            )
            res.raw["flat_run"]["verdict_kept"] = "deep"
            return res
        only_deep = _deep_only_by_cell(deep, flat.rules, _foundry_prefixes())
        designer = {r: d for r, d in only_deep.items() if d["designer_deep_only"]}
        if only_deep:
            res.raw["deep_discrepancy"] = {
                "rules": only_deep,
                "deep_violations": deep["violations"],
                "flat_violations": flat.violations,
                "deep_report": deep["report"],
                "deep_log": deep["log"],
                "flat_report": flat.report_path,
                "klayout_version": info.version_string,
                "designer_cells": sorted({c for d in designer.values() for c in d["designer_cells"]}),
                "verdict_kept": "deep" if designer else "flat",
            }
        if designer:
            # deep-only markers outside foundry library cells: the deep FAIL stands
            names = "; ".join(
                f"{r}: {sum(d['designer_cells'].values())} marker(s) in "
                + ", ".join(sorted(d["designer_cells"]))
                for r, d in designer.items()
            )
            res.message = (
                f"deep mode reported {deep['violations']} violation(s); the flat "
                f"re-run did not reproduce some of them and they are not in "
                f"foundry library cells ({names}), so the deep FAIL is kept"
            )
            res.raw["flat_run"]["verdict_kept"] = "deep"
            if res.deck_config is not None:
                res.deck_config = dict(res.deck_config, verdict_mode="deep")
            return res
        res.status, res.violations, res.rules = flat.status, flat.violations, dict(flat.rules)
        res.report_path, res.log_path = flat.report_path, flat.log_path
        res.raw["reports"] = list(flat.raw.get("reports") or [])
        res.raw.update({k: flat.raw.get(k) for k in ("scratch", "tables") if k in flat.raw})
        res.message = flat.message
        return res

    def _run_foundry(self, res, runner, info, variant, gds_path, cell_name, workdir, timeout, mode='deep'):
        """Run the official generator/runner without changing the installed PDK.

        That runner internally builds shell commands. Only fixed safe paths
        and a validated top-cell name reach its shell; the original input may
        have arbitrary filesystem characters. Scratch evidence is retained.
        """
        from mg.checks import run_tool

        res.deck = runner
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.]*', cell_name):
            res.status, res.message = DRCStatus.ERROR, 'foundry runner requires a shell-safe top-cell name'
            return res
        tables_dir = Path(runner).parent / 'rule_decks'
        available = {p.stem for p in tables_dir.glob('*.drc')} - {
            'main',
            'tail',
            'layers_def',
            'antenna',
            'density',
        }
        tokens = self.decks.split(',')
        selected = set(available) if 'all' in tokens else set()
        density = 'all' in tokens or 'density' in tokens
        for token in tokens:
            remove = token.startswith('-')
            name = token.lstrip('-')
            if name in ('all', 'density'):
                if name == 'density' and remove:
                    density = False
                continue
            names = {'dummy_exclude'} if name == 'dummy' else {name}
            if not names <= available:
                res.status, res.message = DRCStatus.NOT_CONFIGURED, f'unsupported foundry rule scope: {token}'
                return res
            selected.difference_update(names) if remove else selected.update(names)
        if not selected:
            res.status, res.message = DRCStatus.NOT_CONFIGURED, 'foundry rule scope contains no rule tables'
            return res
        # /tmp is intentional: official run_drc.py interpolates absolute paths
        # without quoting. Never interpolate a user-supplied output directory.
        scratch = Path(tempfile.mkdtemp(prefix='mg-foundry-'))
        shutil.copyfile(gds_path, scratch / 'input.gds')
        bindir = scratch / 'bin'
        bindir.mkdir()
        shim = bindir / 'klayout'
        shim.write_text(
            '#!/bin/sh\nfor arg in "$@"; do\ncase "$arg" in\n*/main.drc) exec '
            + shlex.quote(str(info.path))
            + ' "$@" -rd table_name=main;;\nesac\ndone\nexec '
            + shlex.quote(str(info.path))
            + ' "$@"\n'
        )
        shim.chmod(0o700)
        env = os.environ.copy()
        env['PATH'] = str(bindir) + os.pathsep + env.get('PATH', '')
        argv = [
            sys.executable,
            runner,
            '--path=' + str(scratch / 'input.gds'),
            '--variant=' + variant,
            '--mp=1',
            '--thr=1',
            '--run_mode=' + mode,
            '--topcell=' + cell_name,
            '--run_dir=' + str(scratch),
        ]
        # The pinned shim supplies table_name=main for the combined official
        # multi-table deck; the runner otherwise uses its first table name.
        argv.extend('--table=' + table for table in sorted(selected))
        if density:
            argv.append('--density')
        res.raw.update(runner=runner, tables=sorted(selected), scratch=str(scratch))
        started = time.time()
        st = run_tool(
            'klayout',
            argv,
            stage='klayout_drc',
            workdir=str(scratch),
            timeout=timeout or _config.tool_timeout('klayout'),
            env=env,
        )
        res.elapsed = time.time() - started
        destination = Path(workdir) / scratch.name
        shutil.copytree(scratch, destination)
        res.log_path = str(destination / Path(st['log']).relative_to(scratch)) if st.get('log') else None
        reports = [destination / ('input_' + sorted(selected)[0] + '.lyrdb')]
        if density:
            reports.append(destination / 'input_density.lyrdb')
        res.raw['reports'] = [str(p) for p in reports]
        if st.get('status') in ('TIMEOUT', 'ERROR'):
            res.status, res.message = DRCStatus.ERROR, st.get('message', 'foundry runner failed')
            return res
        try:
            count, rules = 0, {}
            for report in reports:
                database = ET.parse(report).getroot()
                if database.tag != 'report-database' or database.find('items') is None:
                    raise ValueError('not a complete KLayout report database')
                if database.findtext('top-cell') != cell_name:
                    raise ValueError('report top cell differs from the requested cell')
                n, breakdown = parse_lyrdb(str(report))
                count += n
                for rule, value in breakdown.items():
                    rules[rule] = rules.get(rule, 0) + value
        except (OSError, ValueError, ET.ParseError) as exc:
            res.status, res.message = DRCStatus.ERROR, f'foundry report unavailable or malformed: {exc}'
            return res
        res.report_path = str(reports[0])
        res.violations, res.rules = count, rules
        res.status = DRCStatus.FAIL if count else DRCStatus.CLEAN
        if not count and st.get('returncode') not in (None, 0):
            res.status, res.message = DRCStatus.ERROR, 'foundry runner exited nonzero with empty reports'
        if _digest(gds_path) != res.gds_sha256:
            res.status, res.message = DRCStatus.ERROR, 'GDS changed during foundry sign-off'
        return res


def deck_is_monolithic() -> bool:
    """True when MG_KLAYOUT_DECK replaces the split foundry runner."""
    return bool(os.environ.get("MG_KLAYOUT_DECK"))


def _first_error(blob: str) -> str:
    for line in (blob or "").splitlines():
        low = line.lower()
        if any(k in low for k in ("error", "cannot", "unable", "no such", "not found", "abort")):
            return line.strip()[:180]
    return ""


def _split_antenna(decks: str):
    """``(main_selection, antenna_selection)`` or ``None`` when no split applies.

    The main pass keeps the caller's selection and adds ``-antenna``; the
    antenna pass is ``antenna`` alone (it is not tagged density or dummy, so the
    caller's exclusions of those need no repeating). No split when the caller
    already excludes antenna or selects nothing that could include it.
    """
    tokens = [x.strip() for x in (decks or "").split(",") if x.strip()]
    if "-antenna" in tokens or not ({"all", "antenna", "feol"} & set(tokens)):
        return None
    return ",".join(tokens + ["-antenna"]), "antenna"


_DECK_ERROR_LINE = re.compile(r"^\s*ERROR\b[: ]|RuntimeError", re.M)
_RULE_LINE = re.compile(r"Executing rule\s+(\S+)")


def deck_failure(blob: str, returncode, *, mode: str = "", log: Optional[str] = None):
    """Describe a KLayout deck run that did not finish, or ``None`` when it did.

    A run did not finish if it exited non-zero or its log has an ``ERROR:`` line
    or a RuntimeError. Returns the ``KLAYOUT_DECK_ERROR`` record: the first error
    text, the last rule the deck announced, the exit code and the log.
    """
    text = blob or ""
    errors = [line_text.strip() for line_text in text.splitlines() if _DECK_ERROR_LINE.search(line_text)]
    if not errors and returncode in (0, None):
        return None
    rules = _RULE_LINE.findall(text)
    last = rules[-1] if rules else None
    first = errors[0][:240] if errors else f"KLayout exited {returncode}"
    return {
        "code": "KLAYOUT_DECK_ERROR",
        "mode": mode,
        "exit": returncode,
        "error": first,
        "last_rule": last,
        "rules_executed": len(rules),
        "log": log,
        "message": (
            f"KLayout {mode} run did not finish ({first}"
            + (f"; last rule executed: {last}" if last else "")
            + (f"; exit {returncode}" if returncode not in (0, None) else "")
            + "): no verdict"
        ),
    }


def merge_lyrdb(paths, out) -> str:
    """Merge KLayout report databases of one layout into ``out``.

    Tags, categories and cells are united by name; items are concatenated. The
    first report supplies the header (top cell, generator).
    """
    docs = [ET.parse(p).getroot() for p in paths]
    base = docs[0]
    for other in docs[1:]:
        if other.findtext("top-cell") != base.findtext("top-cell"):
            raise ValueError("reports have different top cells")
        for section, key in (("tags", "tag"), ("categories", "category"), ("cells", "cell")):
            target = base.find(section)
            source = other.find(section)
            if source is None:
                continue
            if target is None:
                base.append(source)
                continue
            known = {c.findtext("name") for c in target.findall(key)}
            for child in source.findall(key):
                if child.findtext("name") not in known:
                    target.append(child)
        items, more = base.find("items"), other.find("items")
        if more is not None:
            if items is None:
                base.append(more)
            else:
                items.extend(list(more))
    ET.ElementTree(base).write(out, encoding="utf-8", xml_declaration=True)
    return str(out)


def parse_lyrdb(path: str) -> tuple:
    """Read a KLayout RDB. Returns (violation_count, {rule: count}).

    The RDB groups items by category; the category name is the rule. Parsed
    with the stdlib so no KLayout Python module is required to read a result
    produced by the executable.
    """
    rules: Dict[str, int] = {}
    total = 0
    # Categories can nest (parent/child); the leaf carries the rule name.
    tree = ET.parse(path)
    root = tree.getroot()
    for item in root.iter("item"):
        cat = item.findtext("category") or ""
        cat = cat.strip().strip("'\"")
        if "/" in cat:
            cat = cat.rsplit("/", 1)[-1]
        rules[cat or "unnamed"] = rules.get(cat or "unnamed", 0) + 1
        total += 1
    return total, rules


_ENGINES = {"magic": MagicDRC, "klayout": KLayoutDRC}


def get_engine(name: str, **kw) -> DRCEngine:
    try:
        return _ENGINES[name](**kw)
    except KeyError:
        raise ValueError(f"unknown DRC engine {name!r}; expected one of {sorted(_ENGINES)}")


# ── reconciliation ────────────────────────────────────────────────────


def reconcile(
    results: Sequence[DRCResult], *, primary: str = "klayout", require: Sequence[str] = ("magic", "klayout")
) -> DRCSignoff:
    """Combine engine results into one sign-off verdict.

    Policy, in order:

    ==============================  ==========================
    Any required engine ERROR        ``ERROR``
    Any required engine missing      ``CONFIGURATION_FAILURE``
    Primary (KLayout) FAIL           ``FAIL``
    Secondary FAIL, primary CLEAN    ``DRC_DISAGREEMENT``
    All CLEAN                        ``PASS``
    ==============================  ==========================

    A disagreement is *not* a pass. The two decks are different
    implementations, so Magic finding something KLayout did not is a reason to
    investigate, not to overrule Magic with the more convenient answer.
    """
    s = DRCSignoff(results=list(results))
    by = {r.engine: r for r in results}
    s.primary = by.get(primary)
    for r in results:
        if r.gds_sha256:
            s.gds_sha256 = r.gds_sha256
            break

    # All engines must have looked at the same layout.
    shas = {r.gds_sha256 for r in results if r.gds_sha256}
    if len(shas) > 1:
        s.verdict = SignoffVerdict.ERROR
        s.reason = (
            "the engines ran on different GDS revisions "
            f"({', '.join(sorted(shas))}) — results are not comparable"
        )
        return s

    missing = [e for e in require if e not in by]
    unconfigured = [r.engine for r in results if r.status == DRCStatus.NOT_CONFIGURED and r.engine in require]
    if missing or unconfigured:
        s.verdict = SignoffVerdict.NOT_CONFIGURED
        names = missing + unconfigured
        detail = "; ".join(by[e].message for e in unconfigured if by.get(e) and by[e].message)
        s.reason = (
            f"required DRC engine(s) unavailable: {', '.join(names)}."
            + (f" {detail}" if detail else "")
            + " Full sign-off needs every configured engine."
        )
        return s

    errored = [r for r in results if r.status == DRCStatus.ERROR and r.engine in require]
    if errored:
        s.verdict = SignoffVerdict.ERROR
        s.reason = (
            "; ".join(f"{r.engine}: {r.message}" for r in errored)
            + " — an engine that could not reach a verdict is not a pass"
        )
        return s

    prim = by.get(primary)
    if prim is not None and prim.status == DRCStatus.FAIL:
        s.verdict = SignoffVerdict.FAIL
        s.reason = f"{primary} sign-off DRC failed with {prim.violations} violation(s)"
        return s

    others_failed = [r for r in results if r.engine != primary and r.status == DRCStatus.FAIL]
    if others_failed:
        s.verdict = SignoffVerdict.DISAGREEMENT
        names = ", ".join(r.engine for r in others_failed)
        s.reason = (
            f"{names} reported violations while {primary} did not. "
            f"The decks are different implementations, so this needs "
            f"investigation — it is not a pass."
        )
        return s

    if all(r.status == DRCStatus.CLEAN for r in results if r.engine in require):
        s.verdict = SignoffVerdict.PASS
        s.reason = "all configured DRC engines report clean"
        return s

    s.verdict = SignoffVerdict.ERROR
    s.reason = "inconclusive DRC result"
    return s


def run_dual_drc(
    gds_path: str,
    cell_name: Optional[str] = None,
    workdir: Optional[str] = None,
    *,
    engines: Sequence[str] = ("magic", "klayout"),
    primary: str = "klayout",
    require: Optional[Sequence[str]] = None,
    timeout: Optional[int] = None,
    decks: Optional[str] = None,
    verbosity: int = 1,
) -> DRCSignoff:
    """Run every engine on the same GDS and reconcile the verdicts.

    ``decks`` selects the KLayout rule scope; the default is cell-level
    (:data:`CELL_DECKS`). Pass ``decks=CHIP_DECKS`` for an assembled die.
    """
    gds_path = os.path.abspath(gds_path)
    cell = cell_name or os.path.splitext(os.path.basename(gds_path))[0]
    wd = os.path.abspath(workdir or os.path.dirname(gds_path) or ".")
    ver_dir = os.path.join(wd, "verification")
    os.makedirs(ver_dir, exist_ok=True)

    results = []
    for name in engines:
        eng = get_engine(name, decks=decks) if name == "klayout" else get_engine(name)
        r = eng.run(gds_path, cell, ver_dir, timeout=timeout)
        results.append(r)
        if verbosity >= 1:
            print(f"  [DRC] {r.summary()}")

    s = reconcile(results, primary=primary, require=require if require is not None else engines)
    if verbosity >= 1:
        print(f"  [DRC] sign-off: {s.verdict} — {s.reason}")
    try:
        import json

        with open(os.path.join(ver_dir, "drc_summary.json"), "w") as f:
            json.dump(s.as_dict(), f, indent=2, default=str)
            f.write("\n")
    except OSError:
        pass
    return s
