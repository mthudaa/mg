# Functional tests for planar devices

`device functional` and MCP `device_functional` test one geometry per call or the full nine-device benchmark suite.
The default PDK is `gf180mcuD`. Select `--pdk sky130A` separately. The
physical evidence comes from the selected PDK's masks, layer heights,
nominal technology LEF, DRC and extraction decks. A result applies to
the measured layout, frequency and fixture only.

## How to run

```bash
scripts/mg device functional --kind all --pdk gf180mcuD --wait-s 3600
scripts/mg device functional --kind balun --benchmark --wait-s 1800
scripts/mg device functional --kind mom_cap
scripts/mg device functional --kind spiral --turns 4 --target-nh 3 --wait-s 1800
scripts/mg device functional --kind transformer --outer-um 110 --turns 2 --spacing-um 4 \
    --frequency-ghz 5 --em-start-ghz 1 --em-stop-ghz 10 --wait-s 1800
```

Use `--kind all` for a fixed set of benchmarks, one subdirectory per
device and a top-level `matrix.csv`. The matrix records each verdict
independently and only passes when all devices pass. Use `--benchmark`
on a single kind to run its preset. The table describes these presets.
They use 6 µm traces except for the MOM. The settings apply to one
geometry each. A custom call without `--benchmark` uses the generator's
usual dimensions and accepts geometry options.

| Kind | Geometry in µm | Operating point | Pulse and energy check |
| --- | --- | --- | --- |
| MOM | 12 fingers, width 1, gap 1, length 30 | 1 MHz | ngspice |
| Spiral | 4 turns, 2 gap, GF180 target 3 nH or SKY130 outer 153.63 | 1 GHz | Baseband, −36 dB |
| Differential | 2 turns per half, outer 110, gap 4 | 5 GHz | Modulated, −40 dB |
| Center tapped | Same as differential | 5 GHz | Modulated, fixed 50,000 steps, −36 dB |
| Transformer | 2 turns per winding, outer 110, gap 4 | 5 GHz | Modulated, −45 dB |
| Balun | 2 turns per half, outer 110, gap 4 | 5 GHz | Offset, fixed 50,000 steps, −36 dB |
| Transmission line | Length 160, gap 4 | 10 GHz | Modulated, −45 dB |
| Coupled line | Length 160, gap 4, grid ≤1.6 | 10 GHz | Modulated, −38 dB |
| Loop antenna | Outer 80, gap 4, coplanar receiver | 10 GHz | Modulated, −38 dB |

The same geometry switches as [device generation](devices.md) apply.
A GF180 spiral can use `--target-nh` in place of `--outer-um`. The
current-sheet formula sizes the coil. A requested target adds a separate
10% tolerance on EM inductance. There is no minimum Q specification.

Run `scripts/mg job wait <job-id>` if the CLI returns a background job.
The solver uses native openEMS and CSXCAD Python bindings, or an existing
local container with networking disabled. See [inductor setup](inductor.md).
Each port needs its own run. The worker uses a fresh directory, at most
three million mesh points and a 30-minute solver budget per port. Missing
dependencies or failed physical checks prevent a functional PASS.

## Evidence

1. The [characterization stage](devices.md) checks pin access, dual DRC,
   interconnect LVS, sheet resistance and coupled capacitance and runs an
   ngspice RC sweep. This stage is required for every kind.
2. MOM compares the grounded-return AC measurement at 1 MHz against the
   sum of plate-to-plate and input-to-substrate capacitance within 1%.
   The mutual value alone is the nominal capacitor value. This comparison
   tests internal consistency of the extracted network.
3. Other devices use fresh FDTD solves of geometry read back from GDS.
   Port voltages and currents from all drives form matrices U and I with
   one column per source. MG computes Z = U I⁻¹ and the 50 Ω network
   S = (U − 50 I)(U + 50 I)⁻¹. Both tensors preserve the declared port
   polarities. Other ports remain terminated during each drive.
4. `functional.json` records geometry, operating point, solver results,
   hashes and reasons for incomplete qualification. Follow its reference
   to `characterization.json` and `device.json` for physical evidence.
   `functional/driveN/` contains the solver input, XML, logs, statistics,
   time traces and spectra. `functional/network.sNp` contains Touchstone
   RI data. `impedance.csv` contains complex Z and numerical diagnostics.
   `response.csv` contains frequency-dependent device metrics.

## SPICE equivalents

Each benchmark retains the [base model](devices.md#reusable-planar-spice-models)
in `artifacts.spice`. When EM measurements pass, MG fits a separate
`views/spice_em/<cell>_em.spice` and tests it with ngspice. Use one model per
device instance. The fitted view includes the simulation fixtures. Adding
the base parasitics again would count them twice. MOM uses its RC model only.

With `--kind all`, a passing matrix exports two includes for the benchmark
geometries. The first contains nine base models. The second,
`artifacts.spice_em`, contains eight RF equivalents. Their names end in
`_em`. The loop adds RP RN after P N for the second loop used in the transfer
test. Other pin orders match the base models. A benchmark can use different
dimensions from `device generate --kind all-planar`. Check the individual
manifests before comparing results.

The fit uses series R and a symmetric inductance matrix derived from Z.
Lines use a pi section, with even and odd modes for the coupled pair.
Mutual resistance and dielectric conductance are omitted. MG compares all
complex 50 Ω S parameters of the exported include with the openEMS result
at the operating frequency. The maximum absolute difference must be ≤0.05.
See `functional.spice_model` in `functional.json` for the frequency, error,
pin order and example. A failed fit leaves the EM evidence and marks the
screen PARTIAL. This single-point check cannot qualify broadband behavior,
relative error of weak coupling, transient accuracy, or radiation efficiency.

## Ports and measurements

- **Spiral and differential coil** use the P–N impedance. L = Im(Z)/ω
  and Q = Im(Z)/Re(Z) require positive resistance and reactance.
- **Center-tapped coil** uses P–CT and N–CT, with both currents oriented
  toward CT. MG measures both open-circuit branch inductances and
  computes differential impedance as Z11 + Z22 − Z12 − Z21. Branch
  mismatch is normalized by the larger inductance and limited to 10%.
- **Transformer** uses P1–P2 and S1–S2. Mutual inductance is the mean
  transfer reactance divided by ω. Signed k = M/√(Lp Ls) depends on port
  direction. The magnitude must lie in [0.01, 1], with both directions
  of transmission at least −50 dB.
- **Balun** uses P1–P2, S1–CT and S2–CT. The input is a two-terminal
  source. Output phase and magnitude use the independently measured
  S21 and S31 with equal 50 Ω loads. The angular separation must be
  180° ±10°, amplitude imbalance at most 1 dB, and each output at least
  −40 dB. Differential secondary inductance and signed coupling are
  also checked. A package or PCB grounding network is outside the model.
- **Transmission line** uses IN and OUT relative to the adjacent ground
  rail. The equivalent characteristic impedance is √det(Z), the square
  root of the ABCD ratio B/C for a reciprocal uniform line. It is complex
  and includes the finite-length launches. Through transmission must
  exceed −6 dB. PASS does not imply a match to 50 Ω.
- **Coupled lines** use IN1, OUT1, IN2, OUT2 in that order, referenced to
  their neighboring outer rails. Even and odd voltages and currents use
  orthonormal sum and difference projections. MG reports the corresponding
  equivalent impedances, near-end S31, far-end S41, S21 and S43. Both
  paths must transmit above −6 dB and at least one coupled response must
  exceed −80 dB. This is a detectability screen without a crosstalk spec.
- **Loop antenna** adds a second copy of the measured loop coaxially
  25 µm above the first in air with `--receiver coaxial`. The default
  `--receiver coplanar` places an identical loop 10 µm from the first
  on the same layer. Only the single DUT is included in the GDS and
  physical checks. The second loop is a simulation fixture. MG
  measures S21, S12, |S21|² into a matched receiver, mutual inductance
  and signed coupling. Transformer transfer limits apply. This tests
  near-field transmission and reception. Far-field gain, radiation
  efficiency, range and antenna matching remain unqualified.

## Scope of the EM checks

The model includes nominal metal sheets at layer centers, effective via
arrays, an oxide with relative permittivity 3.9, and a 100 µm silicon
substrate with relative permittivity 11.9, conductivity 10 S/m by default
and a PEC backplane. Other boundaries use Mur absorption. Paired windings
use external ideal metal leads to avoid bridging the center bus with a
port. No feed de-embedding, package, fill or neighboring circuitry is
included. The RF test uses the FDTD geometry alone to avoid counting
extracted RC twice. Spatial convergence requires independent mesh trials.

Outside the presets, default EM settings use a 1 GHz operating point, 21 log-spaced samples
from 0.1 to 10 GHz, a 400 GHz Gaussian excitation cutoff, up to 90,000
steps and −45 dB energy decay. The spiral uses the original 200 GHz
baseband excitation and −36 dB threshold. The simulation termination
`--em-port-ohm` defaults to 50 Ω for lines and loops or 350 Ω for coils.
The scattering parameters always use a 50 Ω reference. `--em-pulse` selects `baseband`,
`modulated` (default) or `offset`, with centers at 0, 50 or 55 percent of
the cutoff. The last option suppresses residual DC excitation and reduces
low-frequency signal strength. Review trace convergence when using it.

Every source must reach its decay criterion. By default the solver
stops on the first crossing and reaching the step cap counts as incomplete.
With `--em-fixed-window`, openEMS runs the full `--em-steps` duration
with the internal first-crossing stop disabled. The log may report that
the maximum step count was reached. MG requires the exact step count
and separately evaluates `openEMS_run_stats.txt`. Both final energy
samples must meet the threshold relative to the sampled peak. The
penultimate and last samples must cover at least 70% and 85% of the
record respectively. An insufficient history cannot pass. This avoids
stopping at a transient dip and accommodates different port settling times.
The decay thresholds describe different benchmark conditions. A pass
at −36 dB gives no assurance at −45 dB.

Port spectra must agree
with the Fourier transforms of the time records. Across the sweep,
the maximum absolute reciprocal S difference is limited to 0.05 and
the largest singular value to 1.01. Dropping the final tenth of each
trace may change S by at most 0.03 and the operating-point Z matrix by
at most 5% of its largest absolute entry. The magnitude of each measured transformer, loop, balun or crosstalk
transfer must also exceed three times its own change under that truncation.
Device-specific limits apply
at the operating point. Other frequencies are included for inspection.
A failed numerical or response screen leaves the available data marked
PARTIAL. These are engineering screens and do not establish RF sign-off.
