# Placement optimization with extracted RC feedback

Owner: Huda. Verification dependency: Ahmad. Agent integration: Jabir.

`layout optimize` changes component placement, reroutes, and extracts each
candidate. The default `--objective rc_first` minimizes
`0.5 * (R/Rbaseline + C/Cbaseline)` among layouts strictly smaller than baseline,
with neither R nor C worse than baseline (numerical tolerance 1e-6).
A score improvement is required; ties prefer smaller area, then candidate index.
Choose `--objective area` for area-first selection allowing reported RC growth,
or `--objective area_rc` for the previous area-first baseline-RC bounds.
Optimization is optional; ordinary
`layout generate` calls keep their existing behavior.

```bash
scripts/mg layout optimize tests/netlists/inverter.spice \
  --pdk gf180mcuD --isolation auto --max-candidates 40 --seed 0
```

Use `--design <workspace>` instead of the netlist file to optimize an existing
workspace. Work remains local under `~/mg`, or `MG_OUT`. Long runs return a
job ID: collect their result with `scripts/mg job wait <id>`. No model API is
called. No files are pushed, published, or automatically committed.

## Search and constraints

The baseline and every evaluated trial use `spice_to_gds_with_checks` with
explicit full RC extraction (Magic mode 3). The search changes placement only:
device sizes, topology, fingers, passives, routing settings, isolation policy,
guard rings, and physical pin configuration remain fixed. Routing is rebuilt
from scratch for each candidate.

In `area` and `rc_first` modes, common-centroid arrays, shared isolation islands, explicit
locked groups and matching-critical pairs are indivisible physical units.
Their internal geometry and local axes move together. Under every objective (`rc_first`, `area`, `area_rc`), eligible all-resistor units may rotate coherently through quarter turns (`--rotate-resistors false` turns this off); ports and physical geometry rotate together. Fixed units, mixed-device groups and shared frames stay unrotated. Existing centroid structures are preserved; new passive arrays are not synthesized. Broad
structural precharge groups are split into actual symmetry pairs; structural
flank pairs can become adjacent without carrying the intervening devices.
There is no mandatory global axis. Explicit `placement` settings with
`{"symmetric_floorplan":true}` retain the global axis, and fixed device hints,
explicit rows and device ordering remain constraints. Explicit rows remain at
their baseline vertical positions. `area_rc` retains the previous proposals.

Free packing uses maximal empty rectangles, initially trying aspect ratios
0.5, 0.75, 1, 1.5 and 2. Large units are placed first, with connectivity used
to choose among equal-footprint anchors. Seeded ordering changes, full
repacking and individual group insertion explore pockets in both axes. The
conservative physical slots include generator well and array reserves.
Failed routing trials guide increased intergroup clearance. Every proposed
plan is replayed before harvesting pin access and rebuilding power/routes.

Defaults are seed 0, 40 evaluated candidates after the baseline, and at most
400 proposals, including duplicates and illegal proposals. These budgets bound
the search; results are optimal only among evaluated candidates.

In `rc_first`, `--initial-pool-size 16` creates a deterministic diverse pool
before its first trial (capped by the evaluation budget). Early candidates
compact empty channels vertically, then horizontally where symmetry permits.
They preserve rigid groups, locked devices and routing reserves. Full,
partial and track-aligned moves compete under the same extraction and
verification criteria. A smaller footprint alone cannot establish an RC win.
For two movable blocks in a tall stack, the pool also tries one row with
the top edges aligned if global symmetry permits. This gives both devices
access to the upper rail. The router and verification checks still run.
`--device-clustering true` favors soft device-family clusters and signal
adjacency without merging protected units. `--rotate-resistors true` (the default, all objectives) enables
legal quarter-turn proposals: packing restarts draw a turn per unit, and
`area_rc` adds an in-place quarter-turn move. Ratioed resistors of one model
and width turn together; under `area_rc` symmetric members stay unrotated. The remaining budget refines measured candidates
using net-level RC and failed-route feedback. Pool plans and decisions are
preserved. These options do not change legacy objective behavior.
Annealing explores temporary setbacks, while retaining a separate eligible
best result. `area` energy is normalized final area only. `area_rc` also
penalizes increases in R/C and preserves baseline balance limits.

Acceptance requires internal connectivity, Magic DRC, KLayout sign-off, LVS,
required macro-interface validation, and fresh full RC extraction. Explicit
`--balance-limits '{"inn:inp":0.01}'`, `--resistance-limit-ohm`,
`--capacitance-limit-f` and supplied electrical specifications apply in all
modes, including to the baseline. Use the sorted net-pair key shown in the
candidate balance report. A missing explicit-limit measurement fails
the limit. In area mode, unavailable aggregate R/C summaries remain null with
`NOT AVAILABLE` status; fresh extraction is still mandatory. Equal-area trials
prefer shorter routing then fewer vias. `area_rc` retains its previous R/C
tie-breaks and baseline upper bounds (relative tolerance 1e-6).
If no candidate improves area while satisfying the gates, the verified baseline
is retained. A baseline failing a required gate or explicit limit stops the run.

Area is the final macro outline when enabled, otherwise the final GDS component
bounding box. A fixed outline may prevent any area improvement. Keep required
electrical/matching/isolation constraints; lowering a verification threshold
is never an optimization move.


## Device-family clustering and parallel evaluation

`--cluster-mode soft` (default) orders the first pool candidates by device
family (PFET, NFET, resistor, capacitor, BJT) and lets refinement cross
family boundaries. `--cluster-mode strict` keeps every family in its own
non-overlapping region in every candidate and rejects plans that mix them;
expect fewer legal proposals and possibly more area.

Resistors of one model and width always share one orientation, so ratioed
resistors stay parallel. Identical repeated stages are kept as one rigid
tiled block.

`--workers N` (1-16, default 1) evaluates the initial candidate pool in N
forked processes. Results are consumed in index order, so the selected
candidate matches a one-worker run. Each worker needs 2 GiB of available
memory; the count is reduced when memory is short. Refinement after the pool
stays sequential because each proposal depends on the previous result.

## Electrical specifications

Supply both a recipe and its specification to require post-layout performance
for the baseline and every physically qualified candidate:

```bash
scripts/mg layout optimize tests/netlists/ota_5t.spice \
  --recipe ota --recipe-args '{"out":"out","inp":"inp","inn":"inn","bias":{"vb":0.8}}' \
  --spec '{"gain_db":{"op":">=","target":20}}' --max-candidates 10
```

The spec is illustrative, not a claim that this circuit meets it. Recipes are
`ota` and `vref`, using the same arguments and measurement conditions as their
ordinary tools. A supplied recipe requires a nonempty spec. Measurement is
performed on the hash-bound full RC netlist belonging to that candidate.
Without a recipe/spec, electrical specs are explicitly `NOT RUN`; physical
optimization is not electrical or tapeout qualification. PVT/Monte Carlo are
not implied by a nominal measurement.

The one-call flow can opt in:

```bash
scripts/mg flow run tests/netlists/inverter.spice \
  --placement-optimization '{"objective":"rc_first","max_candidates":10,"seed":0}'
```

For a flow with measurements, pass the existing `--recipe`, `--recipe-args`,
and `--spec`. ADC/DAC recipes are not supported by this optimizer.

## What the parasitic sums mean

- Resistance is the sum of explicit extracted interconnect R segments, in
  ohms, including well/diffusion meshes when the extractor emits them. It is
  not an equivalent driver-to-load resistance or a delay estimate. Per-net
  sums expose supply meshes separately from signal nets where mapping exists.
- Capacitance is the sum of explicit extracted parasitic C elements, in
  farads. Each coupling capacitor is counted once globally. Endpoint load
  summaries credit both terminals.
- Native X-model intentional resistors/capacitors and intrinsic transistor
  model capacitances are not included in these parasitic totals. Primitive
  intentional R/C in the source are rejected because their provenance cannot
  safely be separated from extraction elements.
- Logical-net mapping uses extracted resistor connectivity to exact schematic
  net anchors. Prefixes of generated node names are never assumed to identify
  a net. Unknown/conflicting mappings and capacitance without a mapping are
  reported. Matching comparisons cover only nets with usable correspondence.
- Missing R or C, failed extraction, unresolved values, hierarchy ambiguity,
  and stale/external extraction files cannot be scored as zero parasitics.

The sums guide placement; supplied post-layout performance specs determine
whether a physically smaller result still meets circuit requirements.

## Results and limits

Each run preserves `source.spice`, `placement-model.json`, `optimization.json`,
`optimization.md`, and separate `candidate-NNN/` directories. Reports include
baseline/selected metrics, candidate decisions, all gate statuses, GDS/PEX
hashes, seed, budgets, elapsed time, and tool/PDK provenance. The selected GDS
and PEX paths refer to the same evaluated candidate. Intermediate checkpoints
retain the baseline/best verified result if the search is interrupted.

`PASS` means a qualifying area improvement was found. `PARTIAL` means no area
improvement or an interrupted search; inspect the retained result. A failed
baseline stops search. Missing usable RC or required resources is explicit.
No output directory is overwritten, and frozen submission directories are
rejected.

Qualified PDKs are gf180mcuD and sky130A (see [sky130A](#sky130a)); other PDKs
are `NOT AVAILABLE`. Flat netlists supported by the existing layout engine only.
Existing complexity limits
remain in force. EDA jobs run sequentially with one KLayout thread; available
RAM must be at least 2 GiB before layout/verification stages and measurement.

KLayout supports the entry deck or the installed official `run_drc.py`
packaging. `MG_KLAYOUT_DECK` explicitly selects an entry deck; an invalid
override fails rather than silently selecting another source. Both paths
preserve reports and hash-bound sign-off. Missing usable decks block optimization.

## sky130A

Qualified on sky130A (`QUALIFIED_PDKS` in `src/mg/placement_opt/runtime.py`).
Use the same commands with `--pdk sky130A`.

- Candidates are extracted with full RC (Magic mode 3), which works on sky130A
  (for example ota_5t: 1671 R, 515 C). The sky130A default PEX elsewhere is
  capacitance-only (mode 2); the optimizer uses mode 3.
- The grid is the PDK profile key `manufacturing_grid_um` (0.005 um on both
  PDKs), recorded as `grid_um` in the placement model.
- `deck_sha256` in the provenance is the sky130A deck (`sky130A_mr.drc`).
- Not qualified: optimization with electrical specs (electrical_specs is
  NOT RUN in all evidence), `macro_config` with optimization and large
  searches. The largest sky130A design run is the 11-MOS StrongArm.
- Packing gaps are never below one router track (`routing_clearance` in
  `planning.py`, pitch from `router.routing_pitch`). On sky130A the router pitch
  is 1.9 um against a 1.37 um DRC floor, so tighter gaps left nets unroutable;
  GF180 (pitch 1.02 um, floor 1.5 um) is unchanged.
- Known limit: the sky130A router pitch (1.9 um, set by via footprints) is
  about twice GF180's. Compacted StrongArm candidates still fail routing 3 times
  in 8; a replay of a failing candidate at a 1.0 um pitch routes cleanly. A
  finer sky130A pitch changes every sky130A layout and is not part of this change.

Evidence (6-10 candidates per search; all four legs PASS on each selected best):

| Case | Objective | Result |
| :--- | :--- | :--- |
| ota_5t | area | 1030.40 -> 794.84 um2 (-22.9%; -29.6% before the one-track gap) |
| ota_5t | area_rc | no improvement: smaller candidates had about 2% more C |
| strongarm (11 MOS) | area | 3061.62 -> 2859.90 um2 (-6.6%), 5 of 8 candidates routable |
| ota_5t | rc_first | no improvement; baseline retained |
| rc_filter (res_xhigh_po + cap_mim_m3_1) | area / rc_first | -6.0% / -21.0% (resistor rotated) |
| cmirror | area | -0.04% |
| flow run with placement_optimization | - | PASS |

GF180 sanity checks: ota_5t area -9.4%; strongarm area -29.9% (8 of 8 routable).

## Floorplan aspect ratio

Every selectable candidate must have a floorplan width/height between
`--aspect-ratio-min` (default 0.5) and `--aspect-ratio-max` (default 2.0),
measured on the routed layout (the macro outline when a macro is configured).
Proposals whose slot bounding box falls far outside the window (beyond a
1.25x slack for routing margins) are dropped before routing. The baseline is
exempt and stays the fallback; when it lies outside the window the result
carries the warning `ASPECT_BASELINE_OUT_OF_RANGE`. The envelope reports
`aspect_ratio`, `baseline_aspect_ratio` and `aspect_ratio_range`. All results
recorded before this check already lay inside 0.5-2.0.
Evidence (`outputs/audit-fix/aspect/`): GF180 strongarm area -29.9% at
1.19 (unchanged); sky130A rc_filter area -18.8% at 1.17 (unchanged); sky130A
cmirror 2.00 (inside); sky130A ota_5t with a 0.8-1.25 window rejected an
835 um2 layout at 0.795 and selected 982 um2 at 0.94 (-4.7%, baseline 0.64
flagged).

## Resistor rotation under area objectives

Since 2026-11-28, `area` and `area_rc` may also quarter-turn eligible
resistor units (`--rotate-resistors false` restores the old unrotated
search). `area` packing restarts draw a turn per unit. `area_rc` adds a
quarter-turn move that anchors the turned unit in a corner pocket of its old
footprint, or repacks around it when no pocket fits. MOSFETs and capacitors
never rotate. Designs without eligible resistors draw the same random
sequence as before. Evidence (`outputs/audit-fix/rotation/`, 8 candidates,
seed 0, all four legs PASS on each selected best):

| Case | Objective | Rotation on | Rotation off |
| :--- | :--- | :--- | :--- |
| sky130A rc_filter | area | -18.8% (XR1 R270) | -4.0% |
| gf180mcuD rc_filter | area | -2.3% (XR1 R90) | -2.6% |
| sky130A rc_filter | area_rc | no improvement (R90 candidates larger or more R/C) | - |
| gf180mcuD rc_filter | area_rc | no improvement (same) | - |

Rotation is a wider search, not a guarantee: at 8 candidates the GF180
rc_filter result was slightly better without it. `vref_bgr_sky130` could not
be tested: its baseline full RC extraction (PEX mode 3) does not complete.

## Footprint evidence

Each candidate records final width/height, core area, union area of physical
blocks, physical-block utilization, perimeter overhead, conservative slot
reserves and remaining pockets after modelled reserves. Array and shared-island members
are counted once through union accounting. Pockets exclude conservative generator and routing reserves;
placing another unit still requires fresh physical verification.
Required ring spacing, rail widths, pin rectangles and via/contact provisions
are retained. Macro bounds freeze before routing, and any geometry outside
them rejects the candidate. Fixed outlines can prevent area improvement.

`gds-comparison.svg` and `whitespace-comparison.svg` show baseline and selected
result at identical micron scale. The first renders polygons from the actual
GDS files. The second shows physical blocks and maximal geometric pockets.
Preview failures are reported explicitly and do not substitute for sign-off.
