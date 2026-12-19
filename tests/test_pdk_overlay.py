"""Explicit local PDK overlays (``pdk_path``): validation, environment scope,
process isolation, pipeline forwarding and agent-surface wiring.

Overlays are built in ``tmp_path`` from stub files, so no installed PDK and
no native EDA tool is needed."""
from __future__ import annotations

import multiprocessing
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mg import pdk_profile
from mg.pdk_profile import ProfileError

NETLIST_PATH = Path(__file__).resolve().parent / "netlists" / "inverter.spice"
ENV_KEYS = ("PDK", "PDKPATH", "PDK_ROOT", "STD_CELL_LIBRARY")


def _make_overlay(parent: Path, name: str = "gf180mcuD") -> Path:
    """A complete overlay: every required file plus the sign-off deck."""
    profile = pdk_profile.load(name)
    root = parent / name
    for rel in tuple(profile.required_files) + (profile.foundry_file_rels[0],):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("overlay-fixture:" + rel)
    return root


def _env_snapshot():
    return {k: os.environ.get(k) for k in ENV_KEYS}


# ── (a) valid overlay ─────────────────────────────────────────────────

def test_valid_overlay_is_accepted_and_selected_by_env(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    assert profile.validate_path(overlay) == overlay.resolve()
    env = profile.env_vars(pdk_path=overlay)
    assert env["PDKPATH"] == str(overlay.resolve())
    assert env["PDK_ROOT"] == str(overlay.resolve().parent)
    assert env["PDK"] == "gf180mcuD"
    assert profile.installed(pdk_path=overlay)


# ── (b) invalid overlays fail loudly ──────────────────────────────────

def test_missing_directory_is_rejected(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    with pytest.raises(ProfileError, match="does not exist"):
        profile.validate_path(tmp_path / "absent" / "gf180mcuD")


def test_file_instead_of_directory_is_rejected(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    target = tmp_path / "gf180mcuD"
    target.write_text("not a directory")
    with pytest.raises(ProfileError, match="not a directory"):
        profile.validate_path(target)


def test_missing_technology_file_is_rejected(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    (overlay / profile.tech_file_rel).unlink()
    with pytest.raises(ProfileError, match="incomplete"):
        profile.validate_path(overlay)


def test_directory_must_be_named_for_its_variant(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path, name="gf180mcuD")
    renamed = tmp_path / "myoverlay"
    overlay.rename(renamed)
    with pytest.raises(ProfileError, match="must be named 'gf180mcuD'"):
        profile.validate_path(renamed)


def test_root_holding_exactly_the_variant_is_accepted_and_recorded(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    assert profile.validate_path(tmp_path) == overlay.resolve()
    used = profile.provenance(tmp_path)
    assert used["pdk_path"] == str(overlay.resolve())
    assert used["overlay_resolution"] == {
        "requested_as_given": str(tmp_path),
        "requested": str(tmp_path.resolve()), "used": str(overlay.resolve()),
        "form": "root_contains_variant"}
    direct = profile.provenance(overlay)
    assert direct["overlay_resolution"]["form"] == "variant_dir"


def test_requested_as_given_keeps_the_unresolved_argument(tmp_path, monkeypatch):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    link = tmp_path.parent / (tmp_path.name + "_link")
    link.symlink_to(tmp_path)
    res = profile.provenance(link)["overlay_resolution"]
    assert res["requested_as_given"] == str(link)
    assert res["requested"] == str(tmp_path.resolve())
    assert res["used"] == str(overlay.resolve())
    monkeypatch.chdir(tmp_path)
    rel = profile.provenance("gf180mcuD")["overlay_resolution"]
    assert rel["requested_as_given"] == "gf180mcuD"


def test_wrongly_named_root_is_refused_with_layout_hint(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    renamed = tmp_path / "myoverlay"
    overlay.rename(renamed)
    with pytest.raises(ProfileError) as exc:
        profile.validate_path(tmp_path)
    assert "expected layout" in str(exc.value) and "gf180mcuD" in str(exc.value)
    with pytest.raises(ProfileError, match="expected layout"):
        profile.validate_path(renamed)


def test_root_with_another_pdk_tree_is_ambiguous_and_refused(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    _make_overlay(tmp_path)
    (tmp_path / "sky130A" / "libs.tech").mkdir(parents=True)
    with pytest.raises(ProfileError, match="not unambiguous"):
        profile.validate_path(tmp_path)


def test_wrong_variant_overlay_is_rejected_with_both_names(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    root = tmp_path / "gf180mcuD"
    (root / "libs.tech" / "magic").mkdir(parents=True)
    (root / "libs.tech" / "magic" / "gf180mcuF.tech").write_text("other variant")
    with pytest.raises(ProfileError) as exc:
        profile.validate_path(root)
    message = str(exc.value)
    assert "an overlay cannot change the sign-off variant" in message
    assert "gf180mcuF" in message and "gf180mcuD" in message


def test_handler_reports_bad_overlay_as_usage_error(tmp_path):
    from mg.agent.cli import UsageError
    from mg.agent.handlers import profile_for
    with pytest.raises(UsageError, match="--pdk-path"):
        profile_for({"pdk": "gf180mcuD", "pdk_path": str(tmp_path / "absent")})


# ── (c) environment restored on every exit path ───────────────────────

def test_env_restored_after_normal_exit(tmp_path, monkeypatch):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    monkeypatch.setenv("PDKPATH", "/sentinel/before")
    monkeypatch.setenv("PDK", "sky130A")
    before = _env_snapshot()
    with profile.env(pdk_path=overlay):
        assert os.environ["PDKPATH"] == str(overlay.resolve())
    assert _env_snapshot() == before


def test_env_restored_after_exception(tmp_path, monkeypatch):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    monkeypatch.setenv("PDKPATH", "/sentinel/before")
    before = _env_snapshot()
    with pytest.raises(RuntimeError):
        with profile.env(pdk_path=overlay):
            raise RuntimeError("tool failed")
    assert _env_snapshot() == before


def test_env_restored_after_keyboard_interrupt(tmp_path, monkeypatch):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    monkeypatch.setenv("PDKPATH", "/sentinel/before")
    before = _env_snapshot()
    with pytest.raises(KeyboardInterrupt):
        with profile.env(pdk_path=overlay):
            raise KeyboardInterrupt
    assert _env_snapshot() == before


def test_variables_unset_before_are_removed_again(tmp_path, monkeypatch):
    profile = pdk_profile.load("gf180mcuD")
    overlay = _make_overlay(tmp_path)
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    with profile.env(pdk_path=overlay):
        assert os.environ["PDKPATH"] == str(overlay.resolve())
    for key in ENV_KEYS:
        assert key not in os.environ


def test_nested_scopes_restore_lifo(tmp_path, monkeypatch):
    profile = pdk_profile.load("gf180mcuD")
    outer = _make_overlay(tmp_path / "outer")
    inner = _make_overlay(tmp_path / "inner")
    monkeypatch.setenv("PDKPATH", "/sentinel/before")
    before = _env_snapshot()
    with profile.env(pdk_path=outer):
        with profile.env(pdk_path=inner):
            assert os.environ["PDKPATH"] == str(inner.resolve())
        assert os.environ["PDKPATH"] == str(outer.resolve())
    assert _env_snapshot() == before


# ── (d) overlays do not contaminate each other ────────────────────────

def test_sequential_overlays_do_not_contaminate(tmp_path, monkeypatch):
    profile = pdk_profile.load("gf180mcuD")
    first = _make_overlay(tmp_path / "first")
    second = _make_overlay(tmp_path / "second")
    monkeypatch.setenv("PDKPATH", "/sentinel/before")
    before = _env_snapshot()
    with profile.env(pdk_path=first):
        assert os.environ["PDKPATH"] == str(first.resolve())
    with profile.env(pdk_path=second):
        assert os.environ["PDKPATH"] == str(second.resolve())
    assert _env_snapshot() == before


def _child_report(overlay, tag, queue):
    profile = pdk_profile.load("gf180mcuD")
    with profile.env(pdk_path=overlay):
        queue.put((tag, os.environ["PDKPATH"]))
        time.sleep(0.3)                     # overlap with the sibling process
        queue.put((tag, os.environ["PDKPATH"]))


@pytest.mark.skipif("fork" not in multiprocessing.get_all_start_methods(),
                    reason="fork start method unavailable")
def test_concurrent_processes_each_see_only_their_overlay(tmp_path, monkeypatch):
    first = _make_overlay(tmp_path / "first")
    second = _make_overlay(tmp_path / "second")
    monkeypatch.setenv("PDKPATH", "/sentinel/parent")
    before = _env_snapshot()
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_child_report, args=(first, "a", queue)),
             ctx.Process(target=_child_report, args=(second, "b", queue))]
    for p in procs:
        p.start()
    seen = [queue.get(timeout=60) for _ in range(4)]
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    expected = {"a": str(first.resolve()), "b": str(second.resolve())}
    for tag, value in seen:
        assert value == expected[tag]
    assert _env_snapshot() == before


# ── (e) pipeline forwards one validated overlay ───────────────────────

def _netlist_text():
    return NETLIST_PATH.read_text()


def test_pipeline_runs_whole_flow_inside_overlay_and_restores(tmp_path, monkeypatch):
    from mg import netlist_check, pipeline
    overlay = _make_overlay(tmp_path)
    monkeypatch.setenv("PDKPATH", "/sentinel/before")
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    before = _env_snapshot()
    monkeypatch.setattr(netlist_check, "check_netlist", lambda text, prof: {"issues": []})
    monkeypatch.setattr(netlist_check, "validate_layout_netlist",
                        lambda text, prof: {"issues": [], "devices": []})
    seen = {}

    def fake_run(netlist_input, profile, **kwargs):
        seen["pdkpath"] = os.environ.get("PDKPATH")
        seen["profile"] = profile.name
        return {"all_pass": True}

    monkeypatch.setattr(pipeline, "_with_checks_ctx", fake_run)
    result = pipeline.spice_to_gds_with_checks(_netlist_text(), pdk="gf180mcuD",
                                               pdk_path=overlay)
    assert seen == {"pdkpath": str(overlay.resolve()), "profile": "gf180mcuD"}
    assert _env_snapshot() == before
    resolved = result["pdk_resolved"]
    assert resolved["pdk_path"] == str(overlay.resolve())
    assert resolved["custom_overlay"] is True
    assert resolved["requested_pdk_path"] is True
    assert resolved["files"]["technology"]["sha256"]


def test_pipeline_records_the_requested_root_and_resolution_form(tmp_path, monkeypatch):
    from mg import netlist_check, pipeline
    overlay = _make_overlay(tmp_path)
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    monkeypatch.setattr(netlist_check, "check_netlist", lambda text, prof: {"issues": []})
    monkeypatch.setattr(netlist_check, "validate_layout_netlist",
                        lambda text, prof: {"issues": [], "devices": []})
    monkeypatch.setattr(pipeline, "_with_checks_ctx", lambda *a, **k: {"all_pass": True})
    result = pipeline.spice_to_gds_with_checks(_netlist_text(), pdk="gf180mcuD",
                                               pdk_path=tmp_path)
    resolved = result["pdk_resolved"]
    assert resolved["pdk_path"] == str(overlay.resolve())
    assert resolved["overlay_resolution"] == {
        "requested_as_given": str(tmp_path),
        "requested": str(tmp_path.resolve()), "used": str(overlay.resolve()),
        "form": "root_contains_variant"}
    direct = pipeline.spice_to_gds_with_checks(_netlist_text(), pdk="gf180mcuD",
                                               pdk_path=overlay)
    assert direct["pdk_resolved"]["overlay_resolution"]["form"] == "variant_dir"


def test_root_symlink_to_differently_named_dir_is_refused(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    other = _make_overlay(tmp_path / "store")
    other = other.rename(tmp_path / "store" / "elsewhere")
    root = tmp_path / "root"
    root.mkdir()
    (root / "gf180mcuD").symlink_to(other, target_is_directory=True)
    with pytest.raises(ProfileError, match="not named 'gf180mcuD'"):
        profile.validate_path(root)


def test_root_symlink_to_same_named_dir_is_accepted(tmp_path):
    profile = pdk_profile.load("gf180mcuD")
    real = _make_overlay(tmp_path / "store")
    root = tmp_path / "root"
    root.mkdir()
    (root / "gf180mcuD").symlink_to(real, target_is_directory=True)
    assert profile.validate_path(root) == real.resolve()


def test_invalid_pipeline_overlay_raises_before_any_work(tmp_path, monkeypatch):
    from mg import netlist_check, pipeline
    monkeypatch.delenv("MG_KLAYOUT_DECK", raising=False)
    calls = []
    monkeypatch.setattr(netlist_check, "check_netlist",
                        lambda *a, **k: calls.append("preflight") or {"issues": []})
    monkeypatch.setattr(pipeline, "_with_checks_ctx",
                        lambda *a, **k: calls.append("run") or {})
    with pytest.raises(ProfileError):
        pipeline.spice_to_gds_with_checks(_netlist_text(), pdk="gf180mcuD",
                                          pdk_path=tmp_path / "absent")
    assert calls == []


def test_overlay_conflicting_with_klayout_override_is_rejected(tmp_path, monkeypatch):
    from mg import pipeline
    overlay = _make_overlay(tmp_path)
    outside = tmp_path / "elsewhere.drc"
    outside.write_text("deck")
    monkeypatch.setenv("MG_KLAYOUT_DECK", str(outside))
    with pytest.raises(ValueError, match="conflicts with MG_KLAYOUT_DECK"):
        pipeline.spice_to_gds_with_checks_ctx(_netlist_text(), pdk="gf180mcuD",
                                              pdk_path=overlay)


def test_legacy_pipeline_refuses_overlay(tmp_path):
    from mg import pipeline
    with pytest.raises(ValueError, match="requires the context pipeline"):
        pipeline.spice_to_gds_with_checks(_netlist_text(), legacy=True,
                                          pdk_path=tmp_path)


# ── (f) registry surface ──────────────────────────────────────────────

PDK_PATH_TOOLS = ["netlist.check", "sim.run", "measure.vref", "measure.ota",
                  "layout.generate", "layout.optimize", "verify.drc", "verify.lvs",
                  "verify.pex", "flow.run"]


@pytest.mark.parametrize("tool_id", PDK_PATH_TOOLS)
def test_pdk_path_is_declared_on_every_pdk_tool(tool_id):
    from mg.agent import registry
    props = registry.get(tool_id).schema["properties"]
    assert "pdk" in props and "pdk_path" in props
    assert props["pdk_path"]["type"] == "string"
    assert "never falls back" in props["pdk_path"]["description"]


# ── (g) handler forwards pdk_path to the pipeline ─────────────────────

class _Stop(Exception):
    pass


def test_layout_handler_passes_pdk_path_to_pipeline(tmp_path, monkeypatch):
    from mg import pipeline
    from mg.agent.handlers import layout
    overlay = _make_overlay(tmp_path)
    captured = {}

    def fake_pipeline(netlist_input, **kwargs):
        captured.update(kwargs)
        raise _Stop

    monkeypatch.setattr(pipeline, "spice_to_gds_with_checks", fake_pipeline)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    ctx = SimpleNamespace(run_dir=run_dir, stage=lambda *a, **k: None)
    args = {"netlist": str(NETLIST_PATH), "pdk": "gf180mcuD", "pdk_path": str(overlay)}
    with pytest.raises(_Stop):
        layout.generate(args, ctx)
    assert captured["pdk_path"] == str(overlay)


def test_verify_drc_refuses_outside_deck_override_with_overlay(tmp_path, monkeypatch):
    from mg.agent.cli import UsageError
    from mg.agent.handlers import verify
    overlay = _make_overlay(tmp_path)
    outside = tmp_path / "elsewhere.drc"
    outside.write_text("deck")
    monkeypatch.setenv("MG_KLAYOUT_DECK", str(outside))
    with pytest.raises(UsageError, match="conflicts with MG_KLAYOUT_DECK"):
        verify._check_overlay_deck({"pdk_path": str(overlay)})
    # Without an overlay the override keeps its existing meaning.
    verify._check_overlay_deck({})
