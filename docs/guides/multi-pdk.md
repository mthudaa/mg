# IP, RTL and mixed integration on four PDKs

Use a local MG installation, the target PDK, Magic, KLayout, Netgen, ngspice
and a local LibreLane image with compatible Magic and Icarus Verilog.
Run `scripts/mg doctor` before implementation. MG launches LibreLane
offline. The [IHP setup](ihp.md) covers OSDI and the tested image.
Results default to `~/mg/runs`. Preserve the entire IP folder when moving a package.

| PDK | Supply | Native standard cells | Digital STA | Regression folder and suffix |
|---|---:|---|---|---|
| gf180mcuD | 3.3 V | gf180mcu_fd_sc_mcu7t5v0 | TT | multi, gf180mcuD |
| sky130A | 1.8 V | sky130_fd_sc_hd | FF, TT, SS | multi, sky130A |
| ihp-sg13g2 | 1.2 V | sg13g2_stdcell | fast, typical, slow | ihp, sg13g2 |
| ihp-sg13cmos5l | 1.2 V | sg13cmos5l_stdcell | fast, typical, slow | ihp, sg13cmos5l |

## Analog IP

```bash
scripts/mg ip generate --pdk sg13g2 --netlist tests/netlists/ihp/inverter.spice --ip-version 1.2.0 --wait-s 600
scripts/mg ip generate --pdk sky130A --netlist tests/netlists/sky130/ota_5t.spice --wait-s 600
scripts/mg ip catalog --pdk sg13g2
```

Use the returned package index as `$IP`. A release records its PDK variant,
revision, file hashes and integration recipe. Mixing PDKs fails even when
their upstream revision strings coincide. Recheck a copied package.

```bash
scripts/mg ip check --package "$IP"
scripts/mg ip characterize --package "$IP" --input IN --output OUT --pvt --wait-s 900
```

The timing example uses the IHP inverter. Supply explicit input/output
directions in GF180 and SKY130 macro pin settings. See the mixed examples.
The generator accepts placement hints. IHP uses its native Metal3 interface.
SKY130 DesignContext uses ordinary guard rings. For deep wells use Hybrid. Keep the GF180 isolation choice explicit
when a circuit needs a specific well topology.

The professional profile requires physical checks, full RC and equal via
counts with at most 5% length mismatch on recognized pairs. IHP measures
the routed pair paths. [Guarded OTAs](ihp.md#guarded-ota-placement)
use Metal2 gate access and Metal3 spines with a 2% extracted R and C
balance limit. General routing measures Metal2 drops, Metal3 bars
and Metal4 spines. Device-internal wires are
outside this metric. Use `--rc-candidates 2` through `4` for bounded search.
On IHP, `layout optimize` compares native routing and shared diffusion under
the default RC objective. Explicit hints constrain the alternatives.
Inspect the candidate reports for rejected cases and retained baselines.

Unate characterization measures rise and fall over four ramps and three
loads. Full PVT uses five MOS corners, the profile minimum, nominal and
maximum supplies and −40, 27 and 125 °C plus a nominal point at 25 °C.
SKY130 shares the model load across twelve electrically independent copies
with ideal supply and stimulus sources. Timing libraries are separate
artifacts. An interface-only Liberty file carries no measured arcs.

## RTL and custom SPICE

```bash
scripts/mg rtl generate --config tests/rtl/multi/count_sky130A.json --wait-s 900
scripts/mg ams check --config tests/rtl/ihp/mixed_sg13g2.json
scripts/mg ams run --config tests/rtl/ihp/mixed_sg13g2.json --wait-s 900
scripts/mg ip generate --composition tests/rtl/multi/mixed_gf180mcuD.json --ip-version 1.2.0 --wait-s 900
```

For other variants use `tests/rtl/<folder>/{count,mixed}_<suffix>.json`.
Each `mg.rtl/1` file describes a single-clock top, RTL sources, clock,
die area and optional `spice_macros`. Each flat instance needs a unique name
and an origin in µm. Supply exactly one of `netlist` and `package`.
For an existing analog package replace the netlist and its placement or
pin options with `"package": "<path to manifest.json>"` in a local project.
Run `scripts/mg ip qualify --package "$IP" --config project.json --wait-s 900`.
MG checks package identity, placement, top-level physical metrics, digital
STA and a polygon XOR of the instantiated GDS against the source macro.
Macro LVS runs at transistor level. Top LVS uses macro interfaces.
The core-only SKY130 adapter clears missing pad library declarations in
the container and leaves the installed PDK unchanged.
The local SKY130 Magic CIF input deck builds pwell from tap and diffusion
outside nwell. When Magic stream-out reports unknown pwell 64/44, MG
surfaces `SKY130_PWELL_IMPORT`. Inspect the original KLayout checks and
the embedded polygon XOR. Magic alone does not establish preservation of
this explicit drawing layer.

For functional verification add a repository-relative `testbench` with
module `tb` that checks outputs, fails with `$fatal` and prints a line
starting with `PASS` upon completion. MG measures the nominal PEX operating
point at each binary input vector. Valid static levels must stay within
−10% to 20% or 80% to 110% of the nominal supply. The resulting truth
table drives zero-delay RTL and standard-cell gate simulations.
This method covers combinational interfaces with one to six inputs,
one or more outputs and a single supply pair. IHP integration accepts
LV MOS macros with VDD and VSS. Use `ams run --stage electrical` to test
RTL with measured PEX logic before implementation. Use `--stage compose`
for physical implementation without a required testbench. A supplied
testbench still runs. Preparation alone returns `NOT RUN`.

The counter regression uses an inverter on enable and checks 100 cycles
including reset. The tests do not establish continuous-time co-simulation,
analog feedback behavior, timing through a custom macro, pad-ring readiness
or tapeout qualification. GF180-specific AMS projects, the full hierarchical
composition engine and technology-specific device catalogs have separate
support limits.

Run the live matrix locally with
`MG_TEST_MULTI_PDK=1 .venv/bin/python -m pytest -q tests/test_multi_pdk_ip.py`.
The live tests create new runs. Without that variable the suite runs
the offline contracts only.

## Parameterized and unfamiliar circuits

Use the same design file on all four PDKs. Supply an explicit model mapping
for generic MOS names and the dimension convention used by the input deck.
The following example uses the nominal-voltage N and P devices from the
selected technology. Change `pdk` to gf180mcuD, sky130A or sg13cmos5l
to use another process.

```bash
pdk=sg13g2
design=tests/netlists/portable/weighted_sum.spice
opts=(--top weighted_sum --pdk "$pdk" --spice-units si --model-map '{"nch":"@nmos","pch":"@pmos"}')
scripts/mg netlist check "$design" "${opts[@]}"
scripts/mg layout plan "$design" "${opts[@]}" --wait-s 300
scripts/mg layout generate "$design" "${opts[@]}" --layout-profile professional --pex-mode 3 --wait-s 600
```

With `--top`, MG resolves local X instances, scalar .param assignments,
header defaults, caller overrides, continuation lines and arithmetic
(+ − × ÷ and parentheses). Define parameters before referring to them.
The parser accepts physical X leaves and M, Q, R or C with a supported
model in PDK terminal order and the parameters required by the adapter.
For example, `R1 a b VSS rppd W=1u L=4u` describes a physical IHP resistor.
Ideal values such as `R1 a b 10k` require explicit device selection and sizing.
External includes, model definitions, behavioral sources, simulation controls,
recursive calls and ambiguous mappings are rejected. The double underscore
separates hierarchy segments. Limits are 32 nested levels and 10,000 expanded
instances. These are parser bounds, not layout capacity claims.

`--spice-units si` reads W/L in metres with optional scale suffixes.
`um` takes numeric microns. `native` follows the PDK, including unitless
microns on SKY130. The translator normalizes nf/ng, preserves m, and
records the exact technology SPICE, instance origin map and source hashes.
Use `netlist elaborate --netlist FILE --top CELL` for a separate flat deck.
An explicit mapping is a design choice. Recheck electrical specifications
for each technology, even if the source topology is identical.

With no layout overrides, `--top` selects Hybrid on the Unified backend with connectivity ordering.
After the specialized OTA check, the planner looks for two whole-circuit
structures using device terminals, dimensions and connectivity. It records
the choice in `metrics.placement_order.structure` and the placement axis in
`axis_nm`.

* `differential_bank` supports pairs of NMOS inputs with independent tail
  biases and a shared pair of diode-connected PMOS loads. Matched devices
  need even unit counts, and each sink needs one or two units. The planner
  stacks reflected AB/BA rows on one axis with edge dummies and shared
  source diffusion. The professional profile checks each input pair and
  the output pair for equal via counts, at most 5% length mismatch and
  at most 2% extracted R and C mismatch.
* `complementary_columns` aligns single-unit pull-up and pull-down gates
  by output network. Compatible neighbors share diffusion. Alternate
  networks are reflected. M3 drops use ordered M2 tracks with space for
  pin access. Separate intervals may share a track. Unequal device widths
  are preserved, so aligned gates do not imply identical active areas.

For partial matches and cyclic track constraints, Hybrid searches for weighted rows. Explicit Unified retains the original functional rows.
An explicit leaf list bypasses both group planners. `placement_order: "source"`
retains the previous source-order behavior. The connectivity heuristic
ignores supply nets, compares
signal spans for two graph walks and a canonical ordering, then packs the
devices by polarity and matching constraints. The reported span is an
ordering estimate in index steps. It cannot replace measured wire length
or full RC. Above 256 leaves only the canonical candidate is used.

To guide the order, use `--hints '{"routing_style":"unified","placement_order":["xm1","xm2"]}'`
with the complete set of leaf names from instances.json. This supplies
priority before matching and row packing. Use DesignContext hints for
absolute placement, explicit isolation, or custom grid routing. For example,
use `--isolation unified_dnwell --router '{"grid_pitch":1.0,"ripup_iterations":6}'`
on the GF180 interlock. Use explicit Hybrid hints for the multi-PDK deep-well option described below.

Run `MG_TEST_PORTABLE_SPICE=1 .venv/bin/python -m pytest -q tests/test_portable_hierarchy.py`
to exercise both examples. The interlock checks 16 static input vectors.
The weighted differential summer checks five operating points, polarities,
offset below 1 mV and a response ratio of 1.8 to 2.2. Both are nominal
screens of mapped schematic and PEX decks.

## Hybrid placement and routing

```bash
scripts/mg layout generate tests/netlists/unified/ihp.spice --pdk sg13g2 \
  --hints '{"routing_style":"hybrid","target_aspect_ratio":1.1}' \
  --layout-profile professional --pex-mode 3 --wait-s 600
.venv/bin/python tests/benchmarks/portable.py --run --hybrid --nominal
```

For flat decks, request Hybrid explicitly. The equivalent hints are
`{"routing_style":"unified","placement_style":"hybrid"}`. The profile supplies
the process rules, [device geometry](devices.md#hybrid-device-geometry)
and contact stacks. The policy preserves recognized matched structures.
For general circuits it computes levels from conducting source/drain paths
to supply rails, packs compatible fingers into rows and reserves routing
space between rows. Local M2 tracks and M4 crossovers are horizontal.
M3 drops are vertical. Length, area and the requested width/height ratio
guide candidate selection. The ratio is a soft target between 0.1 and 10.

Use passive groups to constrain side selection and matching. For example,
the following hints keep four equal resistor units on the left and allow
the other native passives to use either side.

```json
{
  "routing_style": "hybrid",
  "passive_placement": {"mode": "peripheral", "allowed_regions": ["left", "right"]},
  "groups": [{"members": ["XR0", "XR1", "XR2", "XR3"],
              "region": "left", "matching": "common_centroid"}]
}
```

The default search includes top and bottom. Matching uses equal physical
units classified by terminal connections. Supply the units in SPICE.
The placer rejects incompatible geometries and counts that cannot be
reflected about one center. For a fixed priority, use `placement_order`.
Absolute coordinates and custom grid routing use DesignContext.

Inspect `metrics.floorplan`, `metrics.device_generator`, `metrics.extracted_rc`
and the placement snapshot. On eligible differential inputs the professional
CLI can try up to three further verified layouts, extending M3 pin access
to reduce extracted mismatch. This can increase capacitance. Setting
`input_landing_nm` manually freezes this adjustment. Read the pair limits
and simulation results separately from physical verification.

### Matching existing resistors

Hybrid can replace identical native three-terminal poly resistors in a
larger circuit. Run the standalone generator for an independent pair,
or supply an existing netlist to the layout command.

```sh
scripts/mg device centroid --pdk gf180mcuD --kind res --connection matched \
  --model ppolyf_u_1k --counts 4 4 --width-um 1 --length-um 10 --wait-s 300

scripts/mg layout generate --netlist tests/netlists/ihp/bridge.spice \
  --pdk sg13g2 --layout-profile professional --pex-mode 3 \
  --hints '{"resistor_matching":"auto"}' --wait-s 300
```

Each independent resistor in the standalone generator has separate P and N
pins. The substrate is VSS. Use one count of four per logical resistor.
For a circuit, the original pins and the connections to every other device
stay intact. A `resistor_matching` hint selects Hybrid when no routing style
is supplied. The default flat DesignContext flow stays unchanged.

| Hybrid mode | Effect |
| --- | --- |
| `auto` (default in Hybrid) | Prefer existing LAB4 strings and eligible parallel arrays. Form banks of identical original resistors and leave isolated singletons intact. |
| `matched` | Request replacement explicitly, including a four-cell implementation of an isolated single resistor. A singleton has no matching partner and is reported as order zero. Explicit LAB4 strings retain their units. |
| `series` | Require at least one compatible, explicitly tapped LAB4 string. |
| `off` | Disable string recognition and replacement. Existing parallel placement is unchanged. |

The replacement network is `(R + R) || (R + R)`. Each unit retains the
original model, W, L and substrate. The two branch midpoints are private.
Each branch runs in the opposite direction to its mirror to distribute
both external terminals over both edges. The generator uses an end dummy
at each side of each row, a local guard and M2/M3 crossovers.

A pair uses ABBA / BAAB with identical first and second position moments.
For three or more resistors the full bank guarantees equal first moments.
Up to 32 original resistors fit in one bank. For larger banks split the
selection into explicit groups. Use the tapped series generator below
when higher-order matching of more than two sections is needed. Different
models, widths, lengths and substrate biases must not be merged. Ideal
two-terminal SPICE values require mapping to a supported PDK model first.

To fix a pair in a circuit, add a group to the Hybrid hints. Unlisted
resistors remain eligible for automatic grouping.

```json
{
  "routing_style": "hybrid",
  "resistor_matching": "auto",
  "groups": [
    {"members": ["XRREF1", "XRREF2"], "region": "left", "matching": "common_centroid"},
    {"members": ["XROUT1", "XROUT2"], "region": "right", "matching": "common_centroid"}
  ]
}
```

Inspect `metrics.resistor_replacement` for the parent-to-unit map, bank
order and nominal network check. The structural check verifies the branch
endpoints, private nodes, unit parameters, port order and untouched devices.
The outputs `original_spice`, `resistor_units`, `spice` and `pex` respectively
contain the input, expanded network, LVS reference with dummies and extracted
circuit. `array_svg` labels the bank in the GDS view. LVS compares the routed
device topology to the expanded reference. The nominal linear resistance
identity does not guarantee the same nonlinear resistance, frequency response
or noise. Four active units per resistor increase area and parasitics. Compare
the original, expanded and extracted circuits with the intended bias and load.

### Tapped poly resistor strings

Generate a four-section second-order common-centroid divider with eight
identical poly units per section and grounded edge dummies.

```sh
scripts/mg device centroid --kind res --connection series --counts 8 8 8 8 \
  --pdk gf180mcuD --model ppolyf_u_1k --width-um 2 --length-um 2 --wait-s 300
```

Use `--pdk sg13g2` or `--pdk sg13cmos5l` with `--model rppd`. For
`--pdk sky130A`, omit the model and width to select the native fixed-width
xhigh poly cell. The default connection remains parallel.

The pin order is VREF, TAP1 through TAP3, VSS. R0 starts at VREF.
The same resistor PCell is used for all units, including the two dummies
in each row. The four active rows run from top to bottom as follows.

```text
D  0 1 2 3  3 2 1 0  D
D  3 0 1 2  2 1 0 3  D
D  2 3 0 1  1 0 3 2  D
D  1 2 3 0  0 3 2 1  D
```

For N sections (2–8), each count must be the same positive multiple of
2N. Limits are 64 units per section and 128 active units overall.
Identical sums of x, y, x², xy and y² cancel a common quadratic spatial
variation in the sum of unit resistances. GDS readback checks the actual
resistor markers, dummy locations and the local Metal1 guard. Short links
join adjacent units. Crossovers and return tracks use the upper metals.

For an existing SPICE circuit use `--hints '{"routing_style":"hybrid"}'`.
The default `resistor_matching` mode is `auto`. A string must consist of
identical explicit three-terminal units on the ground substrate. Ports
and loads such as MOS gates mark tap boundaries. The string generator
retains the original unit count and never subdivides a continuous device.
The separate matched mode above implements an equivalent resistance with
four full-size cells. For a string near a MOS core, a passive group
containing the complete string may specify a `region` and
`"matching":"common_centroid"`.

The standalone command includes a labeled GDS view in `artifacts.array_svg`. It reports `metrics.divider.source` and
`metrics.divider.pex` from nominal ngspice DC runs at 27 °C with VREF
at 1 V and no tap loads. Each effective section resistance is the voltage
drop divided by supply current. The reported spread is the range divided
by the mean, expressed in ppm. The measurement includes the effects of
the extracted wiring represented in the PEX deck. The test checks for a
conducting, monotonic divider and reports tap error without imposing a
user accuracy limit. Random mismatch, corner and yield characterization
require separate runs. The unloaded measurement is skipped for embedded
strings because the parent circuit determines the loads.

### Hybrid deep N-well

Use a complementary MOS-only core with contacted body banks for both
polarities. Hybrid connects the deep well to VDD via the PMOS well and
returns the isolated NMOS body and outer substrate ring separately to
VSS. The two ground connections share a net. Independent back bias,
single-polarity banks, passives and BJTs are outside this mode.

| PDK | Deep mask | Isolated NMOS body |
| --- | --- | --- |
| GF180MCU-D | DNW 12/0 | Drawn LVPWELL 204/0 |
| SKY130A | DNW 64/18 | Opening in a continuous N-well collar |
| SG13G2 | nBuLay 32/0 | Opening in a continuous N-well collar |
| SG13CMOS5L | Prohibited by IHP rule 3.2 | Use ordinary wells |

The KLayout CMOS5L deck `forbidden/3_2_forbidden_cmos5l.drc` explicitly
forbids nBuLay. MG rejects deep-well requests for this process. It
does not substitute another mask or return an ordinary macro.

```sh
scripts/mg layout generate tests/netlists/sky130/inverter.spice --pdk sky130A --isolation dnwell --pex-mode 3
scripts/mg ip generate --netlist tests/netlists/ihp/inverter_hybrid.spice --pdk sg13g2 --isolation dnwell
```

For portable layouts select `--hints '{"routing_style":"hybrid"}'` and
`--isolation dnwell` (alias `unified_dnwell`). A bare `--isolation` option
on SKY130A or IHP selects Hybrid. GF180 preserves its DesignContext
default. Within Hybrid omit isolation or choose `auto` for ordinary wells.
For SPICE IP, `ip generate --isolation dnwell` selects Hybrid on all three
supported processes. A recipe can also pass
`{"routing_style":"hybrid","isolation":"dnwell"}` as hints. Keep
DesignContext macro and router settings separate.

Inspect `metrics.isolation` for the actual mask, geometry in nm and bias
nets. GDS readback checks the buried mask, P-well or N-well collar and
body-bank positions. Use DRC and LVS for process and contact checks.
Compare area and extracted RC with the ordinary layout before choosing
isolation. These checks do not measure substrate noise attenuation.

### Vertical spacing in hybrid circuits

For a weighted-channel circuit with local device guards, MG first routes
a trial array. It measures the occupied tracks on both sides of each MOS
block, including extended input landings and cross-core bridges. It then
removes unused vertical space in 20 nm steps and routes the final array
with the same device order. A guarded centroid moves as a unit, including
its dummies. The pass leaves passive-to-well seams, deep-well frames and
dedicated topology templates unchanged.

In `metrics.floorplan`, `trim_before_row_nm` maps each shifted boundary
to the space removed there. `vertical_compaction_nm` is the sum over the
MOS core. A taller side bank can still set the overall layout height.
Use the final bounding box and extracted RC to compare designs.

### Supply edges in hybrid circuits

The boundary MOS rows face their signal access toward the interior.
VDD and VSS run on M3 along the PMOS and NMOS edges respectively.
In the weighted-channel router each supply diffusion on the rail-facing
row has a direct feed. Shared diffusion needs one feed per physical
contact column. Folded pass banks extend existing M3 feeds through
aligned contacts when nearby metal permits it. Other rows use local
tracks into supply spines. Specialized templates also use M1 links into
the contacted body loop. Standalone centroid primitives retain the
two-sided interface described in the device guide.

Check `metrics.floorplan.power_rails` and `verification.power_rails` in
the layout snapshot. The GDS check verifies the M3 bar across the MOS
bank and checks the gap from the bar to the outer diffusion envelope on
all routed metals. The reported `gap_nm` is edge to edge. Hybrid circuits
require at least 500 nm between the lower edge of the horizontal VDD bar
and the top of PMOS diffusion. Local power feeds can cross this gap.
The separate `guard_gap_nm` check measures from the outer M1 edge of
the MOS body ring to the inner edge of the horizontal M3 supply bar.
VDD and VSS target 600 nm, with an inclusive 500–1000 nm window.
In a deep well the measurement uses each device bank's body loop.
With deep isolation, each weighted group has a local contacted M1 loop.
Matched arrays include their dummy units. Column and differential banks
retain local clearance for the rail contacts. The buried well encloses
the union of the bank footprints. Its outer substrate tap follows the
well at the adapter clearance and connects directly to the lowest NMOS
loop with two M1 straps. Upper-metal spines and pin landings may extend
outside this tap. Only the macro boundary must contain all routing.

In the placement snapshot, inspect `guard_rings` with `scope: devices`
and `scope: substrate`. Device entries record the covered rows and
`device_bounds_nm`. GDS readback recomputes these bounds from device
and gate positions and checks the complete M1 outline of every loop.
The readback also checks `verification.dangling_ends` on generated
Manhattan runs and `verification.floating_metal` on extracted metal
islands. These checks complement LVS and do not establish minimum wire
length or electromigration limits.

For flat Magic GF180 PEX with an internal capacitor-only `VSUBS`,
the ngspice testbench adds a 1 TΩ DC return to VSS to avoid a singular
operating point. `sim run` reports this as `vsubs_dc_return_ohm`.
This is a numerical reference, not an extracted substrate model.
The archived PEX, explicit substrate ports and device-connected
substrate nodes are left unchanged.

Where present,
`direct_feeds` counts distinct directly connected diffusion contact
positions. Vertically aligned positions may share a metal stripe.

### Hybrid IP regression with LibreLane

Run `MG_TEST_HYBRID_IP=1 .venv/bin/python -m pytest -q tests/test_multi_pdk_ip.py -k hybrid_inverter_in_rtl`
with the local PDKs and LibreLane container available. The four ordinary
fixtures and deep-well fixtures for GF180, SKY130A and SG13G2 use a
4-bit counter with an
inverter driving the enable input. The IHP fixture uses the Hybrid
adapter's 0.28 µm minimum drawn length. The test places the M3 supply
pins under both vertical grid straps. The fixture coordinates depend
on the PDK grid and macro dimensions. Recheck power connectivity when
either changes. The regression checks embedded GDS XOR, physical
checks, digital timing and nominal static PEX logic in RTL and gate
simulations. Paths through the macro remain outside digital STA.

For flat X-device PEX, `max_port_to_diffusion_ohm` measures the maximum
resistance to an active MOS D/S terminal on each resolved port, excluding
fully shorted devices. The separate `max_port_to_terminal_ohm` includes
body and passive connections. Neither metric gives a current rating.
Check loaded voltage drops and electromigration limits for the actual
operating conditions.

### GF180 Hybrid analog macros in AMS8

For GF180MCU-D, Hybrid accepts an optional `composition_pins` map containing
exactly the SPICE signal ports and their `input`, `output` or `inout`
directions. This emits explicit Verilog supplies and Metal4 supply pads
with eight Via3 cuts per pad. Device guard rings stay local. Designs with
upper-metal obstructions also move signals to the periphery. Generation
fails when no straight Metal3 escape is available. The default standalone
pin geometry stays unchanged. These pads target the AMS8 grid with 12 µm
pitch, 1.6 µm strap width, 4.4 µm spacing and power-aligned placements.

From the repository root, use the example helper with the project Python
and a compatible LibreLane image as described in [RTL](rtl.md).

```bash
export PYTHONPATH=src
helper=projects/ams8/hybrid.py
hints=$(.venv/bin/python "$helper" --hints inverter)
scripts/mg ip generate --netlist tests/netlists/inverter.spice --pdk gf180mcuD \
    --hints "$hints" --wait-s 1800
# Use artifacts.manifest and artifacts.package from the successful result.
.venv/bin/python "$helper" --composition serdes "$manifest" > serdes-hybrid.json
scripts/mg ams audit --config serdes-hybrid.json
scripts/mg ip qualify --config serdes-hybrid.json --package "$package" --wait-s 4800
```

Use the following order for `--composition` manifest arguments. Generate
each child with `--hints` for its own name.

| System | Child manifests in order |
| --- | --- |
| serdes | inverter |
| pll | charge_pump, loop_vco |
| sar | sample_hold, cdac8, strongarm |
| dac | r2r8 |

The inverter and StrongARM use `tests/netlists` and deep N-well.
The other blocks use `projects/ams8/spice` and automatic isolation.
For DAC, first write `.venv/bin/python "$helper" --ladder > r2r8-hybrid.spice`
and use that file as the IP source. It preserves the 25 ladder resistors
and adds one explicitly compared PMOS dummy with D, G, S and B on VDD
for the two-supply interface. The original ladder only has VSS.
Physical qualification and digital STA do not establish converter accuracy,
PLL lock or serial link operation.

## Default analog layout

GF180MCU-D, SKY130A, SG13G2 and SG13CMOS5L use the same DesignContext
placer, matching planner, power builder and grid router. Leave routing_style
unset. The SG13 adapter translates ng to finger count, supplies the device
geometry, taps, rules and via stacks, and uses M2 through M4 for routing.
Macro mode uses ordinary SG13 guard rings. The local MOS row places
separate diffusion islands at the planned finger pitch. An ABBA row
establishes equal centroids but does not imply shared diffusion or equal RC.

```bash
scripts/mg layout generate tests/netlists/unified/ihp.spice --pdk sg13g2 \
  --layout-profile professional --pex-mode 3 --wait-s 600
.venv/bin/python tests/benchmarks/portable.py --run --case ota_5t --nominal
```

The default matrix verifies the PDK, GDS and full-RC provenance, both
DRC results, LVS and internal connectivity. For the 5T OTA it checks the
mirror, differential pair and tail row order plus two centered ABBA arrays.
The professional profile checks matched routing lengths within 5% and equal
via counts. A pair failure still yields a nonzero exit code. A physically
verified deck remains available for the independent nominal screen.
Read metrics.extracted_rc for port loading, effective resistance and
differential mismatch. Report the 2% extracted mismatch goal separately.

The runner's context_options applies routing and pin constraints only to
specific fixtures. The SKY130 DFF and level shifter adjust grid or dummy
settings. Both SG13 comparators split the pin pairs across opposite edges.
SG13G2 OPA and two-stage OTA use south input pins and independent grid
pitches. SG13 RC filters disable the macro wrapper to retain their three
original ports. Use the SKY130 PNP build below for the BGR.

## Optional unified analog layout

Use the explicit hint below or pass `--unified` to the regression runner
to reproduce the separate compact geometry policy.

```bash
scripts/mg layout generate tests/netlists/unified/gf180mcuD.spice \
  --pdk gf180mcuD --layout-profile professional --pex-mode 3 \
  --hints '{"routing_style":"unified"}' --wait-s 600
.venv/bin/python tests/benchmarks/portable.py --run --case ota_5t --unified
```

Use `sky130A.spice` for SKY130A and `ihp.spice` for either SG13 process.
Omit `--case` for the 20-circuit physical matrix. Add `--nominal` to screen pre-layout and extracted decks at nominal voltage, 27 °C, with per-process bias. The OTA screen requires at least 20 dB gain and a unity crossing. The separate amplifier specification requires 35 dB. Omit `--run` to write
the source decks only. The runner saves evidence in a fresh MG run.
It checks PDK identity, GDS hash, DRC, LVS, extracted RC, connectivity,
row sequence, dummy placement, matching patterns, guard rings, shared
diffusion and signal route directions. Electrical tests are separate.

The adapter supplies the legal masks, contact stack, pitches, metal widths
and native passive and bipolar cells. The policy assigns M1 local contacts,
horizontal M2 tracks and M4 crossovers, vertical M3 drops and M3 pin access.
Power rails and body loops follow the device boundaries. SG13 keeps the
outer metal continuous and interrupts the substrate tap to prevent PNP
recognition. A single series resistor driving a grounded capacitor uses
opposite-edge signal pins and a ground track between signals.

A recognized five-transistor OTA with two fingers per input and mirror
device and a single tail finger uses two reflected arrays, shared sources,
eight bulk-tied dummy devices, two group rings and a perimeter ring.
Other circuits use polarity rows and a bank of native devices. Equal
even-finger devices with common source and body and distinct drains can
share diffusion in ABBA order. Inspect the measured centroids in
`layout.json`. A circuit without such a pair need not contain an array.

The supported subset uses flat nominal-voltage devices with supply-tied
bodies, W per finger 0.5 to 9.8 µm and L 0.28 to 9.8 µm on a 10 nm grid,
subject to each PDK's own limits. Unified accepts placement_order and rejects absolute position
overrides, macro overrides and unknown hints. Use `pitch_delta_nm` of
0, 100, 200 or 300 for fixed extra pitch, or omit it and add
`--rc-candidates 2` to compare verified candidates. The portable LDO uses
two series resistor segments and 25 parallel capacitor units. Matching
physical dimensions across processes does not guarantee equal electrical
values. Compare nominal and extracted performance before choosing sizes.

### SKY130 PNP resistance extraction

Magic 8.3.709 can crash when tracing the PNP collector into the well plane
at its synthetic boundary. For this revision, use a separate local build
from the pinned Magic Git checkout. The fix skips only the four boundary
sentinels in the terminal traversal. It retains the original decks and VSS.
Build once and record `build.json` with the experiment.

```bash
.venv/bin/python scripts/build_ihp_magic.py "$MAGIC_SOURCE" --sky130-pnp --tcl-lib "$TCL_LIB"
export MG_SKY130_PNP_MAGIC="$PWD/.venv/share/mg/sky130-pnp-magic/bin/magic"
.venv/bin/python tests/benchmarks/portable.py --run --case vref_bgr_1v2
```

The matrix runner uses that executable only for SKY130 BGR. For a single
CLI call set `MG_MAGIC` explicitly. A crash in the stock tool remains a
failed extraction. Preserve tool provenance when comparing results.

### Nominal sizing for the portable regression

```bash
.venv/bin/python tests/benchmarks/portable.py --run --hybrid --nominal --nominal-sizing
```

The optional sizes apply only to the portable fixtures. User circuits retain
their specified dimensions. Omit `--nominal-sizing` to reproduce the original
cross-process geometry comparison. The nominal testbench, loads and acceptance
limits stay fixed. The SKY130A PNP fixture needs the compatible Magic build
described above.

| Process | Changed fixtures and dimensions in µm |
| --- | --- |
| SKY130A | BGR XR2a–d L=17, ESD XR1 L=45, telescopic XM1 L=4 |
| SKY130A | LDO XM5–9 W/L=128/0.28, 16 fingers, XM10 W/L=48/0.28, 8 fingers, XR4 L=30 |
| Both IHP | BGR XR2a–d L=60, mirror XM1–2 L=2 |
| Both IHP | LDO XM6–9 W/L=512/0.28, 64 fingers |

Hybrid routing detects parallel MOS paths between an external port and a rail
with the same gate, body, device model and length. For a combined width of at
least 384 µm, the router reserves space for 5.4 µm vertical M3 tracks, uses a
nine-cut connection to each row and places the supply access near the median
tap. This geometry heuristic still requires DRC, LVS and extracted load tests.
It does not establish electromigration limits.

The LDO screen checks the last microsecond of a 10 µs transient at 1 and
10 mA, with a 1.20 V target and 60 mV tolerance. The nominal IHP supply
is itself 1.20 V. Passing this screen gives no guarantee of line regulation,
dropout margin across PVT, startup overshoot or loop stability. The ESD
fixture tests simulated leakage and turn-on only.
