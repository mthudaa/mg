"""Production script defaults use the shared root; execution is mocked."""
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


def load_script(name):
    path=Path(__file__).resolve().parents[1]/'scripts'/name
    spec=importlib.util.spec_from_file_location('output_defaults_'+path.stem,path)
    module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('override',[False,True])
def test_macro_reference_matrix_default_and_explicit_output(tmp_path,monkeypatch,override):
    module=load_script('qualify_macros.py')
    repo=tmp_path/'repo';repo.mkdir();monkeypatch.setattr(module,'ROOT',repo)
    monkeypatch.setenv('HOME',str(tmp_path/'home'));monkeypatch.delenv('MG_OUT',raising=False)
    expected=tmp_path/'home/mg/runs/macro-qualification'
    if override:
        expected=tmp_path/'custom';monkeypatch.setenv('MG_OUT',str(expected))
    monkeypatch.setattr(module,'fixtures',lambda:SimpleNamespace(names=lambda:['fixture'],path=lambda name:repo/'fixture.spice'))
    def qualify(design,mode,directory,macro_config):
        directory.mkdir(parents=True)
        (directory/'qualification.json').write_text('{"status":"NOT RUN"}')
        return {'status':'NOT RUN'}
    monkeypatch.setattr(module,'qualify',qualify)
    assert module.main(['--design','fixture','--guardring','ordinary'])==1
    assert len(list(expected.rglob('summary.json')))==1
    assert not (repo/'outputs').exists()
    explicit=tmp_path/'explicit'
    assert module.main(['--design','fixture','--guardring','ordinary','--out',str(explicit)])==1
    assert explicit.joinpath('summary.json').is_file()
    with pytest.raises(ValueError):
        module.main(['--design','fixture','--macro-config',str(expected/'config.json')])


def test_standard_cell_script_uses_output_root_without_relaxing_archive_trust(tmp_path,monkeypatch):
    module=load_script('prepare_ams_standard_cells.py')
    repo=tmp_path/'repo';repo.mkdir();generated=tmp_path/'generated'
    monkeypatch.setattr(module,'__file__',str(repo/'scripts/prepare_ams_standard_cells.py'))
    monkeypatch.setenv('MG_OUT',str(generated))
    archive=generated/'downloads/provider.tar.gz';archive.parent.mkdir(parents=True);archive.write_bytes(b'fixture')
    calls=[]
    def prepare(path,*,root,outdir):
        calls.append((path,root,outdir))
        (outdir/'dependency.json').write_text('{}')
        return {'overlay':str(outdir/'pdk')}
    monkeypatch.setattr(module,'prepare_avalon',prepare)
    module.main(['--archive',str(archive)])
    assert calls[0][0]==archive and calls[0][1]==repo
    assert calls[0][2].parent==generated/'dependencies'
    external=tmp_path/'untrusted.tar.gz';external.write_bytes(b'fixture')
    with pytest.raises(ValueError):module.main(['--archive',str(external)])
    assert len(calls)==1


def test_standard_cell_overlay_real_archive_unpack_is_external_and_source_bound(tmp_path,monkeypatch):
    import hashlib,io,tarfile
    import mg.standard_cells as cells
    from mg.composition import validate_composition
    from test_ams_composition import fixture
    repo=tmp_path/'repo';repo.mkdir();generated=tmp_path/'generated'
    monkeypatch.setenv('MG_OUT',str(generated))
    archive=generated/'downloads/provider.tar.gz';archive.parent.mkdir(parents=True)
    config=b'# pinned fixture provider config\n'
    files={'LICENSE':b'fixture license','README.md':b'fixture readme','pdk/'+cells.PROVIDER_CONFIG:config}
    with tarfile.open(archive,'w:gz') as bundle:
        for name,content in files.items():
            member=tarfile.TarInfo('gf180mcu_as_sc_mcu7t3v3-'+cells.AVALON_COMMIT+'/'+name);member.size=len(content)
            bundle.addfile(member,io.BytesIO(content))
    original=archive.read_bytes()
    monkeypatch.setattr(cells,'AVALON_SHA256',hashlib.sha256(original).hexdigest())
    monkeypatch.setattr(cells,'CONFIG_SHA256',hashlib.sha256(config).hexdigest())
    destination=generated/'dependencies/avalon'
    result=cells.prepare_avalon(archive,root=repo,outdir=destination)
    assert result['overlay']==str(destination/'pdk')
    assert (destination/'pdk'/cells.PROVIDER_CONFIG).read_bytes()==config+cells.ADDITION.encode()
    assert archive.read_bytes()==original
    cfg=fixture(repo);cfg['pdk_extension']=result['overlay']
    assert validate_composition(cfg,root=repo)['config']['pdk_extension']==result['overlay']
    outside=tmp_path/'untrusted.tar.gz';outside.write_bytes(original)
    with pytest.raises(ValueError):cells.prepare_avalon(outside,root=repo,outdir=generated/'unused')
    assert not (generated/'unused').exists()
