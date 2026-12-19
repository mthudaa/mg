"""Supply access abstracts must preserve unrelated physical-metal obstructions."""
from pathlib import Path
import pytest
import klayout.db as db
from mg.composite_bundle import lef_interface


def fixture(tmp_path,blocked=False):
    l=db.Layout();l.dbu=.001;c=l.create_cell('macro');m=l.layer(46,0)
    for x in (2,8):c.shapes(m).insert(db.Box(x*1000,5000,(x+1)*1000,39000))
    if blocked:c.shapes(m).insert(db.Box(2000,2000,3000,3000))
    gds=tmp_path/'macro.gds';l.write(str(gds))
    text='MACRO macro\n SIZE 10 BY 40 ;\n'
    for pin,x,use in [('vdd',2,'POWER'),('vss',8,'GROUND')]:
        text+=f' PIN {pin}\n DIRECTION INOUT ;\n USE {use} ;\n PORT\n LAYER Metal4 ;\n RECT {x} 5 {x+1} 39 ;\n END\n END {pin}\n'
    text+=' OBS\n LAYER Metal4 ;\n RECT 0 0 10 40 ;\n END\nEND macro\n'
    return gds,text


def test_supply_corridors_clear_only_empty_access_and_preserve_pins(tmp_path):
    from mg.macro_access import open_bottom_power_access
    gds,text=fixture(tmp_path)
    revised,report=open_bottom_power_access(gds,'macro',text)
    assert lef_interface(revised)==lef_interface(text)
    assert report['status']=='PASS' and report['cleared_obstruction_area_um2']==10
    # Actual revised obstruction geometry must leave the two access channels open.
    import re
    body=re.search(r'\bOBS\b(.*?)\n\s*END\b',revised,re.S)[1];region=db.Region()
    for kind,coords in re.findall(r'\b(RECT|POLYGON)\s+([^;]+);',body):
        values=list(map(float,coords.split()))
        if kind=='RECT':region.insert(db.Box(*[round(v*1000) for v in values]))
        else:region.insert(db.Polygon([db.Point(round(x*1000),round(y*1000)) for x,y in zip(values[::2],values[1::2])]))
    assert (region&db.Region(db.Box(2000,0,3000,5000))).is_empty()
    assert (region&db.Region(db.Box(4000,0,5000,5000))).area()==5000000


def test_supply_corridor_rejects_unrelated_metal(tmp_path):
    from mg.macro_access import open_bottom_power_access
    gds,text=fixture(tmp_path,blocked=True)
    with pytest.raises(ValueError,match='unrelated'):
        open_bottom_power_access(gds,'macro',text)
