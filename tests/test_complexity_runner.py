"""Guard real ladder verification and lightweight structural-only execution."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('complexity_runner', ROOT / 'tests/test_complexity_ladder.py')
ladder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ladder)


def test_metrics_do_not_import_layout_dependencies():
    code = """import sys,json
sys.path.insert(0,'tests')
import test_complexity_ladder as ladder
result=ladder.complexity('strongarm')
assert not any(n=='glayout' or n.startswith('glayout.') for n in sys.modules)
print(json.dumps(result))
"""
    run = subprocess.run([sys.executable, '-W', 'error::DeprecationWarning', '-c', code],
                         cwd=ROOT, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)['mos'] == 11
    assert not run.stderr


def test_standalone_defaults_to_full_checks(monkeypatch):
    monkeypatch.delenv('MG_LADDER', raising=False)
    assert ladder.cli_args([])[0].mode == 'full'
    assert ladder.cli_args(['--mode', 'metrics'])[0].mode == 'metrics'


def test_invalid_environment_mode_is_rejected(monkeypatch):
    import pytest
    monkeypatch.setenv('MG_LADDER', 'fulll')
    with pytest.raises(SystemExit):
        ladder.cli_args([])


def test_full_acceptance_rejects_magic_failure_even_if_klayout_passed():
    row = dict(status='PASS', internal=True, routed=4, total=4,
               drc='FAIL', signoff='PASS', lvs='MATCH', pex=True,
               all_pass=True, artifacts_ready=True)
    assert any('Magic' in reason for reason in ladder.acceptance_failures(row, True))


def test_full_acceptance_requires_pex_and_complete_artifacts():
    row = dict(status='PASS', internal=True, routed=4, total=4,
               drc='CLEAN', signoff='PASS', lvs='MATCH', pex=False,
               all_pass=True, artifacts_ready=False)
    failures = ladder.acceptance_failures(row, True)
    assert any('PEX' in reason for reason in failures)
    assert any('artifact' in reason for reason in failures)


def test_full_acceptance_rejects_missing_routes_or_internal_access():
    row = dict(status='PASS', internal=False, routed=3, total=4,
               drc='CLEAN', signoff='PASS', lvs='MATCH', pex=True,
               all_pass=True, artifacts_ready=True)
    assert len(ladder.acceptance_failures(row, True)) >= 2


def test_nonzero_cli_exit_cannot_be_reported_as_full_pass():
    row = dict(status='PASS', internal=True, routed=4, total=4,
               drc='CLEAN', signoff='PASS', lvs='MATCH', pex=True,
               all_pass=True, artifacts_ready=True, returncode=1)
    assert any('exit' in reason for reason in ladder.acceptance_failures(row, True))


def test_full_acceptance_requires_both_drc_engine_reports():
    row = dict(status='PASS', internal=True, routed=4, total=4,
               drc='CLEAN', signoff='PASS', lvs='MATCH', pex=True,
               all_pass=True, artifacts_ready=True, engine_checks=False)
    assert any('engine' in reason for reason in ladder.acceptance_failures(row, True))


def test_invalid_mode_fails_during_pytest_style_import():
    environment = dict(os.environ, MG_LADDER='fulll')
    run = subprocess.run([sys.executable, '-c',
                          "import sys;sys.path.insert(0,'tests');import test_complexity_ladder"],
                         cwd=ROOT, env=environment, capture_output=True, text=True)
    assert run.returncode != 0
    assert 'metrics, layout or full' in run.stderr


def test_summary_cannot_pass_with_a_missing_fixture():
    row = dict(name='inverter', failures=[])
    summary = ladder.summarize([({}, row)], ['inverter', 'strongarm'], 'full')
    assert summary['status'] == 'FAIL'
    assert summary['missing_designs'] == ['strongarm']


def test_fixture_exception_is_recorded_as_a_failure(monkeypatch):
    monkeypatch.setattr(ladder, 'complexity', lambda name: {'name': name, 'mos': 2})
    def broken_layout(*args, **kwargs):
        raise RuntimeError('broken checker report')
    monkeypatch.setattr(ladder, 'run_layout', broken_layout)
    _, row = ladder.evaluate_design('inverter', True)
    assert row['name'] == 'inverter'
    assert row['failures']
    assert 'broken checker report' in row['summary']


def test_physical_worker_keeps_warning_diagnostics(monkeypatch, tmp_path):
    from types import SimpleNamespace
    monkeypatch.delenv('PYTHONWARNINGS', raising=False)
    monkeypatch.setattr(ladder, '_RUN_WORKSPACE', tmp_path)
    captured = {}
    def fake_cli(command, **kwargs):
        captured.update(kwargs['env'])
        return SimpleNamespace(returncode=1, stdout=json.dumps({'status': 'FAIL',
            'metrics': {}, 'artifacts': {}, 'summary': 'fixture'}), stderr='')
    monkeypatch.setattr(ladder.subprocess, 'run', fake_cli)
    ladder.run_layout('inverter', True)
    assert captured.get('PYTHONWARNINGS') == 'default'
