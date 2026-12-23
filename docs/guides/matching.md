# Analog matching in the layout engine

The placer lays a circuit out the way an analog layout engineer draws it:
find the circuit's symmetry, put matched devices next to each other across
one axis, give them the same surroundings, and keep them in the same well.
This guide says what it does, how to steer it, and what it does not do yet.

Everything here applies to the default flow (`spice_to_gds_with_checks`,
`scripts/mg layout generate`, `scripts/mg flow run`). It is skipped when
placement **hints** are given: hints mean the agent has taken the floorplan
over, and nothing is derived behind its back.

## What the placer does

### 1. It finds the symmetry of the circuit

`mg.matching.symmetry` starts from the differential and cross-coupled pairs
the netlist parser detects. Each one fixes a mapping between nets
(`inp <-> inn`, `outp <-> outn`, `tail <-> tail`). The mapping is then
propagated: a device is the mirror image of another when they are the same
device and their terminals sit on nets that are images of each other.

This finds partners no structural detector sees. In a StrongArm latch the
precharge switches share neither a tail nor a diode, yet each is the image of
one other under `outp <-> outn`.

Nothing is guessed. A device is paired only when exactly one partner fits and
the fit is mutual; an ambiguous or contradictory case is left unpaired and
logged. Devices both halves share (a tail source) are marked as on the axis.

### 2. It lays the circuit out about one vertical axis

Devices keep their row by role (PMOS above, NMOS below, rail devices nearest
their rail). Inside that:

| What | Where it goes |
|---|---|
| Matching-critical pair: differential pair, cross-coupled pair, 1:1 mirror | A band of its own, the two devices adjacent across the axis |
| Symmetric but not matching-critical: precharge and reset switches | Mirrored on the flanks of the band they are wired to |
| Shared device: tail source | Centred on the axis, in its own band next to its supply |
| Everything else | Its usual cluster, on whichever flank costs less wire |

Two critical pairs are never nested in one band. Nesting would put the outer
pair a whole device apart, which costs the matching the pair exists for.

Matched devices keep the **same orientation**. Mirroring one of them would
make the current flow in opposite directions in the two devices.

A netlist with no differential or cross-coupled pair (an inverter, a ring
oscillator, a mirror-only reference) has no axis, and is placed exactly as
before.

#### When the outline is too tall

A row per pair and per shared device can make a tall, narrow layout. The rows
above are therefore the first candidate, `one-axis`, and `mg.row_packing` adds
wider ones by merging rows of one device type:

* two pairs stand side by side. Each keeps its spacing and its own axis, so
  the circuit no longer has one common axis;
* a shared or unpaired device moves to the flank of a pair.

The rules above are not negotiable: no candidate separates a matched pair,
nests one pair in another, turns a matched device, puts NMOS above PMOS or
reduces a well spacing. Every candidate gets a score, lower is better:

| Term | Value | Weight | Why this weight |
|---|---|---|---|
| `wirelength` | weighted HPWL / that of `one-axis` | `w_row_wirelength` 1.0 | The quantity the placer always minimized. It sets the unit. |
| `area` | outline area / that of `one-axis` | `w_row_area` 0.5 | Wire adds parasitics to every net, empty area does not: 2% area is worth 1% wire. |
| `aspect` | \|ln(ratio / nearest limit)\| outside `row_aspect`, else 0 | `w_row_aspect` 2.0 | The default contribution is zero. Setting a range enables this preference. |
| `axis` | mean distance of the shared devices from the axis of their pairs / half the core width | `w_row_axis` 0.25 | A tail source at the edge costs as much as 25% more wire, so a small area gain alone does not move it. |

The outline is the finished one, macro frame included (22.2 um on each side for
the default GF180 frame, more with a wide supply ring). Without a frame it is the
core: the two supply rails outside it are not counted, as in `size_um`.

By default, width divided by height has no effect on the score. The
`one-axis` plan stays unless another candidate scores at least
`row_packing_margin` (10%) lower. Set `row_aspect` explicitly to give
a preferred range and waive the margin outside that range. At most
`row_max_candidates` (24) are tried, best first, without random numbers.

Merged rows are a proposal. The run is repeated with `one-axis` when they do not
route, do not fit the frame and its pins, or fail DRC, LVS, the connectivity
check, the macro checks or the pair balance of the `professional` profile.
`metrics.row_packing` then names the `withdrawn` candidate and the reason. If
the layout had reached sign-off, `rejected_rows/` keeps its GDS, DRC reports and
`verification.json`.

Some runs use `one-axis` from the start:

* placement hints, `layout optimize` and the unified deep n-well;
* a macro `outline`, a pin with an `offset`, or `fixed_geometry`, because the
  caller counts on an outline that wider rows may not fit.

`layout edit` stores the rows it was made on, and a replay builds the same ones
whatever the frame is. MG does not replace them: if they fail, the run fails.

`layout plan` and `layout edit` assume the frame that `layout generate` uses by
default. They do not know the profile, so preview a SKY130A `professional` run
with `--macro-config '{"guardring":"ordinary"}'`.

Pairs side by side no longer share an axis with the rest of the circuit. Compare
the offset of the extracted netlist with that of `row_packing: false` when it
matters (see [Measuring offset](#measuring-offset)).

Not every outline can be brought inside the target. One row of mirrors has
nothing to merge, and an inverter or a single long resistor has one device per
row.

### 3. A matched pair shares one isolation island

In the default macro mode every NMOS is isolated by a deep n-well. Built one
device at a time that gives each device its own island: on gf180mcuD a
W = 2 µm transistor becomes a 16 × 18 µm island, and the two halves of an
input pair end up about 12 µm apart, each inside its own ring.

`mg.isolation` draws **one** island for a matching-critical NMOS pair: one
p-well, one deep n-well, one substrate ring, both devices inside at the
ordinary device spacing. The frame uses the same rule lookups gLayout uses
for a single isolated device, and `tests/test_isolation.py` checks that a
frame around one device reproduces gLayout's geometry exactly.

A pair shares an island only when both devices are on the **same bulk net**.
One p-well is one electrical node, so a body-biased pair (as in
`tests/netlists/ota_bb.spice`) keeps separate islands, and the log says why.

### 4. A multi-finger matched pair is drawn as one unit array

When the two devices of a matched group have several fingers, the placer
draws them as **one row of identical single-finger unit transistors**,
interleaved in the pattern that leaves the least gradient mismatch, inside
one well and one tie ring (`mg.matching.layout`):

| Fingers (A : B) | Row drawn |
|---|---|
| 2 : 2 | `A B B A` |
| 4 : 4 | `A B B A B A A B` (cancels linear *and* quadratic gradients) |
| 2 : 4 | `B A B B A B` |
| 1 : 2 | `B A B` |
| 8 : 8 | `A B B A B A A B B A A B A B B A` |

Each device gets its own source, drain and gate strap across the whole row,
and every unit is extended to the outermost strap so all units carry the same
wiring. An isolated NMOS array sits in one isolation island, as in step 3.

A group is drawn as an array only when:

- it has exactly two devices that the floorplan places side by side (a
  matching-critical pair, or a two-device mirror);
- they differ in nothing but unit count: same type, model, channel length,
  **finger width** and **bulk net**;
- a single-row common-centroid pattern exists. Two single-finger devices
  have none, and neither do two odd counts (3 : 3) — those stay two devices,
  and the log says why;
- the row is at most `max_array_units` long (48 by default).

### 5. Matched devices have dummy gates

Every device of a differential pair or current mirror gets a dummy gate at
each end, so its outer fingers etch like inner ones; a unit array gets one at
each end of the row. gLayout draws a dummy as a transistor with all four
terminals on the bulk. (`matched_dummies`, on by default.)

For a schematic without dummies (for example a user's own file given to
`verify lvs`), LVS filters them — narrowly (`dummy_mode: "filtered"`):

- only MOS instances whose **four terminals are on one net** are removed;
- the same filter is applied to the schematic;
- the placer records how many dummies it drew, and LVS **fails** if the
  number filtered from the layout is different.

The filter cannot turn a mismatch into a match. It only removes devices, so a
real device shorted by a routing error disappears from the layout side and is
then missing against the schematic.

#### Dummies in the schematic netlist

`layout generate` lists the dummies it drew in the schematic `<cell>.spice`,
under a comment header and before `.ends`, one line per dummy gate:

```spice
XDUMMY_M1_0 vss vss vss vss nfet_03v3 L=1u W=2u nf=1
```

Each dummy has drain = gate = source = bulk on the parent's bulk net. `W` is
the parent's per-finger width and `nf=1`. The writer is
`mg.spice_parser.add_layout_dummies`. The user's original netlist and
`<cell>.dut.spice` are not modified.

LVS then compares dummies as devices (`dummy_mode: "explicit"`,
`dummies_compared: N`), so a missing or mis-tied dummy fails LVS. The
`layout.generate` envelope carries the count as metric `schematic_dummies`;
the placement context lists each one in `metrics["dummy_instances"]` as
`{name, for, model, w, l, net}`.

## Switches

All are `PlacementConfig` options. From the tool surface pass them with
`--placement`:

```bash
scripts/mg layout generate --design ota1 --placement '{"matched_dummies": false}'
```

| Option | Default | Effect |
|---|---|---|
| `symmetric_floorplan` | `true` | Lay out about an axis when the netlist has a symmetric pair. `false` gives the row floorplan. |
| `row_packing` | `true` | Merge rows when the outline is too tall. `false` always gives a row per pair and per group of shared devices. |
| `row_aspect` | `null` | Optional width/height preference for scoring. |
| `row_packing_margin` | `0.1` | How much lower another score must be to replace rows that are already inside `row_aspect`. |
| `row_max_candidates` | `24` | Candidates tried, the first included. `w_row_*` set the weights above. |
| `shared_islands` | `true` | One isolation island per matching-critical NMOS pair. Needs `symmetric_floorplan`. |
| `matched_arrays` | `true` | Draw a multi-finger two-device matched group as one unit array. |
| `max_array_units` | `48` | Longest row that is drawn; a longer group stays two devices. |
| `matched_dummies` | `true` | Dummy gates on matched MOS devices and arrays, filtered and counted by LVS. Costs 12–21% area on most designs. |

With `row_packing` set to `false` the layout is what the placer produced
before rows were scored. With all of `symmetric_floorplan`, `matched_arrays`
and `matched_dummies` set to `false` it is byte-for-byte what the placer produced before
any of this existed.

## What is reported

The layout result's metrics carry what was *measured* on the placed layout,
not what was planned:

| Metric | Meaning |
|---|---|
| `floorplan`, `floorplan_bands` | `symmetric` or `rows`, and the bands top to bottom; `\|\|` separates pairs with their own axes |
| `row_packing` | every candidate with its size, terms and score, the one selected and the reason |
| `symmetry_local_axes` | the axis of each pair and shared device, when they differ |
| `symmetry_plan` | pairs, axis devices, net images and any notes |
| `symmetry_axis_offset_max_um` | worst distance of a pair's midpoint from its axis |
| `symmetry_dy_max_um` | worst vertical misalignment inside a pair |
| `symmetry_pair_gap_um` | edge-to-edge gap of every pair |
| `matched_pair_gap_max_um` | the largest such gap among matching-critical pairs |
| `shared_islands` | which pairs and arrays share an island |
| `matched_arrays` | every array drawn: members, pattern, row, unit pitch, residual centroid and second-moment error |
| `matching_report` | every matching-critical pair: how it was drawn and its centroid distance |
| `dummy_devices`, `dummy_fingers_expected` | which devices have dummies, and how many LVS must find |

| `capacitance_balance` | for every mirror net pair that keeps its name through extraction: total extracted capacitance on each net, the difference, and the third net that couples most unequally to the two |

The same information is written beside the layout as `<cell>.matching.md`
and `<cell>.matching.json`, and the full-auto design report embeds it under
"Physical Design and Verification".

### Read the capacitance balance

Placement is symmetric; **routing is not constrained to be**. The router
routes each net on its own, so the wire to one output can run beside the
clock while the wire to the other does not. DRC and LVS cannot see that, and
a clocked comparator turns it directly into input offset.

`mg.matching.balance` reads the extracted netlist and reports it:

```text
| Mirror nets | Total C (fF) | Difference | Most unequal coupling |
| outn / outp | 13.04 / 13.02 | +0.2% | clk: 1.00 vs 0.24 fF |
```

On the reference StrongArm latch that 0.76 fF difference in clock coupling
goes with a −28 mV systematic offset on the extracted netlist, against
σ = 5.9 mV of random mismatch. Check this table before trusting a layout of
any clocked or high-impedance circuit, and measure the offset (next section)
when it is not balanced.

## Measuring offset

`mg.matching.offset` measures the input offset of a netlist, schematic or
extracted, and `mg.matching.report.add_offsets` adds the result to the
matching report:

```python
from mg.matching.offset import ota_offset, comparator_offset
from mg.matching.report import add_offsets

post = ota_offset(open("ota_5t/ota_5t.pex.spice").read(), out="out", inp="inp",
                  inn="inn", bias={"vb": 1.0}, runs=200, workdir="ota_5t/offset_post")
add_offsets("ota_5t", "ota_5t", {"post-layout, extracted": post})
```

| Function | For | Method |
|---|---|---|
| `ota_offset` | a single-ended amplifier | unity-gain feedback, DC operating point; the inverting input is found, not assumed from pin names |
| `comparator_offset` | a clocked comparator | one slow input ramp while the clock runs; the offset is where the decision flips |

Each returns the **systematic** offset (no random mismatch) and, with
`runs > 0`, **Monte Carlo** statistics. Run `i` uses `.option seed = seed0 + i`,
so every sample can be reproduced.

**A Monte Carlo run cannot see a gradient.** The PDK's mismatch model depends
on device area only, and extraction does not record position, so it gives the
same spread for a common-centroid array as for two devices side by side. The
gradient columns of the matching report come from the drawn positions under a
test gradient; they rank arrangements and are not a prediction in volts.

## Patterns and scoring

`mg.matching.patterns` generates unit-cell assignments (interdigitated,
1-D and 2-D common centroid, and a searched `balanced_1d` row) and
`mg.matching.scoring` scores them against a linear and a quadratic gradient.
Both are pure Python:

```python
from mg.matching import rank_patterns
for s in rank_patterns({"A": 4, "B": 4}):
    print(s.name, s.grid, s.total)
# balanced_1d  A B B A B A A B   0.0   <- cancels linear and quadratic
```

## Routing and array options

The professional profile uses inferred net pairs to attempt mirrored routes.
Fallback routes remain visible in the report. Check via count and relative
length independently of the mirrored flag. See [qualification](professional.md).

For GF180, request two rows with `--placement '{"array_rows":2}'`.
Review the emitted pattern and centroid before accepting the layout.
One row remains the default.

## Limitations

- **Units are single fingers.** Each unit has its own diffusion, so an array
  is wider than the same device drawn with shared source/drain diffusion.
- **Multi-output mirrors.** The single-row planner can group three or more
  branches with a shared source, body, model, length and unit width.
  Each branch needs at least two units. The row must admit a symmetric
  sequence and remain within the configured unit limit. Explicit floorplans
  and independent symmetry pairs retain precedence. The SKY130 two-stage
  OTA regression checks the 2:2:4 ratio from the drain connections in GDS.
- **Single-finger PMOS pairs keep one n-well each**, 1.5 µm apart. (A
  multi-finger PMOS pair is an array and has one well.)
- **Devices on different bulk nets** cannot share a well, so a body-biased
  pair is neither merged into one island nor drawn as an array.
- **sky130A** common-centroid arrays work for two MOS devices side by side
  with the same type, model, L, finger W and bulk, when a pattern exists (not
  1:1 with `nf=1`, and not odd:odd), up to 48 units. For pairs,
  odd:odd patterns, unequal finger W, different bulks and two-row arrays are
  unsupported on sky130A. Body-biased pairs, capacitance balance and Monte
  Carlo offset of these arrays were NOT RUN. See the [sky130A guide](sky130.md).
