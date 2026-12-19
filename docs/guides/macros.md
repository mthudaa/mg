# Guarded analog macros

GF180 macro generation extends the active DesignContext flow. Rings and physical
pins participate in every placement/trial-routing attempt; geometry is finalized
before DRC/LVS/PEX. The original DUT is archived separately from a generated
flattened macro reference. A missing ring-only supply (e.g. RC-filter VDD) becomes
an explicit macro port, never an implicit edit to the original DUT.

## Configuration

Use a repository-relative JSON file or inline JSON with `--macro-config` on
`layout generate` or `flow run`. The checked Python pipeline accepts the same
object as `macro_config=`. For example:

```json
{
  "schema": "mg.macro/1",
  "guardring": "dnwell",
  "supplies": {"power": "vdd", "ground": "vss"},
  "pins": {
    "in": {"direction": "input", "edge": "W", "order": 0},
    "out": {"direction": "output", "edge": "E", "layer": "met4"}
  }
}
```

Unspecified pins are placed automatically and deterministically. Names must
match actual subcircuit ports. Directions default to inout; supplies are explicit.
Pin constraints include edge N/E/S/W, order, edge offset, layer met3/met4/met5,
width/height, or an exact rect. Rectangles require a fixed `outline: [width,height]`.
Optional `groups` accept objects such as
`{"pins":["inp","inn"],"edge":"W","symmetric":true}`. Supply pins accept the
same `edge`, `offset` and `rect` fields: `"pins": {"vdd": {"edge": "W"}}` moves
the power band off its default north edge (ground defaults to south).
`"pin_grid": {"pitch": 2.0, "origin": 0.0}` snaps signal pins along their edge
to a pad grid measured from the macro's lower-left; supply bands and `rect`
pins are not snapped, and a pitch off the manufacturing grid is rejected.
Pin escapes and all routing stay inside the macro outline. Members remain consecutive;
symmetric groups mirror physical pin centers. Contradictory fixed constraints
fail. Automatic supply pins are wide horizontal top-metal bands for PDN access;
explicit dimensions and rectangles remain authoritative.
Coordinates are microns relative to the final macro lower-left (0,0). Illegal
fixed constraints fail rather than moving silently. Fixed rectangles must be
on the legal routing grid and do not combine with edge/offset/size fields.
Cell and port names must be safe non-keyword Verilog identifiers. The GF180
profile declares the nonfabrication PR boundary layer; the final GDS includes
that exact outline before verification. Qualified orientations are N, S, FN
and FS. Quarter-turn placement is rejected until its PDN geometry is qualified.

Ordinary mode uses inner P+ VSS and outer N+ VDD with a real Nwell. DNW mode
adds required substrate rings and uses device-aware NMOS DNW regions, preserving
substrate-dependent PNP/passive regions and existing body-bias ports. It is not
an assertion that every device sits beneath a continuous DNW. Read the emitted
isolation coverage. For circuits with no isolatable devices, report that fact.
All substrate rings share the macro VSS; separately biased substrate grounds
are unsupported. No N+ to P+ fallback or silent ordinary-mode downgrade is allowed.

For a two-terminal poly resistor omitting its physical substrate terminal, the
generated macro reference explicitly connects the bulk to common VSS and records
the correction, preserving the original DUT. Extracted-refinement testbenches
drive wrapper-only supplies at the PDK-declared voltage unless explicitly set.

The GF180 basis is DN.3 (outside substrate-connected P+ ring) and the Nwell
rules (Nwells within DNW share potential):
https://gf180mcu-pdk.readthedocs.io/en/latest/physical_verification/design_manual/drm_07_03.html
https://gf180mcu-pdk.readthedocs.io/en/latest/physical_verification/design_manual/drm_07_05.html

## Commands

```bash
scripts/mg doctor
scripts/mg netlist check tests/netlists/inverter.spice
scripts/mg layout generate tests/netlists/inverter.spice --macro-config '{"guardring":"ordinary"}'
scripts/mg layout view outputs/<run-directory>
```

Use `{"enabled":false}` only for pre-macro compatibility diagnostics/regression.
New modes are GF180-only; other PDKs retain their existing behavior. An unverified
run can write draft views but cannot report macro physical readiness. Disabling
view generation is incompatible with enabled macro generation.

## Deliverables and evidence

GDS, physical LEF, black-box Verilog, schematic and extracted SPICE, original DUT,
macro interface and versioned view manifest, pin geometry, file hashes, isolation
coverage, verification reports, LibreLane configuration and instantiation example
form the integration bundle. LEF obstructions come from final GDS routing metal
with legal pin openings. Pin names/shapes, bounds and directions must agree.
A Liberty abstract is uncharacterized: no invented timing arcs or capacitance.

Bundle validation, block physical verification, actual LibreLane integration and
post-layout specifications are distinct results. `all_pass` retains its previous
physical-check meaning; use the separate macro result too. Macro readiness is
not tapeout readiness. PEX specifications remain required for tapeout.

New manifests require explicit per-instance supply mappings when combining
blocks. Map local supplies to distinct top VDD nets if desired, with common VSS.
The integration generator emits PDN_MACRO_CONNECTIONS and legal non-overlapping
placements. Native GDS assembly does not prove PDN/routing closure.

LibreLane reference: https://librelane.readthedocs.io/en/stable/usage/using_macros.html

## Supply pins and the top-level PDN

How LibreLane 3.0.16 connects a macro (read from a real `GeneratePDN` database,
not assumed): the macro grid has one rule, `add_pdn_connect -layers "Metal4 Metal5"`.
A macro supply pin is contacted only where a Metal4 pin shape overlaps a Metal5
strap **of its own net**; everything else about the macro is left alone. For the
MG compositions the straps are Metal5 horizontal and Metal4 vertical, 1.6 um wide
at 1.7 um spacing, pitch 12 um, offset 6 um from the core origin, one strap per
net in the order *first VDD, ground, other VDDs* (3.3 um apart), spanning the core.
The core is the die minus 12 sites left/right and 4 rows top/bottom, snapped to
whole sites/rows (400 x 240 um die, 7-track library: 6.72, 15.68, 393.12, 223.44).

What is checked **before the flow starts** (`prepare_composition`, hence also
`scripts/qualify_macro_integration.py --composition`; `--manifest` runs refuse in the
same way before LibreLane, while `prepare_case` itself only records the prediction):
`mg.pdn_bridge`
predicts from the macro LEF pin shapes, the instance location and orientation
(N, S, FN, FS and the quarter turns W, E, FW, FE), and that grid whether every supply pin of every instance contacts
a same-net strap by at least 0.8 um in both directions. If one does not, nothing
is written and the error names the instance, the pin, its net and the nearest
same-net strap, e.g. `u1/vss (net vss): no vss Metal5 strap overlaps the Metal4 pin
by >= 0.8 um; nearest vss strap y[84.18,85.78] is 2.31 um away`, plus the nearest
reaching location, or the reason none exists.

Consequences that follow from the geometry:

* A **vertical** Metal4 column (`"vdd": {"edge": "W"}`) crosses every same-net
  strap and is reached at any y, in any orientation, if it is taller than a
  pitch. A **horizontal** band (the generator's default: VDD north, VSS south) is
  reached only where a same-net strap lies inside it, i.e. at one y phase per
  12 um. Several bands on one macro must agree on that phase simultaneously: the
  VDD band centre has to lie 3.3 um (mod 12) from the VSS band centre in the
  direction of its domain's strap. An upright macro whose bands are 80.9 um apart
  reaches `avdd_0` + `vss` only; rotating or mirroring it in y reaches
  `avdd_1` + `vss`. A band spacing that fits no domain directly (for example 90 um,
  6 um modulo the pitch) is **not** rejected when `macro_power_bridges` is on: the band
  that has no strap is tied to a same-net rail by a band bridge (see Edge bridges). Without
  the bridge stage such a placement still has no valid y and is refused.
* The two VDD domains are never joined: a pin only counts the straps of its own
  net, and neither the predictor nor the aligner accepts overlap with another net.
* `"placement": {"location": [x, y], "align_power": true}` moves y (for direct
  contact x never matters: the straps span the core) to the middle of the nearest
  feasible window, skips every y in the PDN-0179 danger zone below, and records
  `requested`/`aligned` in `composition.json`. With `macro_power_bridges` a pin the
  bridge stage will connect also counts as feasible, and x then matters (see below).
  `scripts/qualify_macro_integration.py` derives every inverter fixture location
  this way; there is no table of hand-tuned positions.
* The prediction (`power_reach` in `composition.json`, status PASS means *predicted*)
  is not a LibreLane result. The runner compares the core area it assumed with the
  floorplan's actual `design__core__bbox` (`power_prediction_check`; a mismatch is a
  FAIL) and the pinned flow's own `check_power_grid` counts remain authoritative.

Calibration: real `pdngen` + `check_power_grid` were run on the verified inverter
database for 484 y positions (0.1 um steps, all four orientations) and for aligned
positions from several requested starts. The model never predicted a connection the
tool did not make; it is deliberately more conservative at the rim (the tool connects
from roughly 0.3 um of overlap, the model asks for 0.8 um).
`tests/test_macro_pdn_calibration.py` keeps that evidence.

Orientations. LibreLane's `MACROS` names are accepted in full: N, S, FN, FS and the quarter
turns W (OpenDB R90), E (R270), FW (MXR90), FE (MYR90). The transforms were read from OpenDB
placed pin geometry of the inverter macro (`tests/test_pdn_orientations.py`): with width W and
height H, W maps (x, y) to (H - y, x), E to (y, W - x), FW to (y, x) and FE to
(H - y, W - x); the placed bounding box of a quarter turn is H x W, `location` is its lower-left
(OpenDB `setLocation` after `setOrient`). `integrate._macro_placements` (and so
`write_librelane_config`) takes the same eight orientations for every macro schema and swaps
the footprint of quarter turns for the overlap and die checks
(`tests/test_pdn_integrate_orientations.py`). After the flow the runner compares each
macro's location and orientation in the final DEF with the configuration
(`macro_placement_check`, a mismatch fails the case).

Supply pin layers. A supply pin is contacted directly on **Metal4**. A pin whose only shapes are on
**Metal3** is tied up with `macro_power_bridges`: a 2 um Metal4 extension that overlaps the pin by
2 um, a 2 x 2 array of the technology Via3 (0.65 um pitch) in the overlap, and the usual Via4 to a
same-net Metal5 rail (`option['stack'] == 'Metal3'`, `via3_um`). A supply pin on Metal5 or any
other layer is `unreachable` with an `unsupported supply pin layer` error; there is no
Metal5-to-Metal5 bridge.

Macro Metal5 shapes. pdngen trims the stdcell Metal5 straps where a macro Metal5 pin or
obstruction, grown by the halo, overlaps them (as it does for Metal4). `pdn_bridge.supply_straps`
models exactly that, shape by shape, so direct contact, rails and bridges of a macro with Metal5
signal pins or MIM plates are predicted from the trimmed straps (no more `unmodelled` pins; the key
stays in `composition.json` for compatibility and is empty). Calibration: 306 real pdngen +
`check_power_grid` probes (N and FS, y over 38 um, two domains) with a macro Metal5 obstruction over the
VDD column's middle: the model never claimed a connection that `check_power_grid` denied (0 unsound), and
the Metal5 signal-pin macro (`m5_obs`) passes the whole native flow.

One more hard failure the model refuses instead of predicting: a Metal4 supply pin that overlaps a Metal5
obstruction of its own macro. pdngen then aborts `GeneratePDN` with `[PDN-0006] vss on Metal4 is blocked by
obstructions on Metal5` (310 of 310 probes with a Metal5 obstruction over the middle of a 46 um VSS band, leaving 9 to
15 um at its ends, 2 um and 1 um too; the VDD column case above was connected normally at all 306 positions). The
overlap rule is therefore conservative (it also refuses a column under a Metal5 shape, which pdngen accepted)
and the pin is reported `unreachable` with the PDN-0006 reason, with or without `macro_power_bridges` (the bridge
stage only runs after `GeneratePDN`).

Still rejected or not guaranteed:

* Supply pins on Metal5 (or any layer other than Metal4/Metal3).
* A standard-cell library whose site size is not tabulated needs an explicit
  `core_area` in the composition (also passed to LibreLane as `CORE_AREA`); without
  it preparation refuses to guess.
* `PDN` parameters other than the ones in the composition `pdn` key (strap pitch, offset, width,
  spacing and halo of the Metal4/Metal5 grid; see the channel section) are not modelled.

## PDN channel repair (PDN-0179)

Mechanism, read from `pdngen` with `set_debug_level PDN Channel 3` on the pinned image (OpenROAD 2026-02-17). pdngen cuts the Metal4
straps of the stdcell grid around each macro (the macro halo, a per-shape spacing, and the PDN fence below). Between that obstruction and a core
edge a *channel* remains in which some supply nets' Metal4 stubs have no Metal5 strap of their own net to contact. pdngen then tries to add a
Metal5 strap group for those nets inside the channel (nominal width and spacing, then spacing 0.46 um, width 0.8 um, width 0.44 um) next to the
Metal5 straps that already cross it. When it cannot it prints `[WARNING PDN-0178] Remaining channel ... for nets: ...` and
`[ERROR PDN-0179] Unable to repair all channels.`, which aborts `OpenROAD.GeneratePDN` late, after floorplan, placement and tap insertion.
Which nets need a repair strap changes with the strap phase, so the outcome is **not monotonic in the gap**.

Every macro is fenced with a Metal4 PDN obstruction (`PDN_OBSTRUCTIONS`, `pdn_bridge.macro_obstructions`: the placed bounding box grown by
halo + 0.6 um, see the partial Via4 hazard below), so the channel is the sliver between the *fence* and the core edge, and the rule is stated
on that fence gap. `prepare_composition` refuses, before any file is written:

* a macro Metal4 shape outside the core, and
* any macro whose fence is closer than the **clearance** to a core edge: `n x width + (n-1) x spacing` of the nominal strap group (the larger of
  the horizontal and vertical straps) `+ halo / 2 + 0.5 um`, **9.2 um** for the default 3-net 1.6/1.7 um PDN. There is no free window: with the
  fence in place even flush macros fail on some edges. In Metal4-gap terms that is roughly 12 to 15 um from each core edge (the fence adds
  1.6 um and the bbox-to-Metal4 distance of the macro).

Measured on the fenced flow (native `pdngen` + `check_power_grid` on the pinned image, probe harness and raw jsonl under
`~/mg/final-round/W4-pdn/`, windows kept in `tests/test_pdn_channel_configs.py`; no predicted-safe fence gap failed):

| configuration | probes | failing fence gaps (um) |
| :--- | ---: | :--- |
| 400 x 240, pitch 12 / offset 6, 1.6/1.7 straps, halo 1 | 2,544 | -2.7 .. 5.9 (top edge up to 5.9, left edge from below 0 to 2.1, bottom 0.0 .. 0.4, right never) |
| 346.64 x 325.36 (TinyTapeout-like 1x2 tile), same PDN | 1,696 | -1.6 .. 1.3 |
| 600 x 420, pitch 16 / offset 5, same widths | 1,696 | -1.6 .. 1.4 |

The clearance keeps at least 3.3 um above the worst failure of every configuration. The strap pitch, offset and die do not move the bound (they
move *where inside* the failing range the failures sit). Limits, stated plainly: the exact fit rule inside pdngen is unknown; the bound was
calibrated for 1.6/1.7 um straps and a 1 um halo only (a 2 um / 2 um strap group was swept too, but those probes fail at every gap because the
probe moves a macro in a database whose rows were cut for another position, so its Metal1 rails sit under the fence, and the data are not used);
`alt_pitch` (2.0/2.0 straps, halo 1.5) is covered by its native run only; the probes themselves use that stale-row database, so a real flow may
differ at the margin; the channel between two *macros'* fences is not modelled (the regression keeps macros 40 um or more apart).
The unfenced previous-round calibration (601 failures in 11,068 positions, Metal4 gaps 1.0 .. 7.3 um) is superseded.

A refusal is a `ChannelRepairError` (a `PowerReachError`) naming the instance, the Metal4 shape, the edge, both gaps and the nearest safe
location, and `placement.align_power` never returns a location in the zone:

    u1: Metal4 shape [229.405, 27.28, 276.015, 98.1] is 16.100 um from the core bottom edge, its PDN fence 12.300 um (allowed: fence gap >= 9.2 um); nearest safe location [...]

Consequence for auto-placement: macros without an explicit `placement.location` start 20 um from the origin, which puts them inside the zone;
give such macros a location.

## Edge bridges (`macro_power_bridges`)

With `macro_power_bridges` the flow runs `GeneratePDN`, then a checked stage (the copied
`edge_bridge.py`) that extends a macro supply column to a same-net Metal5 rail in the macro's
edge band, then resumes. The stage and the prediction share one selection rule
(`pdn_bridge.bridge_options`):

* a pin that a same-net Metal5 strap already overlaps by 0.8 um in both directions is
  left alone (`direct`);
* otherwise a Metal4 pin shape taller than `min_column_um` (default 100 um) that starts or
  ends within `edge_um` (default 25 um) of the macro bottom or top is extended to the nearest
  same-net rail between the macro edge and the column (`bridged`); a rail below a column
  serves N/FN, a rail above it S/FS (the supply end faces the other side); quarter turns
  place the same rule on the rotated pin rectangles and the swapped bounding box;
* a **band** (a pin shape wider than twice its thickness, at least `min_column_um` long and 2 um
  thick or more) that lies within `edge_um` of the macro bottom or top is tied to a same-net
  Metal5 rail beyond it (below for the bottom edge, above for the top edge) by a 2 um wide vertical
  Metal4 stub that starts 1 um inside the band. The stub is tried at up to 24 positions along the band
  (1 um apart, from its middle outwards) and the first one that satisfies the keep-outs below is used.
  So **any band spacing is supported** as long as each band without direct contact has a same-net rail
  within `edge_um` beyond it and one stub position that touches no other-net Metal4. What is still
  impossible (and still refused, with the reason per band): a band thinner than 2 um (the native Via4 does
  not fit), a band more than `edge_um` from both macro edges (a stub would cross the macro interior), no
  same-net rail in the window (the core edge or a macro obstruction is in the way) and every stub position
  within 0.5 um of another net's Metal4 (PDN strap, macro pin or obstruction);
* a **Metal3** supply pin (columns and bands alike) takes the same extension, overlapping the pin by
  2 um, plus a 2 x 2 array of technology Via3 cuts in the overlap (see Supply pin layers);
* the extension must keep 0.5 um from every other net's Metal4 (PDN straps that survive the
  macro obstruction, other macro supply pins and, new, every other macro Metal4 shape: signal pins and
  obstructions), and its Via4 must not sit on the Via4 of a
  same-net PDN strap crossing the same rail (a native run with the two on top of each other
  was DRC clean in both engines but gave Magic/KLayout XOR differences);
* a pin that is neither is `unreachable`.

Set `"power_bridge": {"min_column_um": 6, "edge_um": 25}` in the composition (only with
`macro_power_bridges`) to bridge shorter columns; `edge_bridge.json` carries the same options
into the container. Before any file is written `prepare_composition` runs the same rule
and raises a `PowerReachError` for every `unreachable` pin, with the reason (no tall
column, no rail in the edge window, extension would touch a named net's Metal4, via
stack). It records the three groups in `composition.json` under `power_reach`:
`direct`, `bridged` (rail, extension rectangle and via position of each bridge) and
`unreachable` (empty when preparation succeeded), plus `unmodelled`. Because the bridge also
has to avoid other nets' Metal4, x matters here: derive both coordinates
(`scripts/qualify_macro_integration.py` does for the `bridge` cases).

Fence consequence (PDN-0233): since no strap survives inside a macro, a macro none of whose supply pins touches a same-net
Metal5 strap (not even by 0.165 um, the smallest overlap that kept pdngen's macro grid non-empty natively) has an empty macro grid and
pdngen stops in `GeneratePDN` with `[PDN-0233] Failed to generate full power grid` before the bridge stage runs. The prediction reports
every pin of such a macro `unreachable` with that reason; at least one pin per macro must touch a strap (the native `band_far` case
failed this way once before the aligner knew the rule).

The in-container stage still reads the real database (surviving straps, vias, macro
pins), so it can only agree with the prediction or be stricter; it re-checks
`check_power_grid` on every supply net on the bridged database, and the final GDS still
needs DRC and LVS (the `bridge` and `bridge_t` regression cases do that natively).

## Native regression cases for the PDN model

`scripts/qualify_macro_integration.py --inverter-regression [--inverter-cases NAME ...]` generates
fresh macros and runs every case through the pinned LibreLane flow (placement, PDN, edge bridge where
configured, routing, stream-out, LVS, Magic and KLayout DRC, XOR); a case is PASS only when the power-grid
violation counts, LVS errors, route/Magic DRC counts and XOR differences are all 0, both DRC engines are clean on the
final GDS, the macro locations/orientations in the final DEF equal the configuration and the GDS stays inside
its die. Cases (`INVERTER_CASES` plus `INVERTER_EXTRA_CASES`):

| case | what it exercises |
| :--- | :--- |
| normal, transformed, bands | N/N, S/FS, FN/S with vertical supply columns and horizontal bands |
| bridge, bridge_t | 8 um VDD column bridged to a same-net rail at the bottom (N/FN) or top (S/FS) |
| quarter, quarter_f | W/E and FW/FE macros (supply columns become bands, bands become columns) |
| quarter_bridge | W/FE macros with the short VDD column: rotated, it is an 8 um band tied to a rail by a stub |
| band_far | band macro 9.1 um taller (90 um spacing, 6 um modulo the pitch): one band per instance is band-bridged |
| m3_short | the short VDD column on Metal3: Via3 stack + Via4 bridge |
| m5_obs | the `in` signal pin on Metal5: macro Metal5 shapes trim the straps |
| alt_die | 346.64 x 325.36 um die (TinyTapeout-like 1x2 tile outline) |
| alt_pitch | 520 x 300 um die, `pdn` pitch 16, offset 5, 2.0/2.0 um straps, halo 1.5 |

Partial Via4 hazard and the macro fence. pdngen emits two partial Via4 arrays (cut rows 20 nm apart) where a vertical
Metal4 strap piece ends 0.33 .. 0.36 um inside a same-net Metal5 strap and the end lies inside its macro grid (instance
bbox + halo). Magic merges the pair, KLayout keeps both rows: both DRC engines are clean, but
`design__xor_difference__count` is 6 (slivers on layer 41/0). It is not specific to quarter turns: unfenced, the upright N
orientation had it at 45 of 594 positions, W at 27 of 250, and the quarter-turn x scans at 16/20, 8/12 and 16/20. The end
position cannot be predicted (pdngen cuts each macro Metal4 shape by the halo plus a per-shape spacing of 0.235 .. 0.68 um
and lets strap pieces live in the gaps between the macro's own shapes), so MG removes the cause: `prepare_composition` writes
`PDN_OBSTRUCTIONS` with one Metal4 rectangle per macro (`pdn_bridge.macro_obstructions`: the placed bounding box grown by halo + 0.6 um).
No strap piece survives inside a macro, the pieces end 0.24 .. 0.28 um beyond the fence, and none of 1,002 fenced real-pdngen positions
(N, W, E, FW, FE, including every earlier hazardous x and y) produced the pair, although 258 strap ends with an overlap in the hazard window
occurred at the fence (`tests/test_pdn_via_hazards.py`). The runner still records `pdn_via_hazard` (`overlapping_via_hazards` on the routed DEF)
as an independent check. The fence also removes the macro's interior Metal4 straps, so the bridge prediction's other-net Metal4 obstacles
are the straps outside the fence.

## Development and qualification

Huda owns wells/rings/power, placement, pin access and routing; Ahmad owns
connectivity, DRC/LVS/PEX and extracted body/substrate evidence; Jabir owns schema,
agent APIs, orchestration, manifests and agent documentation. Export/integration
changes require joint review because they translate physical geometry to views.

Run focused configuration/geometry tests, then all ten current GF180 references
in both modes, manual/mixed pins on inverter and OTA, extracted simulations and a
two-macro LibreLane test. Check common VSS, separated VDD, pin transforms, PDN
connectivity, routed stream-out DRC/LVS. Missing tools are NOT AVAILABLE/NOT RUN.
All physical and integration qualification must pass before releasing the feature.
Keep execution logs under ignored outputs/ or .ai-memory/logs/.

Reproduce qualification with the project interpreter and fresh output directories:

```bash
.venv/bin/python scripts/qualify_macros.py --guardring both --out outputs/qualification-new
.venv/bin/python scripts/qualify_macro_pins.py --baseline outputs/qualification-new --out outputs/pin-qualification-new
.venv/bin/python scripts/qualify_macro_integration.py --manifest outputs/qualification-new/inverter/ordinary/inverter.views.json --outdir outputs/integration-new
```

The integration runner pins LibreLane 3.0.17 by OCI digest (moved from 3.0.16 on
2026-12-06; the measured results in this guide were produced on 3.0.16 and are
pending re-qualification on 3.0.17), mounts the repository
and PDK read-only, and permits writes only to its output subtree. On SELinux
hosts it disables the container label rather than relabeling source files.
Actual integration results remain separate from generated configurations.

## Audited Magic compatibility

Some installed GF180 Magic revisions classify native PNP base wells as `nbase`
but omit that type from the missing-Nwell expression. MG recognizes only the
exact known expression and creates a per-run technology copy adding `nbase`.
The missing-well rule stays enabled and the installed PDK remains unchanged.
Tests exercise both a valid PNP and a deliberately missing well.

Native PNP extraction is translated from Magic's E/B/C terminal interface to
the installed models' C/B/E interface only when both declarations match the
known adapter. Raw extracted decks, exact transformations, technology copies,
and full hashes are retained as verification-support artifacts. This is a
format translation, not emitter/collector permutation to force LVS.


## GF180 stream-out precision

The pinned integration runner routes normally, then represents SPECIAL power-pin
DEF rectangles using absolute integer DEF coordinates before stream-out. This
preserves exact global geometry while avoiding separate rounding of half-grid
relative origins by Magic and KLayout. It records source/output hashes and a
semantic geometry hash, resumes both stream-outs, and retains XOR, DRC, LVS and
power-grid checks. No fabrication layer is excluded from comparison, and no
installed PDK is changed. Macro GDS replaces empty LEF placeholder cells through
`KLAYOUT_CONFLICT_RESOLUTION=OverwriteCell` in the generated configuration.

Run the integration script with `--orientations S FS` to qualify one 180-degree
rotated macro and one mirrored macro. Quarter-turn orientations remain rejected.

## sky130A macros

On `--pdk sky130A`, `ordinary` guard rings are qualified. `dnwell` is refused
with a clear error and is never downgraded. The boundary layer is 235/4. The
generated views (LEF with physical layer names, Verilog, Liberty, configuration
and manifests) are validated. 24 of 24 designs pass as macros and through a
LibreLane 3.0.16 integration, including the direct `sky130A_mr.drc` deck and
transistor-level LVS. That qualification run uses a standalone runner.
`mg macro harden` runs on both PDKs, and analog timing is NOT RUN. The PDN tuning scripts
(`qualify_macro_integration.py`, `macro_access.py`, `composite_bundle.py`,
`integrate.py`) remain GF180-only. The 13 inverter integration cases run on
both PDKs with `scripts/qualify_macro_integration.py --inverter-regression --pdk sky130A`;
see [integration cases](sky130.md#integration-cases). Details are in the
[sky130A guide](sky130.md).

## Harden and integrate on both PDKs

`mg macro harden` runs on `sky130A` and `gf180mcuD`. The PDK comes from the
composition. Recorded streamed and bind runs for sky130A are in
`outputs/sky130-port/harden-integrate/`. Each run returned rc=0.

`scripts/integrate_modules.py` takes `--pdk {gf180mcuD,sky130A}`:

* **Wrapper mode** (default). Places three analog blocks in a chip wrapper GDS.
  On sky130A, first generate the macros with `--prepare-blocks`. Each one
  must pass its sign-off legs and macro validation. The block configs are in
  `examples/wrapper/sky130A/blocks/` (`ota_5t_sky130`, `strongarm_sky130`,
  `vref_bgr_sky130`).
* **LibreLane mode** (`--librelane`). Builds an `mg.composition/1` from the
  macros and runs the same qualification flow as `macro harden`, with hierarchical
  LVS. Both PDKs pass this flow. Without `--run`, the command only writes the
  configs. With `--run`, it uses a native `librelane` binary if one is on the
  path. Otherwise it uses the pinned LibreLane 3.0.17 image.

```bash
python3 scripts/integrate_modules.py --pdk sky130A --prepare-blocks
python3 scripts/integrate_modules.py --pdk sky130A
python3 scripts/integrate_modules.py --librelane --pdk sky130A --search <macro dir>
python3 scripts/integrate_modules.py --librelane --run --pdk sky130A --search <macro dir>
```

Wrapper mode does not route the child pins and does not claim an LVS-clean
wrapper. A LibreLane PASS is a macro-integration result, not a tapeout claim.

## Fixed geometry

A fixed-geometry manifest (`mg.fixed/1`) keeps template pins and project
stripes exactly as drawn. It is accepted by `layout generate`, `flow run` and
`macro harden`. The manifest format, the sky130A examples and the TinyTapeout
power-pin rule are in the [sky130A guide](sky130.md#fixed-template-pins-and-project-stripes).

For macros:

* Shapes are kept exactly. Any move, resize or extra metal on a fixed shape
  is `FIXED_GEOMETRY_CHANGED` (FAIL).
* `macro harden` refuses net-carrying supply shapes. Its PDN is not planned by
  MG, so the net connection cannot be verified there. It compares the flow's
  final GDS after the run. A PDN setting change that moves a stripe fails this
  comparison. It is not corrected.
* `layout generate` and `flow run` join net-carrying stripes to their rail and
  verify the joined polygon.
