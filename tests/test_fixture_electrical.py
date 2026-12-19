"""GF180 fixture behavior: explicit bias, current flow and observable response.

Nominal functional contracts, not corner qualification or tapeout specifications.
Complemented by test_dynamic_fixture_electrical.py for clocks/oscillation/startup.
"""
import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
import unittest
from datetime import datetime, timezone
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from mg.analysis import Testbench as CircuitTestbench
from mg.pdk_profile import load
from mg.measure import measure_ota

READY = bool(shutil.which('ngspice')) and load('gf180mcuD').installed()


@unittest.skipUnless(READY, 'ngspice and gf180mcuD required')
class FixtureElectricalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        label = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S') + '-' + uuid4().hex[:6]
        cls.directory = ROOT / 'outputs/ota-audit/functional' / label
        cls.directory.mkdir(parents=True)
        cls.records = {}

    @classmethod
    def tearDownClass(cls):
        expected = {'inverter', 'ota_5t', 'ota_bb', 'rc_filter', 'vref_cmos_1v2', 'vref_bgr_1v2'}
        result = {'status': 'PASS' if set(cls.records) == expected else 'PARTIAL',
                  'pdk': 'gf180mcuD', 'corner': 'typical', 'temperature_c': 27,
                  'scope': 'Nominal electrical behavior; no PVT/performance sign-off',
                  'circuits': cls.records}
        (cls.directory / 'summary.json').write_text(json.dumps(result, indent=2)+'\n')

    def bench(self, name, tag='', *, sources=None, supplies=None, isources=None, probes=None, loads=None):
        text = (ROOT / 'tests/netlists' / (name+'.spice')).read_text()
        if supplies is None:
            supplies = {'vdd': 3.3, 'vss': 0} if name not in {'rc_filter', 'vref_cmos_1v2', 'vref_bgr_1v2'} else {'VSS': 0}
        return CircuitTestbench(text, name, pdk='gf180mcuD', supplies=supplies,
                         sources=sources, isources=isources, probes=probes,
                         loads=loads, workdir=str(self.directory / name / (tag or 'default')))

    def finite(self, result, probes):
        self.assertTrue(result.ok, result.stderr + result.stdout[-2000:])
        for probe in probes:
            values = result.get(probe) if result.analysis != 'op' else [result.value(probe)]
            self.assertTrue(values, probe)
            self.assertTrue(all(math.isfinite(value) for value in values), probe)

    def record(self, name, **metrics):
        path = ROOT / 'tests/netlists' / (name+'.spice')
        self.records[name] = {'status': 'PASS', 'source': str(path.relative_to(ROOT)),
                             'source_sha256': hashlib.sha256(path.read_bytes()).hexdigest(), **metrics}

    def test_inverter_changes_state_with_input(self):
        tb = self.bench('inverter', sources={'in': 0}, probes=['in','out','i(Vsupply0)'])
        result = tb.dc('in', 0, 3.3, .05)
        self.finite(result, ['out','i(Vsupply0)'])
        self.assertGreater(result.get('out')[0], 3.0)
        self.assertLess(result.get('out')[-1], .3)
        self.record('inverter', high_v=result.get('out')[0], low_v=result.get('out')[-1])

    def ota(self, name, input_minus, node, body_bias=None):
        sources = {'inp': 1.65, input_minus: 1.65, 'vb': .8, **(body_bias or {})}
        currents = [f'@m.xdut.xm{i}.m0[id]' for i in (1,2,5)]
        probes = ['out',f'v(xdut.{node})','i(Vsupply0)',*currents]
        tb = self.bench(name, 'op', sources=sources, probes=probes)
        op = tb.op();self.finite(op,probes)
        i1,i2,tail = (op.value(p) for p in currents)
        self.assertGreater(i1,1e-7);self.assertGreater(i2,1e-7);self.assertGreater(tail,1e-7)
        self.assertLess(abs(i1-i2)/max(i1,i2), .02)
        self.assertLess(abs(tail-i1-i2)/tail,.02)
        self.assertTrue(.2 < op.value('out') < 3.1)
        dc = self.bench(name,'differential',sources=sources,probes=['out']).dc('inp',1.649,1.651,.0001)
        self.finite(dc,['out'])
        response = dc.get('out')[-1]-dc.get('out')[0]
        # The two fixtures connect inp to opposite sides of the mirror load.
        polarity = -1 if name == 'ota_5t' else 1
        self.assertGreater(polarity*response,.01,'OTA must amplify with its schematic polarity')
        measurement = measure_ota(tb.netlist,out='out',inp='inp',inn=input_minus,
                    bias={'vb':.8, **(body_bias or {})},vcm=1.65,pdk='gf180mcuD',
                    workdir=str(self.directory/name/'ac'))
        self.assertGreater(measurement['metrics'].get('gain_db',-999), 0)
        self.record(name, tail_current_a=tail, branch_currents_a=[i1,i2],
                    nominal_vout_v=op.value('out'), differential_response_v=response,
                    ac=measurement['metrics'], external_bias_v=.8, body_bias=body_bias)

    def test_ota_has_driven_bias_balanced_branches_and_gain(self):
        self.ota('ota_5t','inn','tail')

    def test_body_biased_ota_has_driven_body_and_differential_response(self):
        self.ota('ota_bb','inm','net2',{'vbb':0})

    def test_rc_filter_has_dc_continuity_and_transient_lag(self):
        tb = self.bench('rc_filter','op',supplies={'vss':0},sources={'vin':1},probes=['vout'])
        op=tb.op();self.finite(op,['vout']);self.assertAlmostEqual(op.value('vout'),1,delta=.01)
        tran=self.bench('rc_filter','step',supplies={'vss':0},
                       sources={'vin':'PULSE(0 1 .2n .005n .005n 5n 10n)'},
                       probes=['vin','vout']).tran('.002n','2n')
        self.finite(tran,['vin','vout'])
        lag=max(a-b for a,b in zip(tran.get('vin'),tran.get('vout')))
        self.assertGreater(lag,.1);self.assertGreater(tran.get('vout')[-1],.99)
        self.record('rc_filter', dc_output_v=op.value('vout'), maximum_step_lag_v=lag)

    def reference(self,name):
        probes=['VREF','i(Vsrc0)']
        if name=='vref_bgr_1v2':probes.append('v(xdut.va)')
        result=self.bench(name,'startup',supplies={'VSS':0},
            sources={'VDD':'PWL(0 0 1u 3.3)'},isources={'IBIAS':'PWL(0 0 1u 20u)'},
            loads={'VREF':'1p'},probes=probes).tran('10n','30u')
        self.finite(result,probes)
        value=result.get('VREF')[-1]
        self.assertTrue(.3 < value < 3.0)
        self.assertGreater(-result.get('i(Vsrc0)')[-1],1e-6)
        settled=[v for t,v in zip(result.x,result.get('VREF')) if t>25e-6]
        self.assertLess(max(settled)-min(settled),.01)
        if name=='vref_bgr_1v2':
            self.assertTrue(.4 < result.get('v(xdut.va)')[-1] < 1.0)
            self.assertTrue(1.0 < value < 1.5)
        self.record(name,vref_v=value,supply_current_a=-result.get('i(Vsrc0)')[-1],bias_current_a=20e-6)

    def test_cmos_reference_starts_with_explicit_bias(self):
        self.reference('vref_cmos_1v2')

    def test_bandgap_starts_with_biased_pnp_branches(self):
        self.reference('vref_bgr_1v2')


if __name__ == '__main__':
    unittest.main(verbosity=2)
