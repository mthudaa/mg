"""Behavioral contracts for portable submission and relocated EDA paths."""
import inspect
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def test_release_has_the_supported_pdk_profiles():
    profiles = REPO / "src/mg/pdks"
    for name in ("gf180mcuD", "sky130A", "ihp-sg13g2", "ihp-sg13cmos5l"):
        assert json.loads((profiles / f"{name}.json").read_text())["schema"] == "mg.pdk/1"


def test_default_simulation_outputs_use_generated_root(tmp_path, monkeypatch):
    from mg.analysis import Testbench
    monkeypatch.setenv('MG_OUT', str(tmp_path / 'generated'))
    assert inspect.signature(Testbench).parameters['workdir'].default is None
    default = Testbench('.subckt inv A Y VDD VSS\n.ends inv', 'inv')
    assert Path(default.workdir).is_relative_to(tmp_path / 'generated' / 'simulation')
    # Explicit user output directories keep their established behavior.
    tb = Testbench('.subckt inv A Y VDD VSS\n.ends inv', 'inv',
                   workdir=str(tmp_path / 'explicit'))
    assert Path(tb.workdir) == tmp_path / 'explicit'


def test_native_verification_discovers_moved_scripts(monkeypatch):
    from mg import checks
    monkeypatch.delenv('MG_SCRIPTS_DIR', raising=False)
    found = Path(checks._find_eda_scripts())
    assert found == REPO / 'projects/chipathon2026/designs/notebooks/chipathon2026-D/scripts'
    assert all((found / name).is_file() for name in ('iic-drc.sh', 'iic-lvs.sh', 'iic-pex.sh'))


def test_native_verification_preserves_explicit_override(tmp_path, monkeypatch):
    from mg import checks
    (tmp_path / 'iic-drc.sh').touch()
    monkeypatch.setenv('MG_SCRIPTS_DIR', str(tmp_path))
    assert Path(checks._find_eda_scripts()) == tmp_path


def test_container_adapter_resolves_checkout_from_any_cwd(tmp_path, monkeypatch):
    import runpy
    monkeypatch.chdir(tmp_path)
    module = runpy.run_path(str(REPO / '.opencode/tools/setup/docker_sandbox.py'))
    assert Path(module['MG_DIR']) == REPO
    assert Path(module['DESIGNS_DIR']) == REPO / 'projects/chipathon2026/designs'
    assert module['CONTAINER_PROJECT'] == '/foss/mg'


def _documentation_validator():
    import runpy
    return runpy.run_path(str(REPO / 'scripts/validate_agent_integrations.py'))


def test_documentation_validator_accepts_cli_only_readme(tmp_path):
    module = _documentation_validator()
    for name in ('AGENTS.md', 'CLAUDE.md'):
        (tmp_path / name).write_text('Shared rules.\n')
    (tmp_path / 'README.md').write_text('```bash\nscripts/mg doctor\n```\n')
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/mg').write_text('#!/bin/sh\n')
    result = module['Result'](False)
    module['check_documentation_commands'](tmp_path, result)
    assert result.failed == 0
    assert result.warned == 0


def test_documentation_validator_rejects_missing_cli(tmp_path):
    module = _documentation_validator()
    for name in ('README.md', 'AGENTS.md', 'CLAUDE.md'):
        (tmp_path / name).write_text('`scripts/mg doctor`\n')
    result = module['Result'](False)
    module['check_documentation_commands'](tmp_path, result)
    assert result.failed > 0


def test_maintained_documentation_links_resolve():
    """Check public navigation; archived experiment reports retain historical text."""
    import re
    from urllib.parse import unquote, urlsplit

    documents = [REPO / 'README.md', *sorted((REPO / 'docs').rglob('*.md')),
                 REPO / 'projects/ams_mcu8/README.md']
    problems = []
    for document in documents:
        text = re.sub(r'(?ms)^```[^\n]*\n.*?^```[^\n]*$', '', document.read_text())
        for label, target in re.findall(r'!?\[([^\]]*)\]\(([^\n)]+)\)', text):
            target = target.strip().split(' "', 1)[0].strip('<>')
            link = urlsplit(target)
            if link.scheme or link.netloc:
                continue
            destination = (document.parent / unquote(link.path)).resolve() if link.path else document
            if not destination.exists():
                problems.append(f'{document.relative_to(REPO)}: missing {target}')
                continue
            if link.fragment and destination.suffix == '.md':
                headings = re.findall(r'(?m)^#{1,6}\s+(.+?)\s*#*$', destination.read_text())
                slugs = set()
                counts = {}
                for heading in headings:
                    slug = re.sub(r'[^\w\- ]', '', heading.lower()).replace(' ', '-')
                    count = counts.get(slug, 0)
                    counts[slug] = count + 1
                    slugs.add(slug + (f'-{count}' if count else ''))
                ids = re.findall(r'\b(?:id|name)=["\x27]([^"\x27]+)', destination.read_text())
                if unquote(link.fragment) not in slugs | set(ids):
                    problems.append(f'{document.relative_to(REPO)}: missing heading {target}')
    assert not problems, '\n'.join(problems)


def test_container_uses_container_python_instead_of_mounted_host_venv(monkeypatch):
    import runpy
    from types import SimpleNamespace
    module = runpy.run_path(str(REPO / '.opencode/tools/setup/docker_sandbox.py'))
    calls = []
    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout='', stderr='')
    monkeypatch.setattr(module['subprocess'], 'run', fake_run)
    assert module['run_in_container']('fixture-container', 'scripts/mg doctor') == 0
    command = calls[-1][-1]
    assert 'conda activate GLdev' in command
    assert 'MG_PYTHON="$CONDA_PREFIX/bin/python"' in command
    assert '.venv' not in command


def test_both_container_launchers_mount_the_documented_repo_directory():
    for name in ('start_chipathon_vnc.sh', 'start_chipathon_vnc.bat'):
        text = (REPO / 'scripts/container' / name).read_text()
        invocation = next(line for line in text.splitlines() if 'docker run -d' in line)
        assert '/foss/designs' in invocation
        assert '/foss/mg' in invocation
