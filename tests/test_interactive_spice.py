"""A resumed analog solver must retain its capacitor state."""
import math
import shutil
from pathlib import Path
import pytest


@pytest.mark.skipif(not shutil.which('xvfb-run') or not shutil.which('ngspice'),reason='ngspice and Xvfb required')
def test_pause_feedback_resume_is_one_continuous_transient(tmp_path):
    from mg.interactive_spice import InteractiveSpice
    deck='* RC state test\nVctrl in 0 0\nR1 in out 10k\nC1 out 0 10n\n.end\n'
    with InteractiveSpice(deck,tmp_path) as sim:
        sim.start(32e-6,600e-6,step=1e-7)
        assert abs(sim.values(['out'])['out'])<1e-6
        sim.alter({'Vctrl':1});sim.resume(160e-6)
        v=sim.values(['out'])['out']
        assert abs(v-(1-math.exp(-128e-6/100e-6)))<5e-5
        sim.alter({'Vctrl':0});sim.resume(320e-6)
        v2=sim.values(['out'])['out']
        assert abs(v2-v*math.exp(-160e-6/100e-6))<5e-5
        sim.resume(None);rows=sim.save(['out'],'continuous.dat')
        assert rows.x[0]==0 and rows.x[-1]>=600e-6
        assert len(rows.x)>1000


def test_constructor_failure_releases_solver(monkeypatch, tmp_path):
    from mg.interactive_spice import InteractiveSpice
    from unittest.mock import Mock
    process=Mock(); process.stdout=Mock()
    selector=Mock()
    monkeypatch.setattr('mg.interactive_spice.subprocess.Popen',lambda *a,**k:process)
    monkeypatch.setattr('mg.interactive_spice.selectors.DefaultSelector',lambda:selector)
    closed=[]
    monkeypatch.setattr(InteractiveSpice,'command',lambda *a:(_ for _ in ()).throw(TimeoutError('startup deadline')))
    monkeypatch.setattr(InteractiveSpice,'close',lambda self:closed.append(self.process))
    with pytest.raises(TimeoutError,match='startup deadline'):
        InteractiveSpice('* test\n.end',tmp_path)
    assert closed==[process]


def test_cleanup_timeout_does_not_replace_original_failure(monkeypatch,tmp_path):
    from mg.interactive_spice import InteractiveSpice
    import subprocess, signal
    from unittest.mock import Mock
    sim=InteractiveSpice.__new__(InteractiveSpice)
    sim.workdir=tmp_path;sim.transcript=[];sim.selector=Mock()
    sim.process=Mock(pid=12345);sim.process.poll.return_value=None
    sim.process.wait.side_effect=[subprocess.TimeoutExpired('ngspice',10),None]
    signals=[]
    monkeypatch.setattr('mg.interactive_spice.os.killpg',lambda pid,sig:signals.append((pid,sig)))
    sim.close()
    assert signals==[(12345,signal.SIGTERM)]
    sim.selector.close.assert_called_once()


def test_sparse_pause_markers_stop_at_feedback_edges(tmp_path):
    from mg.ams_cosim import _pause_marker
    from mg.interactive_spice import InteractiveSpice
    pauses=[32e-6,160e-6,170e-6,298e-6,308e-6,436e-6,446e-6,574e-6,584e-6]
    marker=_pause_marker(pauses)
    assert 'PULSE' not in marker and marker.startswith('Vbreak clock_marker 0 PWL(')
    deck='* sparse feedback stops\nVctrl in 0 0\nR1 in out 10k\nC1 out 0 10n\n'+marker+'\n.end\n'
    with InteractiveSpice(deck,tmp_path) as sim:
        sim.start(pauses[0],586e-6)
        assert abs(sim.values(['out'])['time_s']-pauses[0])<1e-9
        for pause in pauses[1:]:
            sim.resume(pause)
            assert abs(sim.values(['out'])['time_s']-pause)<1e-9
        sim.resume(None)
