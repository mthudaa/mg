"""GF180 Magic compatibility preserves design checks and physical pin order."""
from pathlib import Path
import sys
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

OLD='templayer missing_nwell *nsd,*mvnsd,*pdiff,*mvpdiff,*pdiode,pdiffres,mvpdiffres,pfet,mvpfet,mvnvaractor\n and-not dnwell,nwell'


def test_patch_only_recognizes_native_nbase_as_existing_nwell():
    from mg.magic_compat import patch_native_nbase_rule
    source='before\n '+OLD+'\nother untouched rules\n'
    patched,applied=patch_native_nbase_rule(source)
    assert applied
    assert 'and-not dnwell,nwell,nbase' in patched
    assert patched.replace('dnwell,nwell,nbase','dnwell,nwell')==source
    assert 'templayer missing_nwell' in patched
    assert patch_native_nbase_rule(patched)==(patched,False)


def test_changed_rule_is_not_guessed_or_weakened():
    from mg.magic_compat import patch_native_nbase_rule
    source=OLD.replace('and-not dnwell,nwell','and-not dnwell,unknown_well')
    assert patch_native_nbase_rule(source)==(source,False)


def test_pnp_ebc_to_cbe_preserves_every_other_model_and_is_idempotent():
    from mg.magic_compat import normalize_pnp_order
    source='* raw extraction\n.subckt top C B E\nX1 E B C pnp_05p00x05p00 par=2\nX2 D G S B nfet_03v3 W=2u L=1u\nX3 E B C unknown_pnp\n.ends\n'
    fixed,count=normalize_pnp_order(source,{'pnp_05p00x05p00'})
    assert count==1
    assert 'X1 C B E pnp_05p00x05p00 par=2' in fixed
    assert 'X2 D G S B nfet_03v3 W=2u L=1u' in fixed
    assert 'X3 E B C unknown_pnp' in fixed
    assert normalize_pnp_order(fixed,{'pnp_05p00x05p00'})==(fixed,0)


def test_normalization_preserves_raw_deck_and_full_hash_evidence(tmp_path):
    from mg.magic_compat import normalize_pnp_file
    import hashlib
    deck=tmp_path/'chip.spice'
    original='* raw\n.subckt chip C B E\nX1 E B C pnp_05p00x05p00\n.ends\n'
    deck.write_text(original)
    record=normalize_pnp_file(deck,models={'pnp_05p00x05p00'},evidence={'source':'test'})
    assert Path(record['raw_path']).read_text()==original
    assert record['raw_sha256']==hashlib.sha256(original.encode()).hexdigest()
    assert record['normalized_sha256']==hashlib.sha256(deck.read_bytes()).hexdigest()
    assert record['count']==1
    assert 'X1 C B E pnp_05p00x05p00' in deck.read_text()
    assert normalize_pnp_file(deck,models={'pnp_05p00x05p00'},evidence={})['count']==0


def test_per_run_copy_leaves_installed_technology_untouched(tmp_path):
    from mg.magic_compat import prepare_magic_technology
    from types import SimpleNamespace
    import hashlib,json
    source=tmp_path/'source.tech';source.write_text('header\n '+OLD+'\nfooter\n')
    rc=tmp_path/'source.magicrc';rc.write_text('# original rc\n')
    original=source.read_bytes()
    cfg=SimpleNamespace(pdk='gf180mcuD',magic_techfile=source,magicrc=rc)
    record=prepare_magic_technology(tmp_path/'run',cfg)
    assert source.read_bytes()==original
    assert record['original_sha256']==hashlib.sha256(original).hexdigest()
    assert record['patched_sha256']==hashlib.sha256(Path(record['patched_tech']).read_bytes()).hexdigest()
    assert json.loads(Path(record['manifest']).read_text())['patched_expression'].endswith('dnwell,nwell,nbase')
    assert Path(record['rcfile']).parent==tmp_path/'run'/'magic_compat'


def _container_adapter_fixture(tmp_path, native, declaration):
    """Exercise the container wrappers against a synthetic installed PDK."""
    import importlib.util
    from mg.magic_compat import _OLD_RULE
    script=Path(__file__).resolve().parents[1]/'scripts/qualify_macro_integration.py'
    spec=importlib.util.spec_from_file_location('container_bjt_qualification',script)
    qualification=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(qualification)
    pdk=tmp_path/'pdk'
    magic=pdk/'libs.tech/magic'
    magic.mkdir(parents=True)
    (magic/'gf180mcuD.tech').write_text(_OLD_RULE+'\n'+native+'\n')
    (magic/'gf180mcuD.magicrc').write_text('# installed rc\n')
    models=pdk/'libs.tech/ngspice'
    models.mkdir()
    (models/'sm141064.ngspice').write_text(declaration+'\n.ends\n')
    out=tmp_path/'out'
    out.mkdir()
    return qualification,pdk,out


@pytest.mark.parametrize('family,pins,expected,count', [
    ('pnp','emitter base collector','collector base emitter',1),
    ('npn','collector base emitter substrate','collector base emitter substrate',0),
])
def test_container_bjt_mapping_preserves_native_deck_and_active_evidence(
        tmp_path,family,pins,expected,count):
    import hashlib,json
    model=family+'_05p00x05p00'
    native=(f'device msubcircuit {model} pnp *pdiff pwell,space/w error a1>24.0 a1<26.0'
            if family=='pnp' else
            f'device msubcircuit {model} npn *ndiff dnwell space/w error a1>24.0 a1<26.0')
    terminals='c b e' if family=='pnp' else 'c b e s'
    qualification,pdk,out=_container_adapter_fixture(
        tmp_path,native,f'.subckt {model} {terminals} par=1 dtemp=0')
    tech=pdk/'libs.tech/magic/gf180mcuD.tech'
    models=pdk/'libs.tech/ngspice/sm141064.ngspice'
    tech_before,models_before=tech.read_bytes(),models.read_bytes()
    raw=out/'native.spice'
    original=(f'X1 {pins} {model} par=2 dtemp=7\n'
              'X2 a b c unrelated_pnp\n').encode()
    raw.write_bytes(original)
    record=qualification.normalize_container_pnp(raw,out,pdk,'case')
    assert record['status']=='PASS' and record['checked_count']==1
    assert record['count']==count
    assert raw.read_bytes()==Path(record['raw_path']).read_bytes()==original
    assert tech.read_bytes()==tech_before and models.read_bytes()==models_before
    assert record['raw_sha256']==record['source_sha256']==hashlib.sha256(original).hexdigest()
    delivered=Path(record['normalized_path'])
    assert f'X1 {expected} {model} par=2 dtemp=7' in delivered.read_text()
    assert 'X2 a b c unrelated_pnp' in delivered.read_text()
    assert record['normalized_sha256']==hashlib.sha256(delivered.read_bytes()).hexdigest()
    evidence=json.loads(Path(record['manifest']).read_text())['evidence']
    assert evidence['technology_sha256']==hashlib.sha256(tech_before).hexdigest()
    assert evidence['models_sha256']==hashlib.sha256(models_before).hexdigest()
    assert evidence['mappings'][model]['technology_declaration']==native


@pytest.mark.parametrize('native,terminals', [
    # The old fixture's missing recognition predicates must stay rejected.
    ('device msubcircuit pnp_05p00x05p00 pnp *pdiff pwell,space/w error','c b e'),
    ('device msubcircuit pnp_05p00x05p00 pnp *pdiff pwell,space/w error a1>24.0','c b e'),
    ('device msubcircuit pnp_05p00x05p00 pnp *pdiff nwell error a1>24.0 a1<26.0','c b e'),
    ('device msubcircuit pnp_05p00x05p00 pnp *pdiff pwell,space/w error a1>24.0 a1<26.0','e b c'),
])
def test_container_rejects_unqualified_bjt_evidence_without_rewriting_source(
        tmp_path,native,terminals):
    from mg.magic_compat import BJTOrderError
    qualification,pdk,out=_container_adapter_fixture(
        tmp_path,native,f'.subckt pnp_05p00x05p00 {terminals}')
    raw=out/'native.spice'
    original=b'X1 emitter base collector pnp_05p00x05p00\n'
    raw.write_bytes(original)
    tech=pdk/'libs.tech/magic/gf180mcuD.tech'
    tech_before=tech.read_bytes()
    with pytest.raises(BJTOrderError,match='no qualified active model/technology mapping'):
        qualification.normalize_container_pnp(raw,out,pdk,'case')
    assert raw.read_bytes()==original and tech.read_bytes()==tech_before
    assert not (out/'case-pnp-normalization.json').exists()
    assert not (out/'case-normalized.bjt-order.json').exists()


def _real_pnp_fixture(tmp_path,missing_well=False):
    from mg import config,pdk_profile
    profile=pdk_profile.load('gf180mcuD')
    if not profile.installed():
        pytest.skip('GF180 PDK unavailable')
    try:
        config.magic_bin()
    except config.ToolError as e:
        pytest.skip(str(e))
    from mg.fixed_cells import build_fixed_device
    from mg.utils import write_gds_foundry
    from glayout import gf180
    import gdsfactory as gf
    native=build_fixed_device(profile,'pnp_05p00x05p00')
    import hashlib
    name=('missing_pnp_well' if missing_well else 'native_pnp_order')+'_'+hashlib.sha256(str(tmp_path).encode()).hexdigest()[:6]
    top=gf.Component(name)
    for layer,polys in native.get_polygons(by_spec=True).items():
        if missing_well and layer==gf180.get_glayer('nwell'):
            continue
        for polygon in polys:
            top.add_polygon(polygon,layer=layer)
    for term in ['c','b','e']:
        x,y=native.ports[term+'_N'].center
        top.add_polygon([(x-.19,y-.19),(x+.19,y-.19),(x+.19,y+.19),(x-.19,y+.19)],
                        layer=gf180.get_glayer('met2_pin'))
        top.add_label(term.upper(),position=(x,y),layer=gf180.get_glayer('met2_label'))
    path=tmp_path/(name+'.gds')
    write_gds_foundry(top,str(path))
    return profile,path,name


def test_real_native_pnp_passes_drc_but_missing_nwell_still_fails(tmp_path):
    from mg.checks import run_drc
    profile,gds,name=_real_pnp_fixture(tmp_path)
    with profile.env():
        valid=run_drc(str(gds),cell_name=name,workdir=str(tmp_path/'valid'))
    assert valid['clean'],valid['summary']
    from mg.magic_compat import _OLD_RULE,read_tech_text
    from mg import config
    with profile.env():
        old_rule_present=_OLD_RULE in read_tech_text(config.pdk_config().magic_techfile)
    if old_rule_present:
        # open_pdks c6d73a35: the stock rule does not know nbase, so MG patches it
        assert valid['compatibility']['original_sha256']!=valid['compatibility']['patched_sha256']
    else:
        # open_pdks 2fdf40d5 fixed the rule upstream (`and-not dnwell,nwell,pnp`):
        # nothing to patch, and the stock technology is what ran
        assert not valid.get('compatibility')
    # GDS import infers diffusion types from wells, so deleting a GDS well
    # also changes the interpreted material. Paint a deliberately invalid
    # native pdiff tile to test this specific rule remains active.
    from mg.magic_compat import prepare_magic_technology
    from mg import config
    from mg.checks import run_tool
    invalid_dir=tmp_path/'invalid';invalid_dir.mkdir()
    mag=invalid_dir/'invalid.mag'
    mag.write_text('magic\ntech gf180mcuD\nmagscale 1 10\ntimestamp 0\n<< pdiff >>\nrect 0 0 1000 1000\n<< end >>\n')
    with profile.env():
        adapter=prepare_magic_technology(invalid_dir,config.pdk_config())
        # no adapter when the installed technology already handles nbase natively
        rcfile=adapter['rcfile'] if adapter else str(config.pdk_config().magicrc)
        script=invalid_dir/'invalid.tcl'
        script.write_text('load {'+str(mag)+'}\nselect top cell\ndrc style drc(full)\ndrc check\ndrc catchup\nputs [drc listall why]\nquit -noprompt\n')
        invalid=run_tool('magic',[config.magic_bin(),'-dnull','-noconsole','-rcfile',rcfile,str(script)],stage='test_missing_nwell',workdir=str(invalid_dir))
    assert 'P-diffusion and N-ohmic must be over N-well' in invalid['output']


def test_real_native_pnp_extraction_is_mapped_to_declared_cbe(tmp_path):
    from mg.checks import extract_layout_netlist
    profile,gds,name=_real_pnp_fixture(tmp_path)
    with profile.env():
        extracted=extract_layout_netlist(str(gds),cell_name=name,workdir=str(tmp_path/'extract'))
    assert extracted['success'],extracted['message']
    record=extracted['pnp_normalization']
    # The qualified mapping depends on the installed technology: Magic extracts
    # E B C with open_pdks c6d73a35 (reordered to the model's C B E) and already
    # C B E with 2fdf40d5 (identity). The physical probe below must agree with
    # whichever mapping the declaration form qualified.
    from mg import config
    from mg.magic_compat import supported_bjt_mappings
    with profile.env():
        mapping=supported_bjt_mappings(config.pdk_config())[0]['pnp_05p00x05p00']
    assert mapping['target_order']==['c','b','e']
    source=[t.upper() for t in mapping['source_order']]
    assert record['count']==(0 if source==['C','B','E'] else 1)
    raw=Path(record['raw_path']).read_text()
    fixed=Path(extracted['netlist_path']).read_text()
    raw_line=next(l.split() for l in raw.splitlines() if ' pnp_05p00x05p00' in l)
    fixed_line=next(l.split() for l in fixed.splitlines() if ' pnp_05p00x05p00' in l)
    assert raw_line[1:4]==source
    assert fixed_line[1:4]==['C','B','E']
