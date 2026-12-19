"""Generated outputs may be external; source trust and run containment stay narrow."""
import json
from pathlib import Path

import pytest


@pytest.fixture
def output_home(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.delenv('MG_OUT', raising=False)
    return home


@pytest.mark.parametrize('inside', [True, False])
def test_default_is_home_independent_of_cwd(output_home, tmp_path, monkeypatch, inside):
    from mg.agent import runio
    from mg.config import repo_root
    monkeypatch.chdir(repo_root() if inside else tmp_path)
    assert runio.out_root() == output_home / 'mg'
    run = runio.new_run_dir('netlist.check')
    assert run.parent == output_home / 'mg/runs'
    assert run.is_dir()


def test_root_override_expands_and_resolves(output_home, tmp_path, monkeypatch):
    from mg.output_paths import output_root, new_run_directory
    monkeypatch.setenv('MG_OUT', '~/custom')
    assert output_root() == output_home / 'custom'
    first = new_run_directory('layout', 'ota')
    second = new_run_directory('layout', 'ota')
    assert first.parent == second.parent == output_home / 'custom/layout'
    assert first != second and first.is_dir() and second.is_dir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('MG_OUT', 'relative')
    assert output_root() == tmp_path / 'relative'


@pytest.mark.parametrize('category,name', [('../escape', None), ('/tmp', None), ('runs', '../escape'), ('.env', None), ('runs', 'secret.key')])
def test_run_components_reject_traversal_and_secrets(output_home, category, name):
    from mg.output_paths import new_run_directory
    with pytest.raises(ValueError):
        new_run_directory(category, name)


def test_run_category_symlink_cannot_escape(output_home, tmp_path):
    from mg.output_paths import new_run_directory
    (output_home / 'mg').mkdir()
    (output_home / 'mg/runs').symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        new_run_directory('runs')


def test_external_workspace_record_updates_relative_artifacts(output_home, monkeypatch):
    monkeypatch.setenv("MG_OUT", str(output_home / "mg"))
    from mg.agent import runio
    from mg.agent.handlers import record
    from mg.agent.handlers.design import init
    assert init({'name': 'test-ota'}, None).status == 'PASS'
    stage = runio.new_run_dir('sim.run', design='test-ota', stage='pre_simulation')
    artifact = stage / 'metrics.json'
    artifact.write_text('{}')
    record('test-ota', netlist_valid=True, stage='pre_simulation', status='PASS', artifact=artifact)
    payload = json.loads((output_home / 'mg/test-ota/experiment.json').read_text())
    assert payload['netlist_valid'] is True
    assert payload['pre_simulation_status'] == 'PASS'
    assert payload['artifacts']['pre_simulation'] == 'pre_simulation/metrics.json'


def test_manifest_requires_explicit_external_authorization(tmp_path):
    from mg.experiment_manifest import ExperimentManifest, PromptLevel
    repo = tmp_path / 'repo'; repo.mkdir()
    generated = tmp_path / 'generated'
    manifest = ExperimentManifest('test-ota', 'test-model', PromptLevel.MINIMAL)
    with pytest.raises(ValueError, match='outside repository'):
        manifest.write(generated / 'test-ota', repository_root=repo)
    path = manifest.write(generated / 'test-ota', repository_root=repo, output_root=generated)
    loaded = ExperimentManifest.load(path, repository_root=repo, output_root=generated)
    assert loaded.experiment_id == 'test-ota'
    with pytest.raises(ValueError):
        manifest.write(tmp_path / 'untrusted', repository_root=repo, output_root=generated)
    escape = generated / 'escape'; escape.symlink_to(repo, target_is_directory=True)
    with pytest.raises(ValueError):
        manifest.write(escape / 'test-ota', repository_root=repo, output_root=generated)
    outside = tmp_path / 'other'; outside.mkdir()
    (path.parent / 'artifact').symlink_to(outside, target_is_directory=True)
    manifest.set_artifact('drc', 'artifact/report.json')
    with pytest.raises(ValueError):
        manifest.write(path.parent, repository_root=repo, output_root=generated)


def test_external_job_lookup_and_no_legacy_fallback(output_home, tmp_path, monkeypatch):
    from mg.agent import runio
    root = output_home / 'mg'
    run = root / 'runs/unique'; run.mkdir(parents=True)
    (run / 'job.json').write_text('{}')
    (root / '.jobs').mkdir()
    (root / '.jobs/unique').write_text(str(run))
    monkeypatch.chdir(tmp_path)
    assert runio.find_job('unique') == run
    assert runio.find_job(str(run)) == run
    monkeypatch.setenv('MG_OUT', str(tmp_path / 'other-root'))
    with pytest.raises(FileNotFoundError):
        runio.find_job('unique')


def test_workspace_and_job_symlinks_cannot_escape(output_home, tmp_path, monkeypatch):
    monkeypatch.setenv("MG_OUT", str(output_home / "mg"))
    from mg.agent import runio
    from mg.agent.handlers.design import init
    root = output_home / 'mg'; root.mkdir()
    outside = tmp_path / 'outside'; outside.mkdir()
    (root / 'test-ota').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        init({'name': 'test-ota'}, None)
    (root / '.jobs').mkdir()
    (root / '.jobs/evil').write_text(str(outside))
    with pytest.raises((ValueError, FileNotFoundError)):
        runio.find_job('evil')


def test_manifest_load_rejects_escaping_artifact_without_rewriting(tmp_path):
    from mg.experiment_manifest import ExperimentManifest, PromptLevel
    repo = tmp_path/'repo'; repo.mkdir()
    generated = tmp_path/'generated'
    manifest = ExperimentManifest('test-ota', 'test-model', PromptLevel.MINIMAL)
    manifest.set_artifact('gds', 'layout/result.gds')
    path = manifest.write(generated/'test-ota', repository_root=repo, output_root=generated)
    original = path.read_bytes()
    (path.parent/'layout').symlink_to(repo, target_is_directory=True)
    with pytest.raises(ValueError):
        ExperimentManifest.load(path, repository_root=repo, output_root=generated)
    assert path.read_bytes() == original


def test_job_index_symlink_is_rejected_before_reading(output_home, tmp_path, monkeypatch):
    from mg.agent import runio
    root = output_home/'mg'; (root/'.jobs').mkdir(parents=True)
    outside = tmp_path/'external.txt'; outside.write_text('must not read')
    (root/'.jobs/alias').symlink_to(outside)
    original = Path.read_text
    def guarded_read(path, *args, **kwargs):
        assert path.resolve() != outside
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', guarded_read)
    with pytest.raises(ValueError):
        runio.find_job('alias')


@pytest.mark.parametrize('category', ['layouts', 'simulation', 'flows', 'benchmarks', 'pll_sta'])
def test_generated_runs_share_cli_tree_by_default(output_home, category):
    from mg.output_paths import new_run_directory
    first = new_run_directory(category, 'mirror')
    second = new_run_directory(category, 'mirror')
    assert first.parent == second.parent == output_home / 'mg/runs' / category
    assert first != second and first.is_dir() and second.is_dir()


def test_category_cannot_redirect_into_named_workspace(output_home):
    from mg.output_paths import new_run_directory
    runs = output_home / 'mg/runs'
    runs.mkdir(parents=True)
    (runs / 'layouts').symlink_to(runs.parent / 'my-design', target_is_directory=True)
    with pytest.raises(ValueError):
        new_run_directory('layouts')
