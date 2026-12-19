#!/usr/bin/env python3
"""Qualify an explicit PDK overlay (``pdk_path``) through the whole flow.

The overlay is a directory named ``gf180mcuD`` that mirrors the installed
PDK through symlinks, except for ONE file (``libs.tech/magic/gf180mcuD.magicrc``)
which is copied and given a harmless Tcl comment line, so its hash differs.
The installed PDK is never written.

For each netlist the flow runs twice: once with the installed PDK and once
with ``pdk_path=<overlay>``. The overlay runs are checked for:

* ``all_pass`` is True;
* every ``pdk_resolved`` file lies inside the overlay;
* only the modified file's hash differs from the installed run;
* the Magic DRC, LVS and PEX logs reference the overlay tree and not the
  installed copy of the modified file;
* a PEX netlist exists and a post-layout simulation of it through
  ``scripts/mg sim run --pdk-path`` returns PASS;
* PDK / PDKPATH / PDK_ROOT / STD_CELL_LIBRARY are unchanged after the calls;
* canonical GDS geometry is identical to the installed run.

Usage::

    .venv/bin/python scripts/qualify_pdk_overlay.py [--cases inverter,rc_filter]

Prints one ``QUALIFY_SUMMARY {json}`` line and exits 0 only if every check held.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from mg import pdk_profile  # noqa: E402
from mg.geometry_hash import canonical_gds_hash  # noqa: E402

PDK = "gf180mcuD"
MAGICRC_REL = "libs.tech/magic/gf180mcuD.magicrc"  # Magic extraction input
NETGEN_REL = "libs.tech/netgen/gf180mcuD_setup.tcl"  # LVS setup, see src/mg/checks.py:1341
ENV_KEYS = ("PDK_ROOT", "PDK", "PDKPATH", "STD_CELL_LIBRARY")
CASES = {
    "inverter": REPO / "tests" / "netlists" / "inverter.spice",
    "rc_filter": REPO / "tests" / "netlists" / "rc_filter.spice",
}
SIM_SUPPLIES = {"vdd": 3.3, "vss": 0}
SIM_SOURCES = {"in": 0}
STAGE_KEYWORDS = {"drc": ("drc",), "lvs": ("lvs", "netgen"), "pex": ("pex", "ext")}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mirror(src: Path, dst: Path, markers: dict, prefix: str = "") -> None:
    """Symlink every entry of ``src`` into ``dst``; copy only the marked files.

    ``markers`` maps a PDK-relative POSIX path to the bytes appended to its copy.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for child in sorted(src.iterdir()):
        rel = f"{prefix}{child.name}"
        target = dst / child.name
        if rel in markers and child.is_file():
            target.write_bytes(child.read_bytes() + markers[rel])
            continue
        if child.is_dir() and any(m.startswith(rel + "/") for m in markers):
            mirror(child, target, markers, rel + "/")
            continue
        os.symlink(child, target)


def build_overlay(installed_root: Path, overlay_root: Path, markers: dict) -> None:
    if overlay_root.exists():
        raise FileExistsError(f"overlay directory already exists: {overlay_root}")
    mirror(installed_root, overlay_root, markers)


def generated_lvs_setup(outdir: Path) -> Path | None:
    """The netgen setup netgen actually read: written by checks.run_lvs."""
    return next(iter(sorted(outdir.rglob("lvs_custom_setup.tcl"))), None)


def env_snapshot() -> dict:
    return {key: os.environ.get(key) for key in ENV_KEYS}


def stage_text(result: dict, outdir: Path, stage: str) -> str:
    """In-memory log of a stage plus any log file in the run dir named for it."""
    parts = [str((result.get(stage) or {}).get("log", ""))]
    for path in sorted(outdir.rglob("*")):
        if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
            continue
        if any(key in path.name.lower() for key in STAGE_KEYWORDS[stage]):
            parts.append(path.read_text(errors="ignore"))
    return "\n".join(parts)


def run_flow(netlist_text: str, outdir: Path, pdk_path: Path | None) -> dict:
    from mg import pipeline

    outdir.mkdir(parents=True, exist_ok=True)
    kwargs = {"outdir": str(outdir), "pdk": PDK}
    if pdk_path is not None:
        kwargs["pdk_path"] = str(pdk_path)
    return pipeline.spice_to_gds_with_checks(netlist_text, **kwargs)


def post_layout_sim(pex_path: str, overlay_root: Path) -> dict:
    cmd = [
        str(REPO / "scripts" / "mg"),
        "sim",
        "run",
        "--netlist",
        pex_path,
        "--pdk",
        PDK,
        "--pdk-path",
        str(overlay_root),
        "--analysis",
        "op",
        "--supplies",
        json.dumps(SIM_SUPPLIES),
        "--sources",
        json.dumps(SIM_SOURCES),
        "--probes",
        "out",
        "--post-layout",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=REPO)
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError:
        envelope = {
            "status": "NOT RUN",
            "summary": "no JSON envelope on stdout",
            "stderr_tail": proc.stderr[-800:],
        }
    envelope["exit_code"] = proc.returncode
    return envelope


def provenance_files(resolved):
    """Include both split Magic technology files and foundry deck dependencies."""
    for value in resolved["files"].values():
        if isinstance(value, list):
            yield from value
        elif value is not None:
            yield value


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--cases", default="inverter,rc_filter")
    parser.add_argument("--run-root", default=None, help="default: ~/mg/pdk-overlay-flow/<timestamp>")
    args = parser.parse_args(argv)
    cases = [c.strip() for c in args.cases.split(",") if c.strip()]
    unknown = [c for c in cases if c not in CASES]
    if unknown:
        parser.error(f"unknown case(s) {unknown}; choose from {sorted(CASES)}")

    os.environ.setdefault("MG_KLAYOUT_THREADS", "1")
    # An outside deck override would make the installed and overlay runs
    # sign off with different trees; drop it for both and record that.
    removed_deck = os.environ.pop("MG_KLAYOUT_DECK", None)

    stamp = time.strftime("%Y%m%dT%H%M%S")
    run_root = (
        Path(args.run_root).expanduser() if args.run_root else Path.home() / "mg" / "pdk-overlay-flow" / stamp
    )
    run_root.mkdir(parents=True, exist_ok=False)
    overlay_root = (run_root / PDK).resolve()

    checks: list = []
    tag_stamp = run_root.name
    markers = {
        MAGICRC_REL: f"\n# mg-overlay-marker magicrc {tag_stamp}\n".encode(),
        NETGEN_REL: f"\n# mg-overlay-marker netgen {tag_stamp}\n".encode(),
    }
    modified = sorted(markers)
    lvs_marker = f"# mg-overlay-marker netgen {tag_stamp}"

    profile = pdk_profile.load(PDK)
    installed_root = profile.path().resolve()
    installed_magicrc = installed_root / MAGICRC_REL
    installed_before = {rel: sha256(installed_root / rel) for rel in modified}

    def check(name: str, ok: bool, detail=None) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    env_before = env_snapshot()
    build_overlay(installed_root, overlay_root, markers)
    validated = profile.validate_path(overlay_root)
    check("overlay_validates", validated == overlay_root, str(validated))
    check("netgen_setup_is_profile_lvs_file", profile.lvs_file_rel == NETGEN_REL, profile.lvs_file_rel)
    overlay_sha = {rel: sha256(overlay_root / rel) for rel in modified}
    check(
        "modified_file_hashes_differ",
        all(overlay_sha[rel] != installed_before[rel] for rel in modified),
        {"installed": installed_before, "overlay": overlay_sha},
    )

    cases_out = {}
    for case in cases:
        text = CASES[case].read_text()
        entry = {"installed": {}, "overlay": {}}
        try:
            r_inst = run_flow(text, run_root / "runs" / "installed" / case, None)
        except Exception as exc:  # recorded as a stage failure, never hidden
            r_inst = None
            entry["installed"]["error"] = f"{type(exc).__name__}: {exc}"
        try:
            r_ovl = run_flow(text, run_root / "runs" / "overlay" / case, overlay_root)
        except Exception as exc:
            r_ovl = None
            entry["overlay"]["error"] = f"{type(exc).__name__}: {exc}"

        check(f"{case}:installed_run_completed", r_inst is not None, entry["installed"].get("error"))
        check(f"{case}:overlay_run_completed", r_ovl is not None, entry["overlay"].get("error"))
        if r_inst is None or r_ovl is None:
            cases_out[case] = entry
            continue

        entry["installed"]["all_pass"] = r_inst.get("all_pass")
        entry["overlay"]["all_pass"] = r_ovl.get("all_pass")
        entry["overlay"]["custom_overlay"] = r_ovl["pdk_resolved"]["custom_overlay"]
        check(
            f"{case}:overlay_all_pass",
            r_ovl.get("all_pass") is True,
            {
                "drc_signoff": (r_ovl.get("drc_signoff") or {}).get("verdict"),
                "lvs": str(r_ovl.get("lvs", {}).get("status", r_ovl.get("lvs", {}).get("match")))[:200],
            },
        )
        check(f"{case}:installed_run_is_not_overlay", r_inst["pdk_resolved"]["custom_overlay"] is False)

        resolved = r_ovl["pdk_resolved"]
        outside = []
        for item in provenance_files(resolved):
            if not str(item["path"]).startswith(str(overlay_root) + os.sep):
                outside.append(item["path"])
        check(f"{case}:resolved_paths_inside_overlay", not outside, outside)

        def by_rel(res):
            out = {}
            for item in provenance_files(res["pdk_resolved"]):
                root = overlay_root if res is r_ovl else installed_root
                out[os.path.relpath(item["path"], root)] = item["sha256"]
            return out

        inst_hashes, ovl_hashes = by_rel(r_inst), by_rel(r_ovl)
        differing = sorted(
            k for k in set(inst_hashes) | set(ovl_hashes) if inst_hashes.get(k) != ovl_hashes.get(k)
        )
        check(
            f"{case}:only_modified_files_hash_differ",
            differing == modified,
            {"differing": differing, "compared": len(ovl_hashes)},
        )

        # LVS evidence: the setup netgen read is derived from the PDK netgen
        # setup (checks.run_lvs), so the overlay marker must appear there.
        ovl_setup = generated_lvs_setup(run_root / "runs" / "overlay" / case)
        ins_setup = generated_lvs_setup(run_root / "runs" / "installed" / case)
        ovl_text = ovl_setup.read_text(errors="ignore") if ovl_setup else ""
        ins_text = ins_setup.read_text(errors="ignore") if ins_setup else ""
        entry["lvs_setup"] = {
            "overlay": str(ovl_setup),
            "installed": str(ins_setup),
            "overlay_marker": lvs_marker in ovl_text,
            "installed_marker": lvs_marker in ins_text,
        }
        check(
            f"{case}:lvs_setup_contains_overlay_marker",
            ovl_setup is not None and lvs_marker in ovl_text,
            entry["lvs_setup"],
        )
        check(
            f"{case}:lvs_setup_installed_has_no_marker",
            ins_setup is not None and lvs_marker not in ins_text,
            entry["lvs_setup"],
        )

        for stage in ("drc", "pex"):
            text_log = stage_text(r_ovl, run_root / "runs" / "overlay" / case, stage)
            overlay_refs = text_log.count(str(overlay_root))
            installed_magicrc_refs = text_log.count(str(installed_magicrc))
            entry.setdefault("log_refs", {})[stage] = {
                "overlay_root": overlay_refs,
                "installed_magicrc": installed_magicrc_refs,
            }
            check(
                f"{case}:{stage}_log_references_overlay",
                overlay_refs > 0,
                {"overlay_root_mentions": overlay_refs},
            )
            check(
                f"{case}:{stage}_log_no_installed_magicrc",
                installed_magicrc_refs == 0,
                {"installed_magicrc_mentions": installed_magicrc_refs},
            )

        pex_path = (r_ovl.get("pex") or {}).get("pex_path")
        check(f"{case}:pex_netlist_produced", bool(pex_path) and Path(pex_path).is_file(), pex_path)
        if pex_path and Path(pex_path).is_file() and case == "inverter":
            sim = post_layout_sim(pex_path, overlay_root)
            entry["post_layout_sim"] = {k: sim.get(k) for k in ("status", "summary", "exit_code")}
            check(
                "inverter:post_layout_sim_pass",
                sim.get("status") == "PASS",
                {"status": sim.get("status"), "summary": str(sim.get("summary"))[:300]},
            )

        geo_inst = canonical_gds_hash(r_inst["gds_path"])
        geo_ovl = canonical_gds_hash(r_ovl["gds_path"])
        entry["canonical_geometry_sha256"] = geo_ovl
        check(
            f"{case}:canonical_geometry_identical",
            geo_inst == geo_ovl,
            {"installed": geo_inst, "overlay": geo_ovl},
        )
        cases_out[case] = entry

    env_after = env_snapshot()
    check("env_unchanged_after_calls", env_before == env_after, {"before": env_before, "after": env_after})
    installed_after = {rel: sha256(installed_root / rel) for rel in modified}
    check("installed_pdk_not_modified", installed_before == installed_after)

    failed = [c["name"] for c in checks if not c["ok"]]
    summary = {
        "status": "PASS" if not failed else "FAIL",
        "run_root": str(run_root),
        "overlay_root": str(overlay_root),
        "installed_root": str(installed_root),
        "modified_files": modified,
        "removed_MG_KLAYOUT_DECK": removed_deck is not None,
        "cases": cases_out,
        "checks_total": len(checks),
        "failed_checks": failed,
        "checks": checks,
    }
    (run_root / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print("QUALIFY_SUMMARY " + json.dumps(summary, default=str))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
