---
name: mbg-agent-interface
description: Operate MG on supplied circuit inputs using CLI or MCP. Check netlists, run simulations, plan placement, generate layouts and inspect verification results.
license: Apache-2.0
compatibility: opencode
metadata:
  owner: jabir
  project: microelectronic-block-generator
  status: experimental
---
<!-- GENERATED FILE — do not edit by hand. Source: .ai/skills/mbg-agent-interface/SKILL.md. Regenerate with: python3 scripts/sync_agent_tools.py -->

# Using the MG CLI and MCP server

**Confidential project:** follow `AGENTS.md`'s confidentiality rules on every
CLI/MCP and delegated-agent path. Keep project material and generated outputs
local. Do not push, publish or transfer them to external services (including
additional model APIs or hosted MCP tools) without the user's explicit,
scoped authorization. A local design request does not authorize an upload.

MG takes supplied SPICE or RTL and explicit settings. Prompt and model fields
are optional experiment metadata. They never synthesize circuit inputs. Every stage of the analog flow is one tool
call that returns **one small JSON document**; bulk data (logs, waveforms,
reports, GDS) stays on disk and is named in the result. You never write a
Python driver script to run a stage.

Two equivalent surfaces, one registry (`src/mg/agent/registry.py`):

| surface | how | use it when |
| :--- | :--- | :--- |
| command line | `scripts/mg <group> <action> [args]` | always works — any harness with a shell (Pi, Codex, OpenCode, Claude Code, Deep Code, …) |
| MCP (stdio) | `scripts/mg mcp` — configured in `.mcp.json`, `.codex/config.toml`, `opencode.jsonc`, `.cursor/mcp.json`, `.gemini/settings.json` | the harness lists `mg` MCP tools (`doctor`, `pdk`, `design`, `netlist_check`, `sim_run`, `measure_vref`, `measure_ota`, `spec_check`, `layout_generate`, `layout_view`, `verify`, `flow_run`, `job`) |

`scripts/mg` finds the repository from its own path and picks the
interpreter from `$MG_PYTHON`, `$MG_VENV`, `<repo>/.venv`, then `python3`.
`python -m mg` is the same program.

## 1. Discover before you design

```bash
scripts/mg doctor                      # tools, versions, installed PDKs — read this first
scripts/mg tools                       # every tool, one line each
scripts/mg tools measure.vref          # one tool's full input schema and examples
scripts/mg pdk info --pdk gf180mcuD    # legal devices, terminal order, W/L limits, corners, sign-off decks
scripts/mg pdk info --section devices  # a slice of it
```

`pdk info` is the authority on what you may instantiate. Do not guess model
names, terminal orders or units — gf180mcuD sizes carry an explicit `u`,
sky130A sizes are in microns without a suffix. IHP sizes use SI suffixes and
`ng` for gate count. Always select `--pdk sg13g2` or `--pdk sg13cmos` for
shared IHP models. Use flat analog layout with optional --hints or the standalone device generators.
For IHP matching, declare an even unit count and inspect layout.json for
common centroids, physical shared diffusions and placement errors.
All four PDKs support versioned IP, RTL and mixed projects as described in `docs/guides/multi-pdk.md`. IHP standard-cell integration requires LV MOS macros. See `docs/guides/ihp.md` for scope and setup.

## 2. The result envelope (`mg.result/1`)

```json
{"schema": "mg.result/1", "tool": "layout.generate", "ok": true,
 "status": "PASS", "summary": "one line",
 "metrics": {"area_um2": 989.1, "drc_magic": 0, "lvs": "match"},
 "artifacts": {"gds": "~/mg/vref1/layout/vref1.gds"},
 "issues": [{"code": "LVS_MISMATCH", "severity": "error", "message": "…", "hint": "…"}],
 "next": ["mg verify pex …"], "run_dir": "~/mg/vref1/layout", "elapsed_s": 41.2}
```

* `status` is one of `PASS`, `FAIL`, `PARTIAL`, `NOT RUN`, `NOT AVAILABLE` —
  the AGENTS.md labels. `ok: false` means the **tool** broke (see `error`);
  `status: FAIL` with `ok: true` means the **design** failed a check.
* Exit codes: 0 PASS · 1 FAIL/PARTIAL · 2 usage error · 3 NOT RUN/NOT AVAILABLE · 4 job still running.
* `issues[].hint` says what to change. `next` lists the calls that usually follow.
* Stdout carries only the envelope; everything the stage printed is in
  `<run_dir>/log.txt`. Read that file only when the envelope is not enough
  (`--verbose` mirrors it to stderr).
* A checker that did not run is `NOT RUN`/`NOT AVAILABLE`, never a pass.

## 3. The design loop

For a new manual design, run `scripts/mg project templates` and
`scripts/mg project init my-amp --template ota --pdk gf180mcuD`.
Edit the workspace's `generated_netlist.spice` in place. The `blank` template
needs devices and matching testbench inputs before use. Follow the returned
`next` commands for the selected PDK. The generated `simulation.json` and
`layout-args.json` are CLI argument files consumed with `--args @file.json`.
Project creation does not run checks. For an existing SPICE file, use
`design init` as shown below.

```bash
scripts/mg design init vref1 --pdk gf180mcuD --netlist vref.spice
scripts/mg netlist check --design vref1          # before anything else: models, units, body ties, ceiling
scripts/mg sim run --design vref1 --analysis op --supplies '{"VDD":3.3,"VSS":0}' \
    --isources '{"IBIAS":20e-6}' --probes VREF PG  # internal nets are probed by name
scripts/mg measure vref --design vref1 --spec vref_md --corners all
scripts/mg layout generate --design vref1        # layout + Magic/KLayout DRC + LVS + PEX
scripts/mg layout view --design vref1            # ASCII floorplan, device boxes, failures
scripts/mg measure vref ~/mg/vref1/layout/vref1.pex.spice --post-layout --spec vref_md --corners all
scripts/mg design status vref1                   # every stage's status in one view
```

Or one call for the whole chain:
`scripts/mg flow run --design vref1 --recipe vref --spec vref_md`
(`--recipe` is `vref`, `ota` or `none`; `--recipe-args` passes the recipe's
own arguments as JSON).

* `--design <name>` puts each stage under `~/mg/<name>/<stage>/` and keeps
  `experiment.json` current. Without it a run lands in `~/mg/runs/<id>/`.
* For an externally assisted experiment, record the model identifier with `design init --model`.
* Arrays take several words (`--probes VREF PG`, `--corners typical ss ff`);
  objects take inline JSON or a path to a `.json` file.
* Change one thing per candidate, keep a log of candidates and results, and
  bound the loop (AGENTS.md: every refinement loop has a maximum).

## 4. Steering placement — hints instead of drag and drop

`layout view` reports devices, rows and coordinates in the same terms a hints
file uses. Edit the file, re-run `layout generate --hints file.json`:

```json
{"rows":   {"XM5": 1, "XM6": 1},
 "order":  {"3": ["XR2a", "XR2b", "XR1", "XR2c", "XR2d"]},
 "groups": [{"kind": "diff_pair", "devices": ["XM5", "XM6"]}],
 "array":  [{"devices": ["XQ1", "XQ2a", "XQ2b", "XQ3"], "cols": 4}],
 "fixed":  {"XM9": {"x": 30.0, "y": 0.0}}}
```

`groups[].kind` is `diff_pair`, `current_mirror` or `generic`; a hinted group
replaces whatever the detector grouped those devices into.

Overlaps a hint would cause are reported in `metrics.hint_overlaps`, never
silently moved. Typical reasons to hint: interdigitate ratioed resistors,
keep a differential pair in one row, put matched BJTs side by side.

More hint keys: `wrap` splits a role row into N stacked sub-rows
(`{"wrap": {"0": 2}}` makes the PMOS row two rows, for a taller and narrower
block); `groups[].name` and `groups[].symmetric` label a group and ask for a
mirrored order; `array[].gap` sets the array pitch gap. Unknown hint keys are
rejected.

Identical repeated stages (ring-oscillator cells, delay lines) are detected
and placed as identical tiles at one pitch without hints. Fold a long chain
with `--placement '{"stage_tiles_per_row": 4}'`; switch tiling off with
`{"stage_tiling": false}`.

### Layout intent (hints beyond placement)

Read `docs/guides/layout-intent.md`. In short:

- **Placement intent:** `orient`, `symmetry`, `guard`, `align` and
  `row_pattern`, alongside the older keys.
- **Routing intent:** `nets` gives per-net `width`, `via_cuts`, `layers`,
  `priority`, `spacing` and `waypoints`, plus `diff_pairs` and `shield`.
- **Power:** `power.ring.sides` 4 draws closed VDD/VSS rings.
- **Netlist-locked:** sizing and connectivity are never hint keys
  (`HINT_SPEC_OVERRIDE`).
- **`ref`:** every rejected hint is an issue whose `ref` is the path in the
  hints file to fix.
- **Order:** run `scripts/mg layout plan` (compile only, seconds) before
  `layout generate`.
- **Round limit:** at most 5 intent rounds. Record them in `experiment.json`,
  then stop and report if the layout has not converged.

### Interactive placement

Use `scripts/mg layout edit --netlist ota.spice` (MCP `layout_edit`) to inspect
slots and get a new `artifacts.hints` file. Repeat the same input, PDK and
isolation with `--hints <previous-hints.json>` and, for example,
`--edits '{"move":{"XM1":{"dy":1}},"lock":["XM5"]}'`. Moves use slot origins
in µm. Matched devices move together. Inspect `placement.svg`, `placement.json`
and `pin_access.json`. RC estimates are for initial signal wire comparisons only.
Use the resulting hints with `layout generate` or `layout optimize`. Reopen
`artifacts.selected_hints` after optimization. See `docs/guides/layout-intent.md`.

### Routing policy

`layout generate`, `layout optimize`, and `flow run` accept `--router` overrides
and `--config` design JSON. Defaults: device connections/escapes M1-M2, general
routing M2-M5, supply rails M5, grid handoff M3. `design init` saves editable
`design.json`; `--design` reads it automatically. Explicit CLI fields override
the file. Native cells retain intrinsic metal; vias reach permitted local
escape layers. See `docs/guides/routing-policy.md` and
`examples/configs/routing-m4.json`. Effective routing_policy is reported.

### RC-first placement optimization

`scripts/mg layout optimize --design <name> --max-candidates 40 --seed 0`
changes placement, reroutes and measures full extracted RC. Qualified on gf180mcuD and sky130A (`--pdk`); no
model calls or publication. It preserves rigid matching/array/island groups,
fixed devices, sizing, isolation and verification gates. The selected result
must reduce area and satisfy explicit limits/specifications. Default `--objective rc_first` selects lower normalized extracted R/C with smaller area and neither R nor C worse than baseline.
It starts with a diverse pool, then uses RC feedback, device clustering and eligible resistor rotations.
Explicit `--objective area` uses free group packing with movable local axes and reports R/C totals;
`--objective area_rc` retains baseline summed R/C and balance limits. Explicit
global symmetry, fixed positions, rows, arrays and shared wells remain protected.
All three objectives may quarter-turn eligible all-resistor units (`--rotate-resistors false` disables it); MOSFETs and capacitors never rotate. Selected candidates keep floorplan width/height in 0.5-2.0 (`--aspect-ratio-min/--aspect-ratio-max`); the baseline is exempt.
Missing RC summaries are unavailable, never zero; fresh PEX remains mandatory. `PARTIAL` may retain the verified baseline when no improvement exists.
Supply `--recipe ota|vref`, `--recipe-args`, and `--spec` to require extracted
electrical performance; otherwise electrical specs are `NOT RUN`. `flow run`
opts in with `--placement-optimization '{"max_candidates":40,"seed":0}'`.
Read `docs/guides/placement-optimization.md` for accounting and search limits.

### Standalone PDK devices and planar structures

Use `scripts/mg device list --pdk gf180mcuD` or `device_list` for the
per-PDK catalogue, then `scripts/mg device generate --kind diode_n --wait-s 180`
or `device_generate`. The local run contains GDS, LEF and `device.json` with
pin geometry, PDK version, artifact hashes and individual checks. See
`docs/guides/devices.md` for dimensions, terminals, model units and verification
scope. Native cells require Magic PCells or a fixed PDK GDS, dual DRC,
Netgen LVS and a nominal ngspice response. Planar structures check DRC
and metal connectivity, extract RC and test the SPICE view with ngspice.
Use `device generate --kind all-planar` for a single nine-model include per
PDK. Read `artifacts.spice` and the pin order in `checks.simulation`.
Preview reports NOT RUN. Use `pdk info` for the independent routed netlist
catalogue. Keep 6 V primitives separate from the GF180 3.3 V design flow.

Run `scripts/mg device characterize --kind all --pdk gf180mcuD --wait-s 1200`
or `device_characterize` for the default matrix. Replace `all` with one kind
for custom dimensions. Read `matrix.csv`, each `characterization.json` and
`characterization/curve.csv`. Native devices require Netgen and paired
schematic/full-RC sweeps. Metal-only cells compare Magic terminal nets
and use sheet R plus Magic C. Report these scopes separately. Nominal
curves do not qualify RF performance, process corners or tapeout.

For a functional test use `scripts/mg device functional --kind transformer --benchmark`
or `device_functional`. Use `--kind all` for the nine planar benchmarks. It first requires device characterization.
Read `functional.json` and the per-drive openEMS logs before reporting L, Q,
mutual coupling, balance, line impedance or loop-to-loop transfer. The loop
test covers near-field reception. The MOM test uses Magic and ngspice.
For EM cases `artifacts.spice_em` is a separate single-frequency fit. Check
`functional.spice_model` for the S error and pins including loop RP RN.
See `docs/guides/planar-functional.md` for fixtures, geometry, thresholds
and the local openEMS dependency. Keep physical, RC and EM verdicts distinct.

### Standalone GF180MCU-D inductors

Run `scripts/mg inductor generate --shape octagon --turns 4 --target-nh 3 --wait-s 600`
or call `inductor_generate`. Choose either `--outer-um` or `--target-nh`.
The local run includes GDS, LEF, SVG, SPICE and `inductor.json` with PDK build,
hashes and checks. Read `docs/guides/inductor.md` for geometry limits.
PASS requires metal continuity, LEF access coverage, dual Magic/KLayout DRC,
ngspice series RL and extracted RC checks, and local openEMS FDTD port checks.
Read `checks.pex` for GDS sheet resistance and Magic substrate C, and `checks.em`
for openEMS L, AC resistance, Q and trace stability. Check the assumed material
stack, feed and mesh before RF use. The RC-only ladder omits inductance.
Use installed openEMS Python bindings or a local IIC-OSIC-TOOLS image.
Never send GDS to hosted solvers. A skipped PEX or EM stage is NOT RUN and
prevents full PASS. Preview skips both plus DRC and AC and reports NOT RUN.

## 5. Long runs and jobs

`layout generate`, `layout optimize`, `verify *` and `flow run` can take minutes. The CLI waits
up to `--wait-s` (540 s; 50 s over MCP). If the run is unfinished you get
`status: NOT RUN`, `job: {id, state: "running"}` and exit code 4; continue with

```bash
scripts/mg job wait <id> --wait-s 600   # or: job status <id>, job cancel <id>
```

The job keeps running between calls, so a harness tool-timeout never loses work.

## 6. Verification on an existing GDS

```bash
scripts/mg verify drc path/to/cell.gds
scripts/mg verify lvs path/to/cell.gds --netlist path/to/cell.spice
scripts/mg verify pex path/to/cell.gds
```

## Presets, fixed geometry and regulators

- **TinyTapeout preset.** Pass `--router tinytapeout` to `layout generate`,
  `layout optimize` or `flow run`. Routing is on physical met1-met4. Rails are
  on physical met4. Metal5 is refused, and the final GDS is scanned for it
  (`NO_METAL5`). Router overrides use gLayout names, not physical names. The
  name map is in `docs/guides/sky130.md`.
- **Fixed geometry.** Pass `--fixed-geometry <file>` (schema `mg.fixed/1`) to
  `layout generate`, `flow run` or `macro harden`. Fixed shapes stay exact.
  `FIXED_GEOMETRY_CHANGED` is a FAIL. `TT_POWER_PIN` is a FAIL when the
  TinyTapeout power-pin rule is broken.
- **Regulators.** `measure ldo` (or `flow run --recipe ldo`) reports PASS only
  when every point is confirmed. Ramp-recovered points give PARTIAL with
  `OP_RECOVERED`. Unverified points give `OP_NOT_CONFIRMED`. A dropped loop or
  load step gives `DYNAMIC_INCOMPLETE`. See `docs/guides/design-flow.md`.

## Rules that keep the results honest

* Read numbers from envelopes and the files they name — never from memory.
* `layout generate` PASS means all four legs: Magic DRC clean, KLayout deck
  clean (sky130A uses `sky130A_mr.drc` with feol, beol and offgrid enabled;
  see `metrics.drc_engines`), LVS match, internal connectivity clean.
* Verified is not finished: the tapeout gate also needs the PEX netlist
  simulated against the specification (`measure … --post-layout`).
* A netlist above the tested ceiling (`ABOVE_TESTED_CEILING`) may still lay
  out, but say so in the report.

## Isolation and output root

GF180 `layout generate` and `flow run` accept `--isolation dnwell|auto` (the same MCP field is `isolation`). Default dnwell isolates eligible NMOS; auto retains only required or explicitly requested islands. Native NPN wells and body-bias circuits are preserved. See `docs/guides/isolation-and-bjts.md`. Generated outputs default to `~/mg`, overridden by `MG_OUT` or an explicit output destination.

## Troubleshooting: DRC, LVS and PEX blocked

If `doctor` (or an MCP call) reports `drc_magic`, `lvs` and `pex` blocked with issue `TOOL_PIN_STALE`, a harness pins `MG_MAGIC`/`MG_NETGEN`/`MG_KLAYOUT` to a binary that is missing or too old. Remove the pin from the harness MCP `env` block, restart the harness, and check with `./install.sh --check`. See `docs/guides/pdk-updates.md#stale-tool-pins`.
