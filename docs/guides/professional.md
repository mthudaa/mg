# GF180 layout and mixed-signal qualification

Use the native GF180 environment (`scripts/mg doctor`). Commands below
operate on local files. Keep runs and reports private. Capture the exact
paths in each result's `artifacts` field. The examples use shell variables
for those paths.

## From a circuit to a physical view

```sh
scripts/mg netlist elaborate --netlist tests/benchmarks/buffer.spice --top buffer
dut=tests/benchmarks/gf180/current_mirror.spice
scripts/mg netlist check --netlist "$dut"
scripts/mg layout generate --netlist "$dut" --layout-profile professional \
  --placement '{"array_rows":2}' --wait-s 1800
scripts/mg benchmark run --case current_mirror --manifest "$manifest" --pvt --wait-s 1800
```

Explicit elaboration supports a subset of hierarchical X instances and
arithmetic parameters. Check the flattened circuit before layout. The default
parser still expects flat inputs. Professional layout requests full RC, both
DRC engines, LVS and internal connectivity. It attempts mirrored routing.
One input or output pair named INP/INN, VINP/VINN, OUTP/OUTN or VOUTP/VOUTN
can receive automatic pin groups. Explicit macro configuration takes
precedence. A failed physical run with inferred groups gets one retry
with the default pins. The result retains the first GDS when available.
In preferred mode a small residual skew (5 to 20%, at most 20 µm) can
receive a single same-layer jog if the via counts agree and no branch or
access is disturbed. Strict mode keeps every grid segment on its axis.
Matched routes require equal via counts and length difference
at most 5% of the longer route. Review inferred pairs for unequal fanout.
A pass without any detected pair gives no matching evidence. Inspect
`*.matching.json` for actual unit grids, dummy gates, centroid error and
coupling. Two rows are opt-in. Rectangular MIM uses M4/M5. M2/M3 requires
a square. Analog review of current density, shielding, orientation, well
contacts and extracted loading remains necessary.
See [layout review and gradient scoring](layout-study.md) for the new
two-row construction and extracted coupling estimates.

## Odd–even V–H routing

GF180 grid routing uses strict V–H by default. Odd physical metal numbers
carry vertical tracks and even numbers carry horizontal tracks. The rule
follows the physical number even when a design uses a subset of layers.

| Physical metal | Axis | Default GF180 use |
| --- | --- | --- |
| M1 | Vertical | Local device connections |
| M2 | Horizontal | Grid and local connections |
| M3 | Vertical | Grid and pin handoff |
| M4 | Horizontal | Grid |
| M5 | Vertical | Grid and separate supply rail structures |

The rule covers signal and supply routes on the search grid, including
mirrored paths and shield stitches. A turn changes layer through a via.
Native cell metal, pin shapes, short pin-to-grid escapes, power rails,
guard rings and DRC fills have their own geometry. Keep both axes
available in per-net layer masks when a route must turn. A strict
single-axis route can fail if its endpoints occupy different tracks.
There is no automatic fallback to preferred mode.

Professional routing tries the opposite seed net and independent trees
when mirroring produces unequal via counts or excess skew. With a two-via
difference it can also split a shortest branch across parallel tracks.
Each trial starts from the same occupancy. An alternative must meet the
pair limits, stay within 5% of the original combined length and keep the
larger per-side via count at or below its original value. A strict route
can still require more vias than a preferred route. Recheck extracted
loads when changing modes.

```sh
scripts/mg layout generate --netlist tests/netlists/inverter.spice \
  --layout-profile professional --router '{"direction_mode":"strict"}'
```

Use `"direction_mode":"preferred"` to allow cross-track moves with
`wrong_direction_cost`. The sky130A profile keeps preferred mode and uses
its physical layer map, where gLayout met2 means physical M1.

Inspect `metrics.routing_directions` or the same field in `layout.json`.
The report counts off-axis grid segments, horizontal and vertical length
by layer, and local pin escapes separately. Segment records mark escapes
with `pin_escape`. The report describes committed centerlines. Verify GDS
connectivity, DRC, LVS, via count, matched pairs and extracted RC separately.

## Search for lower interconnect RC

Use the following commands to compare up to four macro layouts on the
same GF180 circuit. The professional profile keeps its existing single
layout behavior when the search option is omitted.

```sh
scripts/mg layout generate --netlist tests/benchmarks/gf180/nor2.spice \
  --layout-profile professional --isolation dnwell --rc-candidates 4 --wait-s 3600
PYTHONPATH=src .venv/bin/python tests/benchmarks/run_gf180.py \
  --case nor2 --isolation auto --rc-candidates 3
```

`layout generate` and `flow run` accept a budget of 2, 3 or 4 including
the original layout. This search requires a flat source, an enabled macro,
full RC and verification. It is separate from placement optimization and
does not accept fixed template geometry. The existing inferred pin retry
can add a physical attempt to the baseline. Each trial keeps the requested
isolation, supplies, pin constraints and explicit router and placement
settings. The search skips redundant settings.

1. Keep the reference layout, including any selected fallback pins.
2. Try `compact_rings` when unspecified. Keep the full core clearance for
   rail drops and use the largest applicable Nwell, tap or doubled metal
   spacing between perimeter rings. Native device wells stay unchanged.
3. Try 2 µm horizontal and 3 µm vertical channels with a via cost of 8.
   The placer and router still enforce the PDK constraints.
4. For inferred symmetric pin groups try the opposite edge. Otherwise
   try the increased via cost alone.

Speculative layouts default to one placement attempt and four routing
sweeps. Each trial has its own GDS, checks and extraction. Only a professional
PASS can replace the reference. Selection preserves the pair set, matched
arrays, centroid error, pair capacitive balance, isolation and area bounds.
The score averages three ratios to the baseline, each capped at one.

* `port_r_ohm` sums resistor segments connected to signal ports.
* `port_c_f` sums signal port loads. A coupling capacitor can load two ports.
* `total_c_f` counts each extracted capacitor once.

The sum of port and unmapped resistance and the worst port first moment
must also stay at or below the baseline. For each driven port, MG contracts
zero-ohm segments and solves the reduced conductance system
`G τ = C 1` with other nets quiet. This diagnostic includes parallel paths
and excludes active device loading, driver resistance and external loads.
The reported `total_r_ohm` includes the supply and substrate meshes. It
may increase and does not measure equivalent resistance or IR drop.
Inspect individual loads and run a post-layout electrical screen against
the selected manifest. No global minimum or electrical qualification
follows from a search score.

`metrics.rc_search` identifies the selected layout. The `rc_search.json`
artifact retains settings, scores, rejection reasons and artifact paths.
Use the returned GDS, PEX and manifest paths together. If a port lacks
unambiguous RC evidence the search stops at the baseline and reports
the limitation.

## Electrical screens

Run the fixed matrix with
`PYTHONPATH=src .venv/bin/python tests/benchmarks/run_gf180.py`.
Append `--case ota_5t` for the two-finger ABBA variant. The original
single-finger netlist stays in tests/netlists. Each stage keeps its CLI
envelope. Check summary.json for independent physical, profile and electrical
outcomes. The script exits nonzero for missing or failed stages.

Use the identifiers in `scripts/mg tools benchmark.run`. The immutable
fixtures are in tests/netlists and tests/benchmarks/gf180. A manifest must
match the fixture and validated physical views. Without it only the
schematic runs. The nominal point is typical, 3.3 V, 27 °C. PVT adds the
product of typical/ff/ss/fs/sf, 3.0/3.3/3.6 V and −40/27/125 °C.
For BGR, two-stage OTA, OPA, LDO, RC and ESD the screen uses typical/ff/ss
only. Record this reduced coverage. Each result includes stage, corner,
temperature, supply, measurements and input hashes.

| Circuits | Screen |
| --- | --- |
| INV, NAND, NOR, XNOR, level shifter, transmission gate | DC logic levels within 10% of rail, switch leakage under 1 µA when disabled |
| DFF, comparator | sampled clock cycles, comparator reset and both input polarities |
| Simple and cascode mirrors | 10 µA input, ratio within 10% at two output biases |
| OTA variants and OPA | at least 20 dB low-frequency gain and falling unity crossing under 1 pF |
| RO, VCO | sustained crossings and positive two-point VCO tuning |
| BGR | startup near 1.2 V and settled drift |
| LDO | external 0.6 V reference, vb at VDD − 1.25 V, Kelvin sense, 10 nF, final 1 µs within 5% of 1.2 V for 1 and 10 mA |
| ESD | leakage under 1 µA and transient conduction above 100 µA, no HBM/CDM qualification |
| RC | unity DC gain within 1%, −3 dB crossing and at least 20 dB attenuation at the end of the AC sweep |

A supplemental nominal test uses `measure ota` with
`--spec tests/benchmarks/amplifier-spec.json` on the DUT and on the
extracted netlist with `--post-layout`. Connect inp and inn and set vb
to 0.8 V. For the telescopic OTA add vcn and vcp at 1.85 V and measure
outn. OPA uses y. The other OTAs use out. These four limits require
35 dB gain, 1 MHz UGF, 60° phase margin and at most 250 µA. Check
output bias separately.

For additional Kelvin LDO checks use

```sh
scripts/mg measure ldo tests/benchmarks/gf180/ldo.spice \
  --ports '{"vout":"out","vref":"ref","vbias":"vb","sense":"sense"}' \
  --vbias-drop 1.25 --vref 0.6 --supplies 3.0 3.3 3.6 --temps 27 \
  --loads 0.001 0.01 --cl 10n --step-window 0.000025
```

Repeat with the extracted file and `--post-layout`. The bench ties sense
to the loaded pad and biases vb at VDD minus 1.25 V. Check the reported
loop break. A unique series resistance at the Kelvin port can serve
as the injection point on a distributed PEX net. A complete measurement
can still miss a phase-margin target.

The GF180 LDO fixture expects 10 nF on the output. Omitting `--cl`
changes the circuit under test and may prevent the power-up ramp from
settling. MG keeps those points out of the measurements. Use at least
two supplies for line regulation and two loads for load regulation.

Use separate specification checks for loop stability, precise bandwidth,
distortion, noise, offset, startup across initial conditions, reliability
and statistical variation. A benchmark pass is limited to the stated screen.

## Macro and integration

```sh
scripts/mg ip generate --netlist projects/ams8/spice/r2r8.spice \
  --macro-config projects/ams8/spice/r2r8.json --wait-s 1800
scripts/mg ip check --package "$package"
PYTHONPATH=src .venv/bin/python projects/ams8/compose_dac.py "$ip_manifest" > dac.json
scripts/mg ams check --config dac.json
scripts/mg ams audit --config dac.json
scripts/mg ip qualify --package "$package" --config dac.json --wait-s 3600
```

The package includes GDS, LEF, Verilog, Liberty, SPICE, integration files,
verification reports and checksums. A Liberty stub cannot qualify timing.
For a directional one-input inverter use ip characterize with the package
and input and output names. For a one-input, one-output macro it emits
a separate Liberty file per condition with 4×3 tables of 50% delay and
20–80% transition time per edge. Input capacitance uses the maximum
observed charge divided by supply voltage after subtraction of the
pre-edge current. Use `--pvt` for MOS-only paths to include 45 points
and the native TT 25 °C library condition. A fixed bias must be valid
at the lowest supply. Review table extrapolation, process variation
and non-unate paths separately.
Use an approved local immutable LibreLane image ID in
`MG_LIBRELANE_IMAGE_ID` if the default image's Magic predates the PDK.
The native library is gf180mcu_fd_sc_mcu7t5v0. Check power bridges and
analog edges independently. Resolve all DRC, LVS and timing issues before
release.

For the DAC example save the following as a project JSON alongside dac.json
in the repository root and use `scripts/mg ams run --config project.json
--stage electrical --wait-s 3600`.

```json
{"schema":"mg.ams/2","pdk":"gf180mcuD","composition":"dac.json","bench":"dac8"}
```

Set `"pvt":true` in the project JSON to run the nominal point followed by
44 additional points for SER-DES or 26 for mixed devices with passives.
Each point records its measurements separately. Short SER-DES sequences
remain PARTIAL even with zero bit errors. A complete sweep can take hours.
Use job status with the ID returned by a short wait.

Composition paths are repository-relative. The DAC bench exercises 256 codes
at 10 kS/s and 1 pF. For SER-DES use compose_serdes.py with a directional
inverter manifest, bench serdes8 and words 12500 for 100000 bits at 10 Mb/s.
The benches replay RTL events into SPICE. The receiver samples with a shared
clock. Clock-channel skew and jitter remain unqualified. compose_sar.py
takes sample/hold, CDAC and comparator manifests. compose_pll.py takes
charge pump and VCO manifests. Use bench sar8 or pll for nominal RTL/PEX feedback tests. The SAR test
enumerates the RTL decision tree and replays each decision prefix from
acquisition at codes 96, 128 and 160. The error bound is one LSB. The default PLL
test iterates RTL feedback and the analog transient at most 20 times for
an 8 µs window. The target is 8 MHz within 1% from a 1 MHz reference,
with phase error within 50 ns at the last three reference edges.
The charge-sharing sample capacitor connects to the CDAC top plate.
Precharge the common node to half supply. Returning the sample bottom
plate to ground subtracts the acquired charge. The latch compares the
residual to the external common-mode reference at every bit. Check the
sample IP pin type before replacing an earlier unidirectional output.
Use `"extended":true` for ten sampled inputs, including both ends.
For a SAR common-mode bias experiment set `reset_lsb` between 0 and 4. A nonzero
bias adds independent input points including codes 0 and 255. An
ambiguous latch level fails the point while other codes still run.
Set `"sweep":true` in a separate nominal SAR project. By default the bench
samples both endpoints and probes 0.05 LSB to either side of each ideal
transition. It bisects intervals with different measured codes on a
0.05 LSB grid until every observed crossing spans at most 0.1 LSB.
The bench retains all measured codes, including reversals and jumps.
Each prediction must reproduce the
measured decisions through the RTL tree. An inconsistent prefix triggers
a replay from acquisition. Inspect conversions.json and sweep.csv.
An explicit `"substeps":1` retains the original 258-point diagnostic.
It cannot qualify 0.1 LSB transition resolution.

The GF180 CDAC example uses individual plate dimensions based on the
MIM area and perimeter capacitances and the routed bit-to-top coupling.
XC9 couples resetb to the top plate to compensate the sampled offset.
Keep the extracted sample switch, CDAC and comparator together when
checking the transfer. A new floorplan or PDK requires remeasurement.
There is no numerical gain or offset adjustment of measured codes.

All four example compositions read macro interface bounds and expand
the die when needed. The PLL keeps a 60 µm channel between pump and
oscillator. The SAR places the sample block above the CDAC and leaves
room for the comparator on their right. The Hybrid
examples use a shared PDN policy in the composition and bench validator.
Post-layout pin binding checks the leaf terminal names before reordering
the in-memory SPICE header. Package files remain unchanged.
These short tests leave conversion linearity and long-term lock open.
Run digital.sv under projects/ams8/tb for the controller tests.
A divider test alone gives no PLL lock evidence.

## Evidence grading

`audit run --observations` takes a JSON array. Each entry supplies an axis
and a distinct local result.json path. Weights are function 25, verification
25, robustness 15, reproducibility 10, errors 10, performance 5, regression
5 and documentation 5. A missing axis leaves the grade unset.
The observed grade uses the covered weights only. Use weight_covered
and the underlying sample counts when reading this provisional result. A critical
failure caps the score at 69. Scores from 95, 90, 80, 70, 60 and below
60 receive A+, A, B, C, D and F. Preserve incomplete results with their
actual status.

### Post-route SER-DES timing

Run OpenSTA on the local machine with the routed netlist, SDC, SPEF,
native standard cells and the measured inverter Liberty at the same PVT.

```sh
FINAL="$run/runs/qualification/final" RC=nom STDCELL_LIB="$native_lib" \
  INVERTER_LIB="$measured_lib" sta -no_init -exit projects/ams8/tb/serdes_sta.tcl
```

Repeat for min, nom and max interconnect. Use TT at 3.3 V and 25 °C,
SS at 3.0 V and FF at 3.6 V, both at −40 and 125 °C. Check for errors,
missing paths, annotation gaps and negative slack. The script requires
min and max paths through the receiver. The completion marker only covers
setup and hold. Review the reported loads and slews against the characterized
ranges (10–100 fF and 60–2160 ps).

For DAC, SAR and PLL pass the corresponding routed top name in `TOP`
and the space-separated interface Liberty paths in `IP_INTERFACES`.
Run `projects/ams8/tb/digital_sta.tcl` with the same FINAL, RC and
STDCELL_LIB environment variables. Repackage older MG views with
`ip generate --manifest` to include the Liberty threshold definitions
required by OpenSTA. Repackaging preserves the source views. Threshold
definitions do not characterize analog timing. Keep the report of
unconstrained endpoints alongside digital slack.

Set `"substeps":10` with `"sweep":true` for 2,562 nominal samples at
0.1 LSB spacing. This is a separate, long simulation. The load-step,
amplifier and converter limits measure different behavior. Keep those
results separate in the report. The PLL timing script assumes locked
divide-by-eight operation, a 125 ns VCO period and an active feedback
pulse for one VCO cycle. The locked-mode analysis replaces the generic
200 ns output delay relative to the reference with a 25 ns budget
relative to the oscillator and zero receiver hold. Reset release is
assumed 5 to 15 ns after a common edge. Recovery and removal remain
enabled. This assumption requires a reset controller meeting that
contract and does not verify asynchronous reset release during startup.

## Direct RTL and extracted PLL simulation

Regenerate both IP packages after changing the charge pump or oscillator.
Use `projects/ams8/compose_pll.py` with the two fresh view manifests in
that order. Store its output in a repository-relative composition file.
For example, if the file is `runs/pll.json`, the AMS project is

```json
{
  "schema": "mg.ams/2",
  "pdk": "gf180mcuD",
  "composition": "runs/pll.json",
  "bench": "pll",
  "pll_solver": "verilator",
  "pvt": true
}
```

Run `scripts/mg ams run --config runs/project.json --stage electrical --wait-s 3600`.
The direct solver requires local ngspice with XSPICE, vlnggen, Verilator
and a C++ compiler. It compiles the project's RTL once and runs the
divider and PFD in the same transient as both full-RC decks. Check
`compile.log` and each point's `loop/input.spice`, `loop/tran.dat` and
`measurement.json`. The bridge uses half-supply thresholds, 50 ps drive
transitions and a 10 fF oscillator load. It does not model post-route
standard-cell delays or top-level analog parasitics.

Acquisition retains the 8 µs deadline. Sustained lock requires every
three-period window ending at 20, 21, 22, 23 and 24 µs to meet the same
frequency and phase limits. Each window requires exactly three feedback
edges, in order. Both checks must pass. The default waveform relaxation
solver remains available independently with `"pll_solver":"relaxation"`.

For a physically qualified top, run
`PYTHONPATH=src .venv/bin/python projects/ams8/sta_pll.py path/to/qualification.json`.
Set `MG_LIBRELANE_IMAGE_ID` to the installed local digest. The script
runs OpenSTA with networking disabled for five cell-library corners and
three SPEF corners. Its summary retains hashes, setup and hold slack,
and violations. Only digital paths in the locked mode are covered.
The optional `--vco-views` accepts a legacy package refresh only when
the other views are identical and Liberty adds just the MG thresholds.
