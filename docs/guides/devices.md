# Standalone device generators

For the IHP MOS and planar catalogues, see the [SG13G2 and SG13CMOS5L guide](ihp.md).

Use `device list` to discover individual device layouts. `pdk info` reports
the separate set accepted by the routed transistor layout engine. A cell
generated here does not expand the parser or auto-router's device support.
Keep the GF180 3.3 V design rules for the existing analog flow.

```bash
scripts/mg device list --pdk gf180mcuD
scripts/mg device list --pdk sky130A
scripts/mg device generate --kind diode_n --pdk gf180mcuD --wait-s 180
scripts/mg device generate --kind pmos_hv --width-um 4 --length-um 0.55 --wait-s 180
scripts/mg device generate --kind mom_cap --fingers 24 --length-um 60 --wait-s 180
scripts/mg device generate --kind balun --shape square --outer-um 120 --width-um 4 --wait-s 180
scripts/mg device generate --kind npn --pdk sky130A --wait-s 180
```

The CLI and MCP (`device_list`, `device_generate`) share one registry. The
default PDK is `gf180mcuD`. Set `--name` to override `mg_<kind>`.
`--preview-only` generates views and checks pin coverage, while skipping
DRC, LVS, simulation and extraction. Preview reports NOT RUN and exits 3.
Unsupported PDK combinations and irrelevant geometry options fail validation.

## Common-centroid bundles

The generator creates one routed group, a SPICE reference and reusable
Hybrid hints. The dimensions specify **one unit**. Each MOS count is a
finger count. The deck uses total width equal to unit width times count.
Resistor units connect in parallel between each signal and COM with a VSS
body tie. Capacitor units connect between each signal and VSS. Two equal resistors in parallel give half the resistance.
Use explicit unit instances in the original deck for other networks.

```bash
scripts/mg device centroid --kind nmos --counts 4 4 --pdk gf180mcuD
scripts/mg device centroid --kind pmos --counts 4 4 4 --pdk sg13g2
scripts/mg device centroid --kind res --counts 2 4 --pdk sky130A
scripts/mg device centroid --kind cap --counts 4 4 --pdk sg13cmos5l
scripts/mg device centroid --kind cap --counts 4 4 --pdk gf180mcuD \
  --model cap_mim_1f5_m2m3_noshield
```

Two classes with four units each use ABBA / BAAB. Three use ABCCBA /
CBAABC. Unequal counts use reflected sequences. At most one class may
require an unpaired center. Specify two or more classes with positive
integer counts. There is no fixed class count or unit count limit. Large
arrays require more memory, routing tracks and time. The physical verdict requires the
actual readback, DRC, LVS and full RC evidence. The `centroid` metric
records the grid and centers in nm. Inspect the SPICE source for pin order.
For two-row bundles the lower row escapes downward and the upper row
escapes upward. Side spines connect the exterior buses. Adjacent MOS pairs
can share an additional drain contact when the drain net agrees. R and C
units retain native PCell terminal fanout. A one-row bundle partitions its
nets between the two sides. Check `metrics.centroid.readback.edges` and
`row_gap_nm` for multi-row bundles. Readback checks M2 and M4 in the physical
gaps as well as unit markers. The reported gap is between reserved unit
envelopes, which include terminal clearance for passives. Larger parallel
passive banks can reuse vertical risers through identical columns.

### Capacitor matrices

The capacitor generator chooses a compact grid automatically. Counts specify
the active copies per class. For example, the following commands build a
five-bit array and a square array of two equal classes.

```bash
mg device centroid --kind cap --pdk gf180mcuD --model cap_mim_2f0_m2m3_noshield --counts 1 2 4 8 16
mg device centroid --kind cap --pdk gf180mcuD --model cap_mim_2f0_m4m5_noshield --counts 8 8 --rows 4 --cols 4
```

The first command places 31 active copies in 5 rows and 7 columns.
One LSB sits at the center. The other groups occupy opposite pairs.
Four grounded fillers occupy the corners. Two additional grounded units
per row protect the edges. This gives 45 physical capacitors. Vertical
tracks take the interior pins to horizontal buses outside the array.
Inspect `metrics.centroid.grid` for the plan (`null` marks a filler) and
`metrics.centroid.readback.centroids_nm` for measured centers in the GDS.
The M2–M3 example uses the variant F sign-off deck. Use the M4–M5 model
for the standard GF180MCU-D stack.

To override the grid, specify both `--rows` and `--cols`. They count
sites including fillers and exclude the two extra edge units per row.
The grid must hold all active copies. An
odd total needs an odd number of rows and columns. Use `--rows 1 --cols 31`
for the single-row reference. For explicit Hybrid placement, set `rows`
and `cols` on a capacitor group with `"matching":"common_centroid"`.

For eight binary groups, `--counts 1 2 4 8 16 32 64 128` selects 15 × 17
sites. The 255 active units occupy the entire grid. The 30 edge dummies
remain outside it.

Each standalone centroid row has one extra native unit at each end.
For example, `--counts 4 4` places `D ABBA D` over `D BAAB D`. The eight
functional units determine the centroid. The four dummies are explicit
in the layout comparison netlist. MOS dummies short D, G and S to their
body supply. Passive dummies tie both ends and any substrate pin to VSS.
The physical check counts their markers and verifies the continuous M1
device loop. See `metrics.centroid.readback.dummy_units` and
`guard_bounds_nm` (left, bottom, right, top along the M1 centerline).
The loop follows the device and dummy envelopes plus gate contacts, with
clearances from the process adapter. Upper metals can cross the loop.
PMOS-only banks also need a separate VSS substrate pickup. The routing
and port envelope can therefore exceed the device guard on any side.
For the hybrid circuit path, local MOS guards apply to matched banks
without deep-well isolation. Deep-well layouts retain the isolation frame.
The differential input search can use a third checked landing probe
to refine a bracketed mismatch or back off after a spacing violation.

This is a matched layout primitive. Simulate it in its intended circuit.

### Automatic recognition in SPICE

Use ordinary SPICE instances in a flat subcircuit. The
[five-bit CDAC](../../examples/spice/cdac5.spice) uses the M4–M5 MIM option
for GF180MCU-D. A capacitor with `m=4` expands to four parallel units.
The same four units can be written individually.

```bash
mg netlist check examples/spice/cdac5.spice --pdk gf180mcuD
mg layout plan examples/spice/cdac5.spice --pdk gf180mcuD
mg layout generate examples/spice/cdac5.spice --pdk gf180mcuD --layout-profile professional
```

In `metrics.centroid_candidates`, look for `binary_capacitor_bank` with
`branch_nets` B0 through B4 and `counts` [1, 2, 4, 8, 16]. Recognition
uses a common plate in the same terminal position, identical unit models
and dimensions, and the number of parallel units on each branch. For a
binary bank with one grounded termination, XCref remains in the circuit
outside the 31 switched units. The automatic 5 × 7 array adds four
grounded fillers and ten edge dummies separately from XCref.

The CLI selects Hybrid for eligible capacitor banks when no explicit
layout or router policy applies. Explicit groups take precedence.
Candidates are marked `NOT RUN` until placement. A `NOT AVAILABLE` entry
explains a constraint such as two branches needing the same center site.
Inspect `metrics.centroid_groups` for the actual placement grid and centers.
Only generation runs routing and physical verification. M2–M3 MIM on
GF180 uses the variant F sign-off deck, even with a D profile.

For existing MOS circuits, pass `--hints '{"routing_style":"hybrid"}'` to
`layout generate`. Hybrid recognizes common-source differential inputs,
diode-referenced mirrors and common-bias current-source banks. Inferred
intent is heuristic. Inspect `metrics.centroid_groups` for assigned roles,
preserved total widths, planned units and the actual grid. An existing
specialized circuit can use an equivalent reflected pattern. Automatic
grouping can subdivide a finger into equal legal widths. The generator
preserves total W, L, terminals and model. Recheck parasitics after folding.
A group outside the supported geometry gets a reason. To require a
specific MOS match, use explicit hints such as the following.

```json
{"routing_style":"hybrid","groups":[
  {"members":["XM1","XM2","XM3"],"matching":"common_centroid"}
]}
```

A required group must use one MOS type, model and length. Infeasible
requests stop generation. A shared source permits a shared stripe.
Passive groups use the [peripheral placement rules](multi-pdk.md#hybrid-placement-and-routing)
and cluster equal footprints by ordered terminals. MIM stack and density
must be consistent across the design. GF180 M2/M3 options require square
units and the local option-A verification adaptations described by the run.
They do not change the installed PDK or establish a foundry release.

### SG13CMOS5L MOM arrays

Magic returns port capacitances and can omit signal resistance for a
pure MOM array. For verified, equal, grounded units the checked flow keeps
the raw deck and computes the M1 to M4 sheet and via network directly
from GDS with the nominal PDK ITF. Two meshes must agree on the worst
port-to-electrode resistance within 5%. Ground capacitance is divided
evenly among equal units on each pin. Coupling remains at the ports.
This approximation ends at the M4 electrode contacts. It does not
resolve the electric field of every finger. See `pex.mom_mesh` in
verification.json for parameters, hashes, AC checks and mesh results.
The AC check uses 31 points between 1 MHz and 1 GHz at 27 °C with the
other signals grounded. This qualification requires the separate device
LVS, matching GDS provenance, RC paths to the units and a complete sweep.
A raw RC-only netlist by itself is insufficient.

## Hybrid device geometry

Hybrid uses the same Magic PCell generation code as the standalone generator.
It computes per-finger dimensions with `placement_engine.drawn_geometry`
and obtains a reference primitive for each unique MOS type and size.
A change to the requested channel dimensions or a nonrectangular channel
stops generation. The primitive GDS paths and hashes are in
`metrics.device_generator.channels`, relative to the placement snapshot.
The adapter fits those channels to shared diffusion, contacts, body rings
and dummies. Readback compares the channel geometry in the resulting GDS.
Native passive and bipolar devices continue through the corresponding
process adapters. These checks establish local consistency. Foundry
approval needs independent release evidence for the specific PDK and design.

For `layout plan`, add `rf_macros` to Hybrid hints to reserve clearance
and preview an existing verified planar device. For example, use a
two-port spiral manifest with the following entry, substituting its actual
path and terminal names.

```json
{"routing_style":"hybrid","rf_macros":[
  {"manifest":"path/to/device.json","connect":{"P":"OUT","N":"VDD"},
   "clearance_um":15,"region":"auto"}
]}
```

The preview checks the PDK, device evidence and geometry, and writes
`rf_floorplan.gds`. It does not wire RF terminals or simulate the assembled
system. `layout generate` rejects this preview option.

## PDK primitives

SKY130A model names in the table have the prefix `sky130_fd_pr__`.
The terminal order is the generated subcircuit order. Physical guard taps
are exposed even when the compact model has fewer terminals.

| Kind | GF180MCU-D | SKY130A | Terminals |
| --- | --- | --- | --- |
| `diode_n` | `diode_nd2ps_03v3` | `diode_pw2nd_05v5` | A K |
| `diode_p` | `diode_pd2nw_03v3` | `diode_pd2nw_05v5` | A K SUB |
| `nmos_hv` | `nfet_06v0` | `nfet_g5v0d10v5` | D G S B |
| `pmos_hv` | `pfet_06v0` | `pfet_g5v0d10v5` | D G S B |
| `nmos_lvt`, `pmos_lvt` | — | `nfet_01v8_lvt`, `pfet_01v8_lvt` | D G S B |
| `moscap_n`, `moscap_p` | `cap_nmos_03v3`, `cap_pmos_03v3` | `nfet_01v8`, `pfet_01v8` with D and S connected | G S B |
| `varactor_n`, `varactor_p` | `cap_nmos_03v3_b`, `cap_pmos_03v3_b` | — | G S B |
| `varactor_lvt`, `varactor_hvt` | — | `cap_var_lvt`, `cap_var_hvt` | G S B |
| `metal_res` | `rm3` | `res_generic_m3` | P N |
| `diff_res_n`, `diff_res_p` | `nplus_u`, `pplus_u` | `res_generic_nd`, `res_generic_pd` | P N B |
| `poly_0p35`, `poly_0p69` | — | `res_xhigh_po_0p35`, `res_xhigh_po_0p69` | P N B |
| `npn` | Existing [BJT flow](isolation-and-bjts.md) | `npn_05v5_W1p00L1p00` fixed RF cell | C B E, internal VSUBS |

Use `--width-um` and `--length-um` on a 0.01 µm grid. Default width is
2 µm, length 1 µm or 6 µm for resistors. The two SKY130A poly resistors
have fixed widths. The NPN takes no geometry options. GF180 HV gates accept
lengths from 0.70 µm for NMOS and 0.55 µm for PMOS. Every new size requires
its own physical checks. The nominal tests use 3.3 V for GF180 and 1.8 V
for SKY130A MOS gate drive. They do not qualify operation at higher voltage.

## Planar structures on both stacks

| Kind | Geometry | Pins |
| --- | --- | --- |
| `mom_cap` | Metal4 interdigitated combs | P N, extracted SPICE adds SUB |
| `spiral` | Metal5 spiral and Metal4 return | P N |
| `differential_inductor` | Two mirrored series windings | P N |
| `center_tapped_inductor` | Mirrored windings with midpoint access | P N CT |
| `transformer` | Broadside Metal5 and Metal3 coils with Metal4 and Metal2 returns | P1 P2 S1 S2 |
| `balun` | Broadside winding pairs, center-tapped secondary | P1 P2 S1 S2 CT |
| `transmission_line` | Coplanar line with two ground rails and an underpass tie | GND IN OUT |
| `coupled_line` | Two coplanar signals with shared outer ground rails | GND IN1 OUT1 IN2 OUT2 |
| `loop_antenna` | Single split loop on top metal | P N |

- `--width-um` and `--spacing-um` default to 6 and 2 µm, respectively.
  MOM defaults to 1 µm for both. A line's gap applies to adjacent tracks.
- `--length-um` defaults to 200 µm for lines and 30 µm for MOM fingers.
  Finger reach must exceed the gap. Use even `--fingers` from 4 to 100,
  default 12. This MOM is a single-layer comb.
- For windings use `--shape square|octagon`, `--outer-um` and `--turns`.
  Defaults are octagon, 160 µm per winding excluding leads and three turns.
  The split loop has one turn. Paired structures use two winding footprints.
- Use the [inductor generator](inductor.md) for target inductance, RC
  extraction and the GF180 two-terminal openEMS workflow. The device
  catalogue does not assign RF performance from shape alone.

## Outputs of `device generate`

Look under the returned run directory (default `~/mg/runs/`).
`device.json` records the PDK build, geometry options, terminal rectangles,
verification scope, individual checks, relative paths and SHA-256 hashes.
`preview.svg` is drawn from saved GDS contours. `views/gds` and `views/lef`
hold the physical layout and abstract. The LEF reserves used routing
layers outside the terminal windows. Review the parent floorplan, return
path, substrate ties and electromagnetic keepouts before placement.

**PDK primitives.** Magic generates the PCell on its internal grid, or MG
reads the fixed cell from the installed PDK. MG generates a separate
schematic from the request in `views/spice`. PASS requires pin coverage,
zero Magic and KLayout DRC violations, a Netgen match and a finite,
positive nominal ngspice response at 27 °C. The screen uses a single bias
point and checks the response below 1 A for current or 1 nF for capacitance
at 1 MHz. See `sim/input.spice` and `sim/ngspice.log`. It does not measure
a tuning curve, breakdown, reliability, ESD rating or post-layout specs.
Check the detailed reports in `drc/result.json` and `lvs/result.json`.

**Planar structures.** PASS requires both DRC engines, terminal metal
coverage and read-back checks of conductor groups and via connectivity.
The transformer and balun require electrically separate windings. MG
also requires Magic capacitance extraction, a reduced RC network, and an
ngspice check of the exported model. There is no PDK device LVS model for
these metal patterns. The separate characterization step checks terminal
nets. These standalone views have no IP or tapeout qualification.

## Reusable planar SPICE models

A normal single-device run exports `artifacts.spice` in
`views/spice/<cell>.spice`. Preview skips extraction and model generation.
Use a different cell name for each geometry you want to include together.
To generate the nine default cells as a single relocatable include, run

```bash
scripts/mg device generate --kind all-planar --pdk gf180mcuD --wait-s 900
```

Use `--pdk sky130A` for a separate library. Each matrix uses one PDK build.
The aggregate `artifacts.spice` is emitted after all nine checks pass.
Copy that file next to the circuit deck. For example, this ngspice deck
drives the balun primary and loads both halves of the secondary.

```spice
* Balun small-signal example
.include "mg_gf180mcuD_planar.spice"
V1 src 0 DC 0 AC 1
Rs src pri 50
X1 pri 0 outp outn 0 mg_balun
Rp outp 0 50
Rn outn 0 50
.ac dec 10 1meg 100meg
.print ac vm(outp,outn)
.end
```

| Default subcircuit | Pin order |
| --- | --- |
| `mg_mom_cap` | P N SUB |
| `mg_spiral`, `mg_differential_inductor` | P N |
| `mg_center_tapped_inductor` | P N CT |
| `mg_transformer` | P1 P2 S1 S2 |
| `mg_balun` | P1 P2 S1 S2 CT |
| `mg_transmission_line` | GND_REF IN OUT |
| `mg_coupled_line` | GND_REF IN1 OUT1 IN2 OUT2 |
| `mg_loop_antenna` | P N |

GND_REF is the physical GND pin in the same position. This spelling prevents
ngspice from silently shorting a driven return to node 0. Connect it to 0
for a grounded line.

The MOM has series plate resistances and an explicit simulation substrate
pin SUB. Tie it to 0 for the grounded-substrate test. Other models reference
substrate capacitance to 0. CT is the center tap. All values use fixed
geometry and nominal materials. Magic supplies coupled capacitance and the
sheet model supplies resistance. For the eight magnetic and line devices,
MG estimates self and mutual inductance from conductor centerlines with a
finite-radius approximation. Lines are lumped sections. Use these models
for initial simulations. They omit distributed propagation, frequency-dependent
loss and far-field radiation.

The generator drives each port with 50 Ω source and load impedances. It
checks finite, reciprocal and passive response at 1 MHz for MOM and 100 MHz
for the other models, plus device-specific response checks. See
`device.json` under `checks.simulation` for pins, example and scope. From the
individual model directory, run `ngspice -b check.cir` to repeat the test.
For fitted models at an RF operating point use
[`device functional`](planar-functional.md#spice-equivalents).

## PDK-specific handling

- GF180 PMOS gate landings meet Metal1 area by extending away from the
  source and drain. The P-channel implant covers the gate corners.
- For an isolated GF180 P varactor, the known Magic importer can classify
  the same gate as both a varactor and a PMOS and add an N-well. MG
  excludes only MOSCAP outside the well from the forced-PMOS expression.
- For standalone SKY130A narrow poly cells MG draws the 1.27 µm URPM
  implant and preserves its physical mask in the Magic importer.
  Both importer adjustments use run-local technology copies with provenance
  and leave installed PDKs and design-rule thresholds unchanged.
- SKY130A diode `views/lvs` uses Magic's area and perimeter multipliers
  for comparison. Use micron-based geometry for ngspice.

## Characterization

```bash
scripts/mg device characterize --pdk gf180mcuD --kind all --wait-s 1200
scripts/mg device characterize --pdk sky130A --kind all --wait-s 1200
scripts/mg device characterize --kind moscap_p --width-um 4 --length-um 1
scripts/mg device characterize --kind transformer --turns 4 --outer-um 180
```

MCP exposes `device_characterize`. Each invocation generates fresh views
and runs the checks above. A single kind accepts the same geometry options
as `device generate`. The cell name `mg_post` is reserved for the simulation
model. The `all` option uses default geometries, one directory per kind and
one `matrix.csv` per PDK. It continues after a failure and requires every
row to pass. To collect a background run use `scripts/mg job wait <id>`.

Read `characterization.json` for the final verdict, hash inventory and
measurement conditions. The separate `device.json` covers only generation.
In `characterization/`, the Magic output and provenance bind the extraction to
the GDS hash, top cell and requested mode. `extracted.spice` is the simulation
view. `input.spice`, `ngspice.log` and `curve.csv` preserve the bench, simulator
output and numeric sweep. Verify both DRC engine results and check the LVS
scope before interpreting the curves.

### Native devices

The gate requires a Netgen match without property errors, an extracted
device of the requested model with the correct ports, positive parasitic
R and C, and a complete finite nominal sweep. The SKY130A M3 model is
a designed resistor. Its own resistance is excluded from interconnect
counts. Magic zero-valued capacitors are counted separately and omitted
from the simulation view. The implicit substrate nodes `VSUBS` and
`w_0_0#` are grounded. SKY130A diode area and perimeter are converted
from Magic units and checked against the requested geometry.

The schematic and full-RC instances share the same biases at 27 °C.
Each measurement has 21 equally spaced bias points. The reported maximum
difference is the largest absolute post-minus-pre change divided by the
largest absolute schematic response. No application-specific tolerance
is implied. Inspect the full curve when assessing leakage or matching.

| Family | Bias sweep | Response |
| --- | --- | --- |
| NMOS, PMOS | Gate from off to on, 3.3 V GF180 or 1.8 V SKY130, absolute drain-source voltage 100 mV | Drain current in conduction direction, peak finite-difference gm |
| Diodes | Anode 0 to 0.7 V, cathode grounded | Forward current |
| NPN | Base 0.4 to 0.8 V, collector 1.2 V, emitter grounded | Collector current and peak finite-difference gm |
| MOSCAP, varactors | Gate 0 to nominal drive, negative for P type, 1 MHz AC | Parallel capacitance in fF from gate susceptance |
| Resistors | 0 to 100 mV, or 100 µV for metal | Current and endpoint resistance |

### Planar structures

Metal-only layouts have no PDK primitive for device-level Netgen comparison.
The additional interconnect LVS compares actual Magic `.ext` ports and
aliases against schematic conductor groups. The earlier GDS polygon and via
check runs independently. This checks for opens, shorts, unlabeled conductors
and lost terminals. A correct terminal partition cannot establish winding
inductance, turns ratio or RF equivalence.

Magic coupled C collapses each continuous wire to a single node.
MG recovers resistance from the GDS polygons using KLayout triangular
meshes, nominal technology LEF sheet and via values, and SciPy sparse
solves with equipotential contacts. Every via links nearest mesh vertices.
Two mesh densities must agree within 10% for every branch. Single-contact
plates and returns assume uniform charging current per area. A reduced
pi model splits each conductor's total C equally between ends, or 25/50/25%
for a center tap. Mutual capacitance is apportioned using both conductors'
weights. The substrate is at AC ground.

The 31-point AC sweep from 1 MHz to 1 GHz measures the real and imaginary
parts of the RC impedance per winding, plate pair or signal trace. Each
return endpoint and GND are grounded, unused signal inputs and taps are
open. For small MOM capacitances, direct evaluation of real impedance can
lose precision. The bench evaluates it from the power dissipated in both
plates divided by the squared input current magnitude. A 1 V AC source
sets a DC reference for the isolated input plate. A passive RC response must have positive real and negative imaginary
impedance. This is a lumped parasitic approximation. It excludes magnetic
coupling, inductance, wave propagation, skin effect, radiation, and RF
qualification. For a separate GF180 spiral EM sweep use
[`inductor generate` with openEMS](inductor.md).

## Functional measurements

Use [`device functional`](planar-functional.md) to measure differential or
branch inductance, mutual inductance, amplitude and phase balance, line
impedance, crosstalk and near-field loop transfer with openEMS. The MOM
screen uses the RC measurement and a capacitance consistency check.

### Spiral benchmark repeatability

Use `scripts/mg device functional --kind spiral --benchmark --pdk gf180mcuD`
for the four-turn 3 nH target at 1 GHz. Other PDKs use a fixed outer dimension
of 153.63 µm and report the measured inductance. For GF180MCU-D and SG13CMOS5L,
the preset records 48,000 openEMS steps with offset and baseband pulses,
respectively. The residual energy limit of −36 dB and impedance and scattering
tail checks still apply. Terminal LVS checks the interconnect. The openEMS
result is a separate model-dependent electrical screen at the selected frequency.
