"""Path-only tests; saved experiments and EDA tools are never executed."""
from pathlib import Path

import pytest

from mg.experiment_paths import paths_for, repository_root


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    (root / "src/mg").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\nname='fixture'\n")
    archive = root / "experiments/results/example"
    archive.mkdir(parents=True)
    script = archive / "driver.py"
    script.write_text("")
    for variable in ("MG_ROOT", "MG_EXPERIMENT_RUN_ID", "MG_EXPERIMENT_OUTPUT_DIR", "MG_EXPERIMENT_INPUT_DIR"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("MG_OUT", str(tmp_path / "generated"))
    return root, archive, script


def test_nonroot_cwd_and_imported_modules_share_run(checkout, tmp_path, monkeypatch):
    root, archive, script = checkout
    monkeypatch.chdir(tmp_path)
    first = paths_for(script)
    imported = paths_for(archive / "scripts/library.py")
    assert first.run_dir == imported.run_dir
    assert first.run_dir.parent == tmp_path / "generated/experiments/example"
    assert first.archive == archive
    assert first.input_dir == archive
    assert not list(archive.glob("inputs"))


def test_new_run_isolated_and_explicit_override_preserved(checkout, tmp_path, monkeypatch):
    _, _, script = checkout
    first = paths_for(script)
    monkeypatch.delenv("MG_EXPERIMENT_RUN_ID")
    assert paths_for(script).run_dir != first.run_dir
    explicit = tmp_path / "explicit"
    monkeypatch.setenv("MG_EXPERIMENT_OUTPUT_DIR", str(explicit))
    monkeypatch.setenv("MG_EXPERIMENT_INPUT_DIR", str(tmp_path / "previous-run"))
    paths = paths_for(script)
    assert paths.run_dir == explicit
    assert paths.input_dir == tmp_path / "previous-run"


def test_invalid_root_and_traversal_are_rejected(checkout, tmp_path, monkeypatch):
    _, archive, script = checkout
    paths = paths_for(script)
    for relative in ("../escape", str(tmp_path / "absolute")):
        with pytest.raises(ValueError):
            paths.output_path(relative)
        with pytest.raises(ValueError):
            paths.input_path(relative)
    monkeypatch.setenv("MG_ROOT", str(tmp_path))
    with pytest.raises(ValueError):
        repository_root(script)
    monkeypatch.delenv("MG_ROOT")
    monkeypatch.setenv("MG_EXPERIMENT_RUN_ID", "../escape")
    with pytest.raises(ValueError):
        paths_for(script)
    monkeypatch.setenv("MG_EXPERIMENT_RUN_ID", "safe")
    monkeypatch.setenv("MG_EXPERIMENT_OUTPUT_DIR", str(archive))
    with pytest.raises(ValueError):
        paths_for(script)


def test_nested_spice_includes_rewritten_only_in_working_copies(checkout):
    _, archive, script = checkout
    deck = archive / "deck.spice"
    included = archive / "models.ngspice"
    nested = archive / "nested.spice"
    deck.write_text('.lib "models.ngspice" typical\n.include nested.spice\n')
    included.write_text('.lib typical\n.param unchanged=3\n.endl typical\n')
    nested.write_text("R1 a b 5\n")
    before = {p: p.read_bytes() for p in (deck, included, nested)}
    paths = paths_for(script)
    staged = paths.input_path("deck.spice")
    assert staged.is_relative_to(paths.run_dir)
    assert '"' + str(paths.run_dir) in staged.read_text()
    assert len(list((paths.run_dir / "inputs").rglob("*.*"))) == 3
    assert {p: p.read_bytes() for p in before} == before


def test_missing_include_reports_dependency_without_editing_archive(checkout):
    _, archive, script = checkout
    deck = archive / "deck.spice"
    deck.write_text('.include "absent.spice"\n')
    with pytest.raises(FileNotFoundError, match="Cannot resolve SPICE dependency"):
        paths_for(script).input_path("deck.spice")
    assert deck.read_text() == '.include "absent.spice"\n'


def test_historical_checkout_include_maps_to_moved_archive(checkout):
    _, archive, script = checkout
    included = archive / "nested.spice"
    included.write_text("R1 a b 5\n")
    deck = archive / "deck.spice"
    deck.write_text('.include "/previous/checkout/results/example/nested.spice"\n')
    paths = paths_for(script)
    assert str(paths.run_dir) in paths.input_path("deck.spice").read_text()
    assert '/previous/checkout/' in deck.read_text()


def test_driver_bootstraps_from_another_working_directory(checkout, tmp_path, monkeypatch):
    import runpy

    root, archive, script = checkout
    script.write_text("from mg.experiment_paths import paths_for\npaths = paths_for(__file__)\n")
    monkeypatch.chdir(tmp_path)
    paths = runpy.run_path(str(script))["paths"]
    assert paths.repo == root and paths.archive == archive
    assert paths.run_dir.is_relative_to(tmp_path / "generated/experiments/example")


def test_flat_library_wrapper_resolves_stock_pdk_siblings(checkout, tmp_path, monkeypatch):
    import mg.pdk_profile as profiles
    from types import SimpleNamespace

    _, archive, script = checkout
    pdk = tmp_path / "gf180mcuD"
    stock = pdk / "libs.tech/ngspice/sm141064.spice"
    stock.parent.mkdir(parents=True)
    stock.write_text(".lib typical\n.endl typical\n")
    monkeypatch.setattr(profiles, "resolve", lambda _: SimpleNamespace(path=lambda: pdk))
    wrapper = archive / "sm141064.ngspice"
    wrapper.write_text(".lib 'sm141064.spice' typical\n")
    paths = paths_for(script)
    working = paths.input_path(wrapper.name)
    assert str(stock) in working.read_text()
    assert not list((paths.run_dir / "inputs").rglob("sm141064.spice"))
    assert wrapper.read_text() == ".lib 'sm141064.spice' typical\n"


def test_static_archive_resource_survives_input_run_override(checkout, tmp_path, monkeypatch):
    _, archive, script = checkout
    fixed = archive / "pdk_flat/sm141064.ngspice"
    fixed.parent.mkdir()
    fixed.write_text(".lib typical\n.endl typical\n")
    monkeypatch.setenv("MG_EXPERIMENT_INPUT_DIR", str(tmp_path / "previous-run"))
    paths = paths_for(script)
    assert paths.archive_path("pdk_flat/sm141064.ngspice").is_file()
    assert not paths.input_path("final/absent.spice").exists()


def test_output_override_changes_cached_experiment_root(checkout, tmp_path, monkeypatch):
    _, _, script = checkout
    first = paths_for(script)
    monkeypatch.setenv("MG_OUT", str(tmp_path / "second"))
    second = paths_for(script)
    assert second.run_dir.parent == tmp_path / "second/experiments/example"
    assert second.run_dir.name == first.run_dir.name
    assert first.run_dir != second.run_dir


def test_default_experiment_root_is_home(checkout, tmp_path, monkeypatch):
    _, _, script = checkout
    monkeypatch.delenv("MG_OUT")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert paths_for(script).run_dir.parent == tmp_path / "home/mg/runs/experiments/example"


def test_output_root_category_symlink_is_rejected(checkout, tmp_path):
    _, _, script = checkout
    root = tmp_path / "generated"
    root.mkdir()
    (root / "experiments").symlink_to(tmp_path / "escape", target_is_directory=True)
    with pytest.raises(ValueError):
        paths_for(script)
