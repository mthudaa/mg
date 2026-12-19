"""Every GF180 fixture must have explicit, valid external OP stimulus."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tests'))
import fixtures
from mg.analysis import Testbench as CircuitTestbench


def test_each_gf180_fixture_has_complete_nominal_stimulus(tmp_path):
    for name in fixtures.names():
        text = fixtures.load(name)
        cell = next(line.split()[1] for line in text.splitlines() if line.lower().startswith('.subckt'))
        ports = CircuitTestbench._ports_from_netlist(text,cell)
        supplied = {port: 0 if port.lower() == 'vss' else 3.3
                    for port in ports if port.lower() in {'vdd','vss'}}
        stimuli = fixtures.nominal_stimulus(name)
        bench = CircuitTestbench(text,cell,pdk='gf180mcuD',supplies=supplied,
                  sources=stimuli['sources'],isources=stimuli['isources'],
                  workdir=str(tmp_path/name))
        bench.validate_stimulus()


def test_unknown_fixture_stimulus_fails_explicitly():
    import pytest
    with pytest.raises(ValueError,match='nominal stimulus'):
        fixtures.nominal_stimulus('not-a-known-circuit')
