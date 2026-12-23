# Generated components and hierarchical SPICE

Use a SPICE X instance to connect a generated component. The cell name selects a
manifest from an explicit catalogue. The instance node order follows the generated
`.subckt` and the LEF pin order. Run these examples from the repository root.
Use `scripts/mg` in place of `mg` to run the current checkout.

## Explore a hierarchy without an RF library

The [chain example](../../examples/spice/hierarchy/chain.spice) includes a
two-stage block that includes an inverter definition. The top instantiates
the two-stage block twice with different parameters.

```sh
input=examples/spice/hierarchy/chain.spice
models='{"nch":"@nmos","pch":"@pmos"}'
mg netlist elaborate "$input" --top auto --pdk gf180mcuD --model-map "$models" --spice-units si
mg sim run "$input" --top auto --pdk gf180mcuD --model-map "$models" --spice-units si \
  --analysis op --supplies '{"VDD":3.3,"VSS":0}' --sources '{"A":0}' --probes Y
mg layout generate "$input" --top auto --pdk gf180mcuD --model-map "$models" --spice-units si --pex-mode 3
```

Choose `--top chain` to select an explicit root. With `--top auto`, exactly
one definition must be unreferenced. MG supports repeated instances, positional
pin mapping, local numeric parameters, instance overrides and arithmetic.
It keeps each instance's internal nodes separate. The `hierarchy.json` file
records each expansion path, pin bindings and parameters. `instances.json`
maps flattened leaf names back to the original paths. `source.json` records
hashes for the source files and flat netlist.

Local `.include` and `.inc` statements are resolved relative to the containing
file when using `--top`. Use only schematic source files under the top file's
directory with suffixes `.spice`, `.sp`, `.spi`, `.ckt`, `.cir` or `.inc`.
Keep process models and simulation controls outside this input. Absolute
includes, parent traversal, include cycles, and executable directives are
rejected. The source reader has a 16 MiB aggregate budget and a 32-file nesting
limit. The elaborator limits expansion to 32 hierarchy levels and 10,000
instance visits. By default MG flattens the active devices before placement.
The original subcircuit partitions are available for tracing, but each repeated
transistor block is placed within the shared core.

Import a reusable snapshot of the design with the same flags.

```sh
mg design init chain-demo --netlist "$input" --top auto --pdk gf180mcuD \
  --model-map "$models" --spice-units si
mg netlist check --design chain-demo --pdk gf180mcuD
mg layout generate --design chain-demo --pdk gf180mcuD --pex-mode 3
```

The workspace contains the exact source files under `sources/`, the expansion
maps, and the validated `generated_netlist.spice` used by `--design`. Edits
to `sources/` require a fresh expansion. Pass the edited top file and
`--top` directly to check, simulate or lay out the edits. For a component
design, supply `--components` both at import and on later calls. The
external library stays in its original location.

The Python entry point accepts a `Path` for a schematic with includes or
SPICE text for a self-contained hierarchy. Use `components="components.json"`
with a generated library. The CLI and MCP expose the same options on
`netlist.elaborate`, `netlist.check`, `sim.run` and `layout.generate`.

```python
from pathlib import Path
from mg.pipeline import spice_to_gds_with_checks

result = spice_to_gds_with_checks(
    Path("examples/spice/hierarchy/chain.spice"),
    top="auto",
    model_map={"nch": "@nmos", "pch": "@pmos"},
    spice_units="si",
    pdk="gf180mcuD",
    pex_mode=3,
    outdir="chain-layout",
)
print(result["elaboration"]["instances"])
print(result["gds_path"], result["all_pass"])
```

## Use generated inductors, baluns and other devices

Generate the nine planar cells for the selected PDK. The resulting
`artifacts.components` names a portable catalogue. This example requires
Python 3 to read the CLI result.

```sh
mg device generate --kind all-planar --pdk gf180mcuD > library-result.json
parts=$(python3 -c 'import json; print(json.load(open("library-result.json"))["artifacts"]["components"])')
input=examples/spice/hierarchy/receiver.spice
mg netlist check "$input" --top auto --components "$parts" --pdk gf180mcuD
mg sim run "$input" --top auto --components "$parts" --pdk gf180mcuD \
  --analysis ac --ac '{"node":"A","fstart":1000000,"fstop":2000000000,"points":20}' \
  --sources '{"A":0}' --supplies '{"VSS":0}' --probes OP ON
mg layout generate "$input" --top auto --components "$parts" --pdk gf180mcuD
```

The [receiver](../../examples/spice/hierarchy/receiver.spice) drives a balun and
connects two instances of one MOM load. Components are placed in SPICE order.
The placer considers facing rows to reduce the routed footprint. The [tuned stage](../../examples/spice/hierarchy/rf_stage.spice)
combines an active inverter, a spiral and a MOM capacitor.

```sh
mg layout generate examples/spice/hierarchy/rf_stage.spice \
  --top auto --components "$parts" --pdk gf180mcuD \
  --model-map '{"nch":"@nmos","pch":"@pmos"}' --spice-units si
```

For one custom part, pass its `device.json` or `inductor.json` directly to
`--components`. For several parts, supply a JSON file such as the following.
Paths in this file are relative to its directory. Each key must match the cell
name used during generation. The CLI and MCP also accept an inline object
with paths relative to the current working directory.

```json
{
  "coil3": "inductor/inductor.json",
  "mg_mom_cap": "capacitor/device.json"
}
```

Use trusted local generator outputs. MG checks the saved status, PDK build,
GDS, LEF and model hashes, and terminal agreement. The catalogue does not
authenticate its author. Moving a library requires moving its referenced files
together. A component is fixed at its generated dimensions. Instantiate the
cell repeatedly or generate another variant to change the dimensions.

| Default generated cell | SPICE pin order |
|---|---|
| `mg_spiral`, `mg_differential_inductor`, `mg_loop_antenna` | P N |
| `mg_center_tapped_inductor` | P N CT |
| `mg_transformer` | P1 P2 S1 S2 |
| `mg_balun` | P1 P2 S1 S2 CT |
| `mg_mom_cap` | P N SUB |
| `mg_transmission_line` | GND_REF IN OUT |
| `mg_coupled_line` | GND_REF IN1 OUT1 IN2 OUT2 |
| `spiral_inductor` from `inductor generate` on GF180 | P N |

GND_REF maps to the physical GND pin. MOM SUB is an electrical substrate
reference only. Connect it to 0 or to a physically connected VSS or GND.
MG uses the nominal reusable SPICE model. A separate openEMS fit remains
specific to its measurement and frequency. A standalone EM result does not
include coupling to the other devices in a new design.

## Physical hierarchy

Add `--physical-hierarchy` with `--top` to preserve and reuse physical blocks.
See [physical hierarchy](physical-hierarchy.md) for hierarchical LVS and
RC, standalone subcircuit views and combined EM of passive networks.

## Verification boundaries for the default component flow

The active core uses the checked hybrid flow. Native generated wrappers are
translated to their equivalent PDK devices when supported by that flow.
Planar components retain their GDS geometry as children of the parent cell.
The router uses peripheral tracks, checks the saved metal and via connectivity
between child terminals and runs both DRC engines. It can reject a layout
when an independent track cannot reach a terminal safely.

For assemblies with generated spiral, differential or center-tapped inductors,
transformers and baluns, inspect `artifacts.device_lvs` and
`artifacts.hierarchical_pex`. A physical PASS requires both DRC engines,
the terminal checks below,
hierarchical device comparison and a connected extracted network.

* MG compares saved child polygons with the checked masters. It regenerates
  each winding from its PCell specification and compares metal, via and
  terminal geometry. It uses Netgen for active devices and explicit clamps.
* The top-first SPICE deck combines the mode 3 active core with parent
  resistance, Magic capacitance and winding models derived from sheet
  resistance, coupled capacitance and geometric inductance. A second check
  collapses parent resistors and compares ordered device pins to the schematic.
* This verifies a hierarchical model. Mutual EM coupling between separate
  masters, electric performance, and ramp or PVT checks need independent tests.
* Other component combinations can return **PARTIAL** with terminal evidence
  only. Missing terminal connectivity or a changed recognized device fails.

Inspect `metrics.drc_terminal_lvs` for the narrower RF acceptance check.
It requires clean Magic and KLayout DRC, the active core's device LVS
when present, verified child placements and physical pin windows, and
two independent conductor checks. Magic compares each unique winding's
terminal groups with its component definition. A second extraction of
the parent wires compares the connections at those windows with the
SPICE instance arguments. The saved assembly keeps all child geometry.
A short between windings, a swapped landing or an open parent trace
fails the check. The evidence is in `terminal_lvs.json`. Parent RC
extraction runs separately and has its own status in `assembly.json`.

#### SKY130A parent buses

Use `--wide-rf-bus` on a flat SKY130A generated-component assembly to test
wider metal on long M2 connections. This option increases the parent bus
pitch to 4 µm and the conductor width from 0.8 to 3 µm for spans of at
least 50 µm. The default remains unchanged. Check `metrics.wide_rf_bus`
for the affected nets, lengths and widths.

```sh
mg layout generate top.spice --pdk sky130A --components components.json --wide-rf-bus
```

The parent resistance model uses the new widths and Magic extracts
capacitance from the final parent masks. Compare gain at the same frequency,
bias and terminations before selecting a variant. Added capacitance and
wire length can shift the peak. Use a separate electromagnetic analysis
to assess coupling between windings.

#### GF180 antenna diode

A gate on a large Metal5 winding can violate `ANT.16`. A lower-metal jumper
does not help, because Metal5 is the last metal. MG reports
`TOP_METAL_ANTENNA` and does not change the circuit by itself.

Set `antenna_diodes=true` to let MG add the diode:

```sh
mg layout generate top.spice --pdk gf180mcuD --components components.json --antenna-diodes true
```

MG assembles the layout, reads the gate area and the metal area of each
violation, and sizes the smallest N+/substrate diode that meets the rule with
10% margin. It then adds the diode to the schematic and assembles again. The
option does nothing when there is any other DRC violation. Each diode is listed
in `metrics.antenna_diodes` and as an `ANTENNA_DIODE_ADDED` warning, and stays in
the written `<cell>.spice`. The diode loads the gate net, so check the signal
swing, loading, leakage and RF performance.

To choose the size yourself, characterize a clamp and include its manifest in
the flat component catalogue.

```sh
mg device characterize --args '{"pdk":"gf180mcuD","kind":"diode_n","name":"mg_ant_clamp","width_um":3,"length_um":3,"wait_s":300}'
```

Map `mg_ant_clamp` to the resulting `device.json`. In a **separate
schematic variant**, connect its substrate anode to VSS and its cathode
to the affected gate. For example, use `Xprot VSS gate_in mg_ant_clamp`.
MG verifies the diode with Netgen. The dimensions above are an example.
Check the signal swing, loading, leakage and RF performance before
accepting this circuit change.

The assembled schematic is a pre-layout model. Plain active designs continue
to report the normal DRC, LVS and PEX results.


## Placement limits

The Unified and Hybrid macro outline uses a width-to-height range of 0.5
through 2.0. Hybrid accepts `target_aspect_ratio` in that interval. Placement
compares folded rows and passive bank configurations by constrained area.
For a rigid placement that still falls outside the interval, the macro
reserves access space on the short axis. Inspect `metrics.outline.routed_nm`,
`final_nm` and `reserved_nm` separately. An internal RF core can be wider
because the assembly places winding rows around a shared routing channel.
The RF check measures the assembled top cell. These limits apply to generated
macro outlines and do not resize individual devices.
