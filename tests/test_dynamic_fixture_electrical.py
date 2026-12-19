"""Nominal electrical contracts for the self-biased and clocked GF180 fixtures.

These are functional smoke checks, not performance or tapeout specifications.
Actual ngspice decks and waveforms are retained under outputs/ota-audit/dynamic.
"""
from pathlib import Path
import math
import shutil
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from mg.analysis import Testbench as CircuitTestbench
from mg.pdk_profile import load

READY = shutil.which('ngspice') and load('gf180mcuD').installed()


@unittest.skipUnless(READY, 'ngspice and gf180mcuD are required')
class DynamicFixtureElectricalTests(unittest.TestCase):
    def bench(self, name, *, sources=None, probes=(), loads=None, extra_lines=(), tag=None):
        text = (ROOT / 'tests' / 'netlists' / f'{name}.spice').read_text()
        return CircuitTestbench(text, name, pdk='gf180mcuD', supplies={'vss': 0},
                         sources={'vdd': 'PWL(0 0 1u 3.3)', **(sources or {})},
                         probes=probes, loads=loads, extra_lines=extra_lines,
                         workdir=str(ROOT / 'outputs/ota-audit/dynamic' / (tag or name)))

    def finite(self, result, probes):
        self.assertTrue(result.ok, result.stderr + result.stdout[-1000:])
        for name in probes:
            self.assertTrue(all(math.isfinite(v) for v in result.get(name)), name)

    def beta_startup(self, ramp, stop, step, settled_after, tag):
        tb = self.bench('vref_1v2', loads={'vref': '1p'},
                        sources={'vdd': f'PWL(0 0 {ramp} 3.3)'}, tag=tag)
        names = ['vref', 'd1', 'd2', 'src2', 'i1', 'i2', 'ivdd']
        expressions = ['v(vref)', 'v(xdut.d1)', 'v(xdut.d2)', 'v(xdut.src2)',
                       '@m.xdut.xm1.m0[id]', '@m.xdut.xm2.m0[id]', 'i(Vsrc0)']
        result = tb.run(['save all @m.xdut.xm1.m0[id] @m.xdut.xm2.m0[id]',
                         f'tran {step} {stop}', 'wrdata beta.dat ' + ' '.join(expressions)],
                        analysis='tran', x_name='time', probes=names, datfile='beta.dat')
        self.finite(result, names)
        last = {p: result.get(p)[-1] for p in names}
        self.assertGreater(last['vref'], .3)
        self.assertLess(last['vref'], 3.0)
        self.assertGreater(last['src2'], .001)
        self.assertGreater(last['i1'], 1e-7)
        self.assertGreater(last['i2'], 1e-7)
        self.assertLess(abs(last['i1'] - last['i2']) / last['i1'], .1,
                        f'beta-multiplier mirror branches are unbalanced: {last}')
        self.assertGreater(-last['ivdd'], last['i1'])
        settled = [v for t, v in zip(result.x, result.get('vref')) if t > settled_after]
        self.assertLess(max(settled) - min(settled), .01)

    def test_beta_multiplier_starts_and_balances_mirror_branches(self):
        for ramp, stop, step, tail, tag in [
                ('1u', '30u', '10n', 25e-6, 'vref_1v2_fast_startup'),
                ('100u', '300u', '100n', 250e-6, 'vref_1v2_slow_startup')]:
            with self.subTest(ramp=ramp):
                self.beta_startup(ramp, stop, step, tail, tag)

    def test_ring_oscillator_sustains_cycles_after_startup(self):
        tb = self.bench('ring_osc_3', probes=['out', 'i(Vsrc0)'], loads={'out': '10f'},
                        extra_lines=['.ic v(xdut.n1)=0 v(xdut.n2)=3.3 v(out)=0'])
        result = tb.tran('.1n', '2u')
        self.finite(result, ['out', 'i(Vsrc0)'])
        self.assertGreater(max(-i for t, i in zip(result.x, result.get('i(Vsrc0)'))
                               if t > 1.1e-6), 1e-9)
        values = [v for t, v in zip(result.x, result.get('out')) if t > 1.5e-6]
        self.assertLess(min(values), .33)
        self.assertGreater(max(values), 2.97)
        crossings = sum(a < 1.65 <= b for a, b in zip(values, values[1:]))
        self.assertGreaterEqual(crossings, 5)

    def comparator(self, name, differential):
        input_minus = 'inn' if name == 'strongarm' else 'inm'
        output_plus = 'outp' if name == 'strongarm' else 'v(xdut.outb)'
        output_minus = 'outn' if name == 'strongarm' else 'out'
        probes = ['clk', output_minus, output_plus, 'i(Vsrc0)']
        tb = self.bench(name, sources={input_minus: 1.65-differential/2,
                        'inp': 1.65+differential/2,
                        'clk': 'PULSE(0 3.3 1.02u .1n .1n 20n 40n)'},
                        probes=probes, loads=({output_minus: '10f', output_plus: '10f'}
                                            if name == 'strongarm' else {output_minus: '10f'}),
                        tag=f'{name}_{"positive" if differential > 0 else "negative"}')
        result = tb.tran('.1n', '1.4u')
        self.finite(result, probes)
        self.assertGreater(max(-i for t, i in zip(result.x, result.get('i(Vsrc0)'))
                               if t > 1.1e-6), 1e-9)
        # Check each late cycle well away from clock edges; reset and evaluate
        # must both work, and the opposite differential must reverse the decision.
        for cycle in range(3, 9):
            for offset, reset in [(10e-9, False), (30e-9, True)]:
                target = 1.02e-6 + cycle*40e-9 + offset
                index = min(range(len(result.x)), key=lambda j: abs(result.x[j]-target))
                lo, hi = result.get(output_minus)[index], result.get(output_plus)[index]
                if reset:
                    self.assertGreater(lo, 2.97, (name, cycle, lo, hi))
                    self.assertGreater(hi, 2.97, (name, cycle, lo, hi))
                else:
                    # For both supplied schematics, inp>inm pulls outp/outb low
                    # in StrongArm, while cmp's preceding mirror inverts it.
                    expected = -1 if name == 'strongarm' else 1
                    self.assertGreater(expected * differential * (hi-lo), .2,
                                       (name, cycle, lo, hi, differential))

    def test_strongarm_resets_and_reverses_decision(self):
        for differential in [.1, -.1]:
            with self.subTest(differential=differential):
                self.comparator('strongarm', differential)

    def test_two_stage_comparator_resets_and_reverses_decision(self):
        for differential in [.1, -.1]:
            with self.subTest(differential=differential):
                self.comparator('cmp_2stage_clk', differential)


if __name__ == '__main__':
    unittest.main()
