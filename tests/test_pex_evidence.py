"""A requested extraction mode or stale file is not successful extraction."""
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_failed_pex_process_cannot_reuse_stale_netlist(tmp_path,monkeypatch):
    from mg import checks
    monkeypatch.setattr(checks,'_check_env',lambda:None)
    monkeypatch.setattr(checks,'_check_script',lambda p:None)
    monkeypatch.setattr(checks._config,'magic_bin',lambda:'magic')
    monkeypatch.setattr(checks.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=1,stdout='',stderr='extraction failed'))
    gds=tmp_path/'c.gds';gds.write_bytes(b'fixture')
    stale=tmp_path/'c.pex.spice';stale.write_text('.subckt c a b\nC1 a b 1p\n.ends c\n')
    r=checks.run_pex(str(gds),cell_name='c',workdir=str(tmp_path),mode=3)
    assert r['pex_path'] is None
    assert stale.exists() # failed evidence is preserved


def test_parasitic_counts_do_not_count_designed_resistors_as_interconnect():
    from mg.pex import extraction_inventory
    m=extraction_inventory('.subckt c a b\nXR1 a b 0 ppolyf_u_1k r_width=1u r_length=10u\nC0 a 0 .1f\nXM1 b a 0 0 nfet_03v3 W=1u L=1u\n.ends\n')
    assert m['resistors']==0 and m['capacitors']==1 and m['devices']==2
    assert not m['has_interconnect_rc']
    assert extraction_inventory('R0 a a.t0 2\nC0 a.t0 0 .1f\n')['has_interconnect_rc']


def test_pex_runs_in_its_output_directory(tmp_path,monkeypatch):
    from mg import checks
    monkeypatch.setattr(checks,'_check_env',lambda:None)
    monkeypatch.setattr(checks,'_check_script',lambda p:None)
    monkeypatch.setattr(checks._config,'magic_bin',lambda:'magic')
    calls=[]
    def run(*a,**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(returncode=1,stdout='',stderr='fixture')
    monkeypatch.setattr(checks.subprocess,'run',run)
    gds=tmp_path/'c.gds';gds.write_bytes(b'fixture')
    checks.run_pex(str(gds),cell_name='c',workdir=str(tmp_path/'rc'),mode=3)
    assert calls[0].get('cwd')==str(tmp_path/'rc')


def test_full_rc_script_keeps_only_top_labels_and_uses_modern_extraction():
    # Child aliases are ideal SPICE shorts across an extracted wire resistance.
    # This protects the specific failure demonstrated by the powered coupon.
    from mg import checks
    script=Path(checks.IIC_PEX).read_text()
    assert 'flatten -dotoplabels' in script
    assert 'extresist threshold 0' in script
    assert 'extresist tolerance 10' not in script
