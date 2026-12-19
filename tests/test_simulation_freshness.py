"""A failed solver must not publish data left by an earlier simulation."""
from types import SimpleNamespace


def test_failed_run_does_not_return_old_waveforms(tmp_path,monkeypatch):
    from mg import simulation
    (tmp_path/'tran.dat').write_text('0 1\n1 1\n')
    (tmp_path/'old.raw').write_bytes(b'previous simulation')
    monkeypatch.setattr(simulation.subprocess,'run',lambda *a,**kw:SimpleNamespace(
        returncode=1,stdout='',stderr='model not found'))
    r=simulation.run_spice('* invalid model fixture\n.end\n',workdir=str(tmp_path))
    assert r['dat_paths']==[] and r['raw_path'] is None
    assert (tmp_path/'tran.dat').exists() # preserve failed and historical evidence
