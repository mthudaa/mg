#!/usr/bin/env python3
"""Regression tests for the default multi-module GDS integration script."""

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest

import gdstk


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "integrate_modules.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("integrate_modules", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class DefaultIntegrationInputs(unittest.TestCase):
    def test_default_module_configs_resolve_to_existing_gds(self):
        module = _load_script()

        for module_spec in module.MODULE_SPECS:
            config_path = ROOT / module_spec.config
            with self.subTest(module=module_spec.name):
                self.assertTrue(config_path.is_file(), f"missing {config_path}")
                gds_path, resolution = module.resolve_gds(config_path, ROOT)
                self.assertTrue(gds_path.is_file(), f"missing {gds_path}")
                self.assertFalse(resolution["fallback_used"])
                config = module._load_config(config_path)
                cell_name = module._resolve_top_layout(config)
                self.assertEqual(cell_name, module_spec.name)
                library = gdstk.read_gds(str(gds_path))
                cell = module._top_cell(library, cell_name, gds_path)
                self.assertEqual(cell.name, module_spec.name)

    def test_missing_named_cell_rejects_an_unrelated_single_top(self):
        module = _load_script()
        library = gdstk.Library()
        library.add(gdstk.Cell("strongarm_comparator"))

        with self.assertRaisesRegex(ValueError, "comparator_core.*absent"):
            module._top_cell(library, "comparator_core", Path("input.gds"))

    def test_default_wrapper_imports_the_three_historical_cells(self):
        module = _load_script()

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "wrapper.gds"
            manifest = module.build_wrapper(output, root=ROOT)
            library = gdstk.read_gds(str(output))
            wrapper = next(cell for cell in library.cells
                           if cell.name == manifest["wrapper_cell"])
            self.assertEqual(
                {reference.cell_name for reference in wrapper.references},
                {"comparator_core", "ota_5t", "vref_1v2"},
            )
            self.assertTrue(all(not item["fallback_used"] for item in manifest["modules"]))
            self.assertEqual(manifest["electrical_routing"], "NOT RUN")
            self.assertEqual(manifest["lvs_status"], "NOT RUN")

    def test_top_layout_variable_expands_to_top_source(self):
        module = _load_script()

        self.assertEqual(
            module._resolve_top_layout(
                {"TOP_LAYOUT": "$TOP_SOURCE", "TOP_SOURCE": "ota_5t"}
            ),
            "ota_5t",
        )


if __name__ == "__main__":
    unittest.main()


def test_cli_default_wrapper_goes_to_home_output_root(tmp_path,monkeypatch):
    import json
    module=_load_script()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('HOME',str(tmp_path/'home'))
    monkeypatch.delenv('MG_OUT',raising=False)
    monkeypatch.setattr(module,'_pdk_pin_layers',lambda pdk='gf180mcuD':((81,0),(81,10)))
    assert module.main([])==0
    outputs=list((tmp_path/'home/mg/runs/integration').rglob('mg_analog_wrapper.gds'))
    assert len(outputs)==1
    library=gdstk.read_gds(str(outputs[0]))
    wrapper=next(c for c in library.cells if c.name=='mg_analog_wrapper')
    assert {r.cell_name for r in wrapper.references}=={'comparator_core','ota_5t','vref_1v2'}
    manifest=json.loads(outputs[0].with_name('integration_manifest.json').read_text())
    assert manifest['electrical_routing']=='NOT RUN'


def test_librelane_default_uses_override_and_avoids_legacy_output_search(tmp_path,monkeypatch):
    import mg.integrate
    module=_load_script()
    generated=tmp_path/'selected-output'
    monkeypatch.setenv('MG_OUT',str(generated))
    calls=[]
    def integrate(top,roots,outdir,**kwargs):
        calls.append((roots,Path(outdir)))
        assert Path(outdir).is_relative_to(tmp_path)
        Path(outdir).mkdir(parents=True,exist_ok=True)
        (Path(outdir)/'config.json').write_text('{}')
        return {'modules':['fixture'],'librelane':{'status':'NOT RUN'}}
    monkeypatch.setattr(mg.integrate,'integrate',integrate)
    assert module.main(['--librelane'])==0
    roots,destination=calls[0]
    assert destination.parent==generated/'integration'
    assert str(generated) in roots
    assert str(ROOT/'outputs') not in roots
    explicit=tmp_path/'chosen'
    assert module.main(['--librelane','--outdir',str(explicit)])==0
    assert calls[1][1]==explicit


SKY_CELLS=('strongarm_sky130','ota_5t_sky130','vref_bgr_sky130')


def _fake_sky130_blocks(out_root):
    """Tiny stand-ins for the three generated macros, where the block configs point."""
    for cell in SKY_CELLS:
        directory=out_root/'wrapper-blocks'/'sky130A'/cell
        directory.mkdir(parents=True)
        library=gdstk.Library();top=gdstk.Cell(cell)
        top.add(gdstk.rectangle((0,0),(40,30),layer=71,datatype=20));library.add(top)
        library.write_gds(str(directory/f'{cell}.gds'))


def test_sky130_wrapper_places_the_generated_macros_with_profile_pins(tmp_path,monkeypatch):
    import hashlib,json
    module=_load_script()
    monkeypatch.setenv('MG_OUT',str(tmp_path/'out'))
    _fake_sky130_blocks(tmp_path/'out')
    seen=[]
    monkeypatch.setattr(module,'_pdk_pin_layers',lambda pdk='gf180mcuD':seen.append(pdk) or ((71,20),(71,5)))
    manifest=module.build_wrapper(tmp_path/'w.gds',root=ROOT,pdk='sky130A')
    assert seen==['sky130A']
    assert manifest['pdk']=='sky130A' and manifest['pin_layers']=={'metal':[71,20],'label':[71,5]}
    assert [m['name'] for m in manifest['modules']]==list(SKY_CELLS)
    for entry in manifest['modules']:
        assert entry['provenance']['source_netlist'].startswith('tests/netlists/sky130/')
        assert entry['layout_sha256']==hashlib.sha256(Path(entry['resolved_layout']).read_bytes()).hexdigest()
        assert not entry['fallback_used']
    wrapper=next(c for c in gdstk.read_gds(str(tmp_path/'w.gds')).cells if c.name=='mg_analog_wrapper')
    assert {r.cell_name for r in wrapper.references}==set(SKY_CELLS)
    assert len(manifest['pin_allocations'])==16


def test_gf180_wrapper_manifest_has_no_provenance_keys_and_names_gf180(tmp_path,monkeypatch):
    module=_load_script()
    monkeypatch.setattr(module,'_pdk_pin_layers',lambda pdk='gf180mcuD':((81,0),(81,10)))
    manifest=module.build_wrapper(tmp_path/'w.gds',root=ROOT)
    assert manifest['pdk']=='gf180mcuD'
    assert all('provenance' not in m and 'layout_sha256' not in m for m in manifest['modules'])


def test_sky130_wrapper_without_generated_macros_asks_for_prepare_blocks(tmp_path,monkeypatch):
    import pytest
    module=_load_script()
    monkeypatch.setenv('MG_OUT',str(tmp_path/'empty'))
    monkeypatch.setattr(module,'_pdk_pin_layers',lambda pdk='gf180mcuD':((71,20),(71,5)))
    with pytest.raises(FileNotFoundError,match='prepare-blocks'):
        module.build_wrapper(tmp_path/'w.gds',root=ROOT,pdk='sky130A')   # no silent same-name fallback


def test_unsupported_pdk_is_rejected(tmp_path):
    import pytest
    module=_load_script()
    with pytest.raises(ValueError,match='unsupported PDK'):
        module.build_wrapper(tmp_path/'w.gds',root=ROOT,pdk='gf180mcuA')
    with pytest.raises(SystemExit):
        module._parse_args(['--pdk','gf180mcuA'])


def test_pin_layers_come_from_the_profile_gl_ayout_pdk():
    import pytest
    pytest.importorskip('glayout')
    module=_load_script()
    assert module._pdk_pin_layers('gf180mcuD')==((81,0),(81,10))
    assert module._pdk_pin_layers('sky130A')==((71,20),(71,5))


def test_librelane_mode_passes_pdk_and_supply_map_and_maps_not_available(tmp_path,monkeypatch):
    import json,mg.integrate
    module=_load_script()
    monkeypatch.setenv('MG_OUT',str(tmp_path))
    calls=[]
    def integrate(top,roots,outdir,**kwargs):
        calls.append(kwargs)
        return {'modules':['m'],'librelane':{'status':'NOT AVAILABLE','reason':'no image'}}
    monkeypatch.setattr(mg.integrate,'integrate',integrate)
    assert module.main(['--librelane','--run','--pdk','sky130A','--supply-map','{"u":{"VDD":"vdd"}}'])==3
    assert calls[0]['pdk']=='sky130A' and calls[0]['supply_map']=={'u':{'VDD':'vdd'}} and calls[0]['run'] is True
    assert module.main(['--librelane'])==3 and calls[1]['pdk']=='gf180mcuD'
    import pytest
    with pytest.raises(ValueError):
        module._load_supply_map('../x.json')


def test_supply_map_file_rejects_absolute_paths_and_traversal(tmp_path):
    import pytest
    module=_load_script()
    absolute=tmp_path/'map.json'
    absolute.write_text('{"u":{"VDD":"vdd"}}')
    for bad in (str(absolute),'/etc/map.json','a/../b.json','../x.json','.env.json','map.txt'):
        with pytest.raises(ValueError):
            module._load_supply_map(bad)
    assert module._load_supply_map('{"u":{"VDD":"vdd"}}')=={'u':{'VDD':'vdd'}}   # inline JSON still fine
    assert module._load_supply_map(None) is None


def _prepare_fixture(tmp_path,monkeypatch,result):
    import mg.pipeline
    module=_load_script()
    monkeypatch.setenv('MG_OUT',str(tmp_path))
    calls=[]
    def generate(text,**kw):
        calls.append(kw)
        cell=kw['outdir'].rsplit('/',1)[-1]
        gds=Path(kw['outdir'])/f'{cell}.gds'
        gds.parent.mkdir(parents=True,exist_ok=True);gds.write_bytes(b'gds')
        return {'gds_path':str(gds),**result,'drc_signoff':{'verdict':'PASS'},'lvs':{'match':True}}
    monkeypatch.setattr(mg.pipeline,'spice_to_gds_with_checks',generate)
    return module,calls


def test_prepare_blocks_accepts_only_all_pass_and_validated_macros(tmp_path,monkeypatch):
    import json
    module,calls=_prepare_fixture(tmp_path,monkeypatch,{'all_pass':True,'macro':{'status':'PASS'}})
    summary=module.prepare_blocks('sky130A',root=ROOT)
    assert summary['status']=='PASS' and len(calls)==3
    assert all(c['pdk']=='sky130A' and c['macro_config']['guardring']=='ordinary' for c in calls)
    record=json.loads((tmp_path/'wrapper-blocks/sky130A/prepare_blocks.json').read_text())
    assert [b['cell'] for b in record['blocks']]==list(SKY_CELLS)


def test_prepare_blocks_fails_when_a_leg_or_macro_validation_fails(tmp_path,monkeypatch):
    for result in ({'all_pass':False,'macro':{'status':'PASS'}},{'all_pass':True,'macro':{'status':'FAIL'}},{'all_pass':True}):
        module,_=_prepare_fixture(tmp_path/str(len(str(result))),monkeypatch,result)
        assert module.prepare_blocks('sky130A',root=ROOT)['status']=='FAIL'
    import pytest
    with pytest.raises(ValueError):
        module.prepare_blocks('gf180mcuD',root=ROOT)
