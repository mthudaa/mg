"""Stream only declared inputs; a remote Docker daemon cannot bind the repo."""
import json
from pathlib import Path
import pytest


def test_stream_bundle_collects_declared_inputs_without_secrets(tmp_path):
    from mg.container_workspace import bundle_inputs
    out=tmp_path/'outputs/run';out.mkdir(parents=True)
    rtl=tmp_path/'rtl';rtl.mkdir();(rtl/'top.v').write_text('module top;endmodule')
    (tmp_path/'.env').write_text('fixture secret; must not be read')
    cfg={'VERILOG_FILES':['dir::../../rtl/top.v'],'MACROS':{}}
    (out/'config.json').write_text(json.dumps(cfg))
    files=bundle_inputs(tmp_path,out)
    assert rtl/'top.v' in files and out/'config.json' in files
    assert not any(p.name=='.env' for p in files)
    cfg['VERILOG_FILES']=['dir::../../.env']
    (out/'config.json').write_text(json.dumps(cfg))
    with pytest.raises(ValueError,match='secret'):
        bundle_inputs(tmp_path,out)


def test_stream_bundle_rejects_external_reference(tmp_path):
    from mg.container_workspace import bundle_inputs
    out=tmp_path/'outputs';out.mkdir()
    (out/'config.json').write_text(json.dumps({'VERILOG_FILES':['dir::../../outside.v']}))
    with pytest.raises(ValueError,match='outside'):
        bundle_inputs(tmp_path,out)


def external_workspace(tmp_path, *, inside=False):
    source = tmp_path / 'source'; source.mkdir()
    out = source / 'outputs/run' if inside else tmp_path / 'generated/run'
    out.mkdir(parents=True)
    rtl = source / 'top.v'; rtl.write_text('module top; endmodule')
    import os
    config = {'VERILOG_FILES': ['dir::'+os.path.relpath(rtl, out)],
              'SDC_FILE': 'dir::clock.sdc'}
    (out / 'clock.sdc').write_text('create_clock -period 10 [get_ports clk]')
    (out / 'config.json').write_text(json.dumps(config))
    return source, out


def test_external_bundle_accepts_only_source_and_selected_generated_tree(tmp_path):
    from mg.container_workspace import bundle_inputs
    source, out = external_workspace(tmp_path)
    assert set(bundle_inputs(source, out)) == {source/'top.v', out/'config.json', out/'clock.sdc'}
    outsider = tmp_path/'generated/other.v'; outsider.write_text('untrusted')
    (out/'config.json').write_text(json.dumps({'VERILOG_FILES':['dir::../other.v']}))
    with pytest.raises(ValueError, match='outside'):
        bundle_inputs(source, out)


@pytest.mark.parametrize('secret', ['.env', 'secret.key', 'private.pem'])
def test_external_bundle_rejects_secret_and_symlink_references(tmp_path, secret):
    from mg.container_workspace import bundle_inputs
    source, out = external_workspace(tmp_path)
    (source/secret).write_text('fixture only')
    (out/'config.json').write_text(json.dumps({'FILE':['/work/'+secret]}))
    with pytest.raises(ValueError, match='secret'):
        bundle_inputs(source, out)
    (out/'link').symlink_to(tmp_path, target_is_directory=True)
    (out/'config.json').write_text(json.dumps({'FILE':['dir::link/arbitrary']}))
    with pytest.raises(ValueError, match='outside'):
        bundle_inputs(source, out)


@pytest.mark.parametrize('layout,prefix', [('explicit', 'generated'), ('authorized', 'generated/run'), ('checkout', 'work/outputs/run')])
@pytest.mark.parametrize('outcome', ['success', 'failed', 'timeout'])
def test_streamed_workspace_maps_config_command_and_export(tmp_path, monkeypatch, layout, prefix, outcome):
    import io
    import subprocess
    import tarfile
    from types import SimpleNamespace
    from mg import container_workspace as transport
    source, out = external_workspace(tmp_path, inside=layout == 'checkout')
    monkeypatch.setenv('MG_OUT', str(tmp_path / ('generated' if layout == 'authorized' else 'other')))
    original = (out/'config.json').read_bytes()
    transferred = {}; commands = []
    class FakeProcess:
        def __init__(self, command, **kwargs):
            self.stdin = io.BytesIO()
            # tar's streaming writer closes its own wrapper, not stdin.
            self.stdin.close = lambda: None
        def wait(self, timeout=None):
            self.stdin.seek(0)
            with tarfile.open(fileobj=self.stdin, mode='r:') as archive:
                for entry in archive:
                    transferred[entry.name] = archive.extractfile(entry).read()
            return 0
        def kill(self):
            pass
    def fake_run(command, **kwargs):
        commands.append(command)
        if '--user' in command:
            transferred[prefix+'/reports/result.json'] = b'{"mock_flow": true}'
            if outcome == 'timeout':
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            return SimpleNamespace(returncode=1 if outcome == 'failed' else 0, stdout='')
        if command[:2] == ['docker', 'cp']:
            for name, content in transferred.items():
                if name.startswith(prefix+'/'):
                    target = out/name[len(prefix)+1:]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
        return SimpleNamespace(returncode=0, stdout='')
    monkeypatch.setattr(transport, 'pdk_volume', lambda *args, **kwargs: 'fixture-pdk')
    monkeypatch.setattr(subprocess, 'Popen', FakeProcess)
    monkeypatch.setattr(subprocess, 'run', fake_run)
    result = transport.execute_streamed(['librelane', str(out/'config.json')], root=source,
        outdir=out, pdk=tmp_path/'pdk', image='fixture', log=out/'flow.log', timeout=1)
    assert result['status'] == ('PASS' if outcome == 'success' else 'FAIL')
    assert transferred['work/top.v'] == b'module top; endmodule'
    mapped = json.loads(transferred[prefix+'/config.json'])
    assert mapped['VERILOG_FILES'] == ['/work/top.v']
    assert mapped['SDC_FILE'] == '/'+prefix+'/clock.sdc'
    command = next(c for c in commands if '--user' in c)
    assert command[command.index('-w')+1] == '/'+prefix
    assert command[-1] == '/'+prefix+'/config.json'
    assert any(c[:2] == ['docker','cp'] and c[-2].endswith(':/'+prefix+'/.') and c[-1] == str(out) for c in commands)
    assert (out/'config.json').read_bytes() == original
    assert (out/'reports/result.json').is_file()
    assert commands[-1][:3] == ['docker', 'rm', '-f']
    assert result['log'] == (str((out/'flow.log').relative_to(source)) if layout == 'checkout' else str(out/'flow.log'))


def test_generated_previous_stage_inputs_map_under_authorized_root(tmp_path, monkeypatch):
    from mg.container_workspace import bundle_inputs, container_path
    source, out = external_workspace(tmp_path)
    monkeypatch.setenv('MG_OUT', str(tmp_path/'generated'))
    leaf = tmp_path/'generated/leaf/leaf.gds'; leaf.parent.mkdir()
    leaf.write_bytes(b'fixture')
    config = json.loads((out/'config.json').read_text())
    config['MACROS'] = {'leaf': {'gds': ['dir::../leaf/leaf.gds']}}
    (out/'config.json').write_text(json.dumps(config))
    assert leaf in bundle_inputs(source, out)
    assert container_path(leaf, root=source, outdir=out) == '/generated/leaf/leaf.gds'
    assert container_path(out, root=source, outdir=out) == '/generated/run'
    # A source-root /work reference cannot use the generated-tree permission.
    config['MACROS']['leaf']['gds'] = ['/work/../generated/leaf/leaf.gds']
    (out/'config.json').write_text(json.dumps(config))
    with pytest.raises(ValueError, match='outside'):
        bundle_inputs(source, out)


# ── PDK-aware streamed transport (pdk_volume / execute_streamed) ──────────────────────────────

GF180_ATTESTED = ['SOURCES', 'libs.tech/magic/gf180mcuD.tech',
                  'libs.tech/ngspice/sm141064.ngspice', 'libs.tech/netgen/gf180mcuD_setup.tcl']
GF180_LIB = 'lib/{lib}__tt_025C_3v30.lib'
PDK_LAYOUT = {
    'gf180mcuD': dict(attested=GF180_ATTESTED, lib=GF180_LIB, library='gf180mcu_fd_sc_mcu7t5v0'),
    'sky130A': dict(attested=['SOURCES', 'libs.tech/magic/sky130A.tech', 'libs.tech/ngspice/sky130.lib.spice',
                              'libs.tech/netgen/sky130A_setup.tcl'],
                    lib='lib/{lib}__tt_025C_1v80.lib', library='sky130_fd_sc_hd'),
}


def fake_pdk(tmp_path, name):
    spec = PDK_LAYOUT[name]
    pdk = tmp_path / name
    lib = spec['library']
    rels = list(spec['attested']) + [f'libs.ref/{lib}/gds/{lib}.gds', f'libs.ref/{lib}/lef/{lib}.lef',
                                     f'libs.ref/{lib}/spice/{lib}.spice',
                                     f'libs.ref/{lib}/' + spec['lib'].format(lib=lib)]
    for rel in rels:
        (pdk / rel).parent.mkdir(parents=True, exist_ok=True)
        (pdk / rel).write_text(f'{name}:{rel}\n')
    out = tmp_path / f'out-{name}'
    out.mkdir()
    (out / 'config.json').write_text(json.dumps({'STD_CELL_LIBRARY': lib}))
    return pdk, out, rels


def run_pdk_volume(tmp_path, monkeypatch, name, **kwargs):
    """pdk_volume with docker mocked: records commands and answers sha256sum from the fake PDK tree."""
    import hashlib
    import subprocess
    from types import SimpleNamespace
    from mg import container_workspace as cw
    monkeypatch.delenv('MG_AMS_PDK_VOLUME', raising=False)
    pdk, out, rels = fake_pdk(tmp_path, name)
    commands, sent = [], []

    def fake_run(command, **kw):
        commands.append(command)
        if command[:3] == ['docker', 'volume', 'inspect']:
            return SimpleNamespace(returncode=1, stdout='')
        if 'sha256sum' in command:
            lines = []
            for path in command[command.index('sha256sum') + 1:]:
                host = pdk / path.split(f'/pdk/{name}/', 1)[1]
                lines.append(f'{hashlib.sha256(host.read_bytes()).hexdigest()}  {path}')
            return SimpleNamespace(returncode=0, stdout='\n'.join(lines) + '\n')
        return SimpleNamespace(returncode=0, stdout='')
    monkeypatch.setattr(subprocess, 'run', fake_run)
    monkeypatch.setattr(cw, '_send', lambda files, base, command, *, prefix='', log: sent.append((files, base, command, prefix)))
    volume = cw.pdk_volume(pdk, 'fixture-image', out, pdk_name=name, **kwargs)
    return volume, commands, sent, json.loads((out / 'pdk-transport.json').read_text()), pdk, rels


def test_gf180_streamed_pdk_transport_is_pinned(tmp_path, monkeypatch):
    """GF180 values are exactly the historical ones: attested files, lib suffix, volume name, tar prefix, mount."""
    import hashlib
    volume, commands, sent, record, pdk, rels = run_pdk_volume(tmp_path, monkeypatch, 'gf180mcuD')
    lib = 'gf180mcu_fd_sc_mcu7t5v0'
    historical = GF180_ATTESTED + [f'libs.ref/{lib}/gds/{lib}.gds', f'libs.ref/{lib}/lef/{lib}.lef',
                                   f'libs.ref/{lib}/spice/{lib}.spice', f'libs.ref/{lib}/lib/{lib}__tt_025C_3v30.lib']
    expected = {rel: hashlib.sha256((pdk.resolve() / rel).read_bytes()).hexdigest() for rel in historical}
    assert record['checked_files'] == expected
    fingerprint = hashlib.sha256(json.dumps(expected, sort_keys=True).encode()).hexdigest()
    assert record['fingerprint'] == fingerprint
    assert volume == record['volume'] == f'mg-ams-gf180mcud-{fingerprint[:16]}'
    assert sent[0][3] == 'gf180mcuD' and sent[0][2][-2:] == ['-C', '/pdk']
    sums = next(c for c in commands if 'sha256sum' in c)
    assert sums[sums.index('sha256sum') + 1:] == [f'/pdk/gf180mcuD/{rel}' for rel in historical]
    assert f'{volume}:/pdk:ro' in sums


@pytest.mark.parametrize('name', ['gf180mcuD', 'sky130A'])
def test_streamed_pdk_transport_follows_the_profile(tmp_path, monkeypatch, name):
    from mg import pdk_profile
    profile = pdk_profile.by_name(name)
    spec = PDK_LAYOUT[name]
    volume, commands, sent, record, pdk, rels = run_pdk_volume(tmp_path, monkeypatch, name)
    assert spec['attested'] == ['SOURCES', profile.tech_file_rel, profile.model_file_rel, profile.lvs_file_rel]
    assert set(record['checked_files']) == set(rels)
    assert volume.startswith(f'mg-ams-{name.lower()}-') and len(volume) == len(f'mg-ams-{name.lower()}-') + 16
    assert sent[0][3] == name and sent[0][1] == pdk.resolve()
    sums = next(c for c in commands if 'sha256sum' in c)
    assert all(p.startswith(f'/pdk/{name}/') for p in sums[sums.index('sha256sum') + 1:])
    lib_rel = profile.integration['librelane']['lib_file'].removeprefix('pdk_dir::').format(library=spec['library'])
    assert lib_rel in record['checked_files']


def test_streamed_pdk_transport_rejects_a_pdk_without_attested_files(tmp_path, monkeypatch):
    """A PDK missing an attested file fails closed; a PDK of another name is not silently GF180."""
    from mg import container_workspace as cw
    pdk, out, rels = fake_pdk(tmp_path, 'sky130A')
    (pdk / 'libs.tech/netgen/sky130A_setup.tcl').unlink()
    with pytest.raises(FileNotFoundError):
        cw.pdk_volume(pdk, 'fixture-image', out, pdk_name='sky130A')
    with pytest.raises(Exception, match='unknown PDK'):
        cw.pdk_volume(pdk, 'fixture-image', out, pdk_name='nonexistent')
