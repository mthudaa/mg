# Design flow

MG provides two bounded optimization loops: pre-layout and PEX-aware refinement.
The CLI `flow run` recipe and the Python `DesignFlow` API are separate entry
points; choose the measurements and limits explicitly.

```mermaid
flowchart TD
    SPEC["SPICE subcircuit and explicit targets"] --> INIT["Initial circuit"]
    INIT --> PRESIM["🔬 Pre-Layout Simulation"]
    PRESIM --> PREEVAL{"Specs met?"}
    PREEVAL -->|No| PRETUNE["🔧 Fine-Tune<br/>sizing and bias"]
    PRETUNE --> PRESIM
    PREEVAL -->|Yes| LAYOUT["📐 Generate Layout"]

    LAYOUT --> MDRC["✅ Magic DRC<br/>independent check"]
    LAYOUT --> KDRC["🥇 KLayout DRC<br/>GF180 foundry deck"]
    MDRC --> GATE{{"DRC sign-off<br/>reconciliation"}}
    KDRC --> GATE
    GATE --> LVS["✅ LVS"]
    LVS --> PEXX["⚡ PEX Extraction"]
    PEXX --> PEXSIM["🔬 PEX Simulation"]
    PEXSIM --> PEXEVAL{"Specs met?"}
    PEXEVAL -->|No| PEXTUNE["🔧 PEX-Aware Fine-Tune<br/>circuit + layout constraints"]
    PEXTUNE --> LAYOUT
    PEXEVAL -->|Yes| SIGN{{"Physical and specification gates"}}
    SIGN --> DONE["🚀 TAPEOUT_READY"]

    style SPEC fill:#6741d9,stroke:#4c2fb8,color:#fff
    style PRETUNE fill:#c2255c,stroke:#9c1a48,color:#fff
    style PEXTUNE fill:#c2255c,stroke:#9c1a48,color:#fff
    style PEXSIM fill:#1971c2,stroke:#14549a,color:#fff
    style KDRC fill:#1971c2,stroke:#14549a,color:#fff
    style GATE fill:#f08c00,stroke:#c77700,color:#fff
    style SIGN fill:#f08c00,stroke:#c77700,color:#fff
    style DONE fill:#2b8a3e,stroke:#1d6329,color:#fff
```

The [bounded Python flow](full-auto.md) checks physical evidence and
measured specifications before packaging the selected layout.

> **Loop A** — pre-layout optimization — finds a nominal circuit solution.
> **Loop B** — PEX-aware optimization — closes the loop on layout parasitics
> and produces the final sign-off candidate.

**PEX is feedback, not a final verification stamp.** A post-layout
specification miss starts an optimization iteration; it does not end the run.
Pre-layout PASS is not a finished design.

Three separations are load-bearing:

| | |
| :--- | :--- |
| **PEX extraction ≠ PEX simulation** | Extraction can succeed while the design misses every target. They report separately. |
| **Tool failure ≠ spec failure** | ngspice crashing does not mean the gain is too low. The optimizer must not tune in response to a broken tool. |
| **Verification gates extraction** | DRC or LVS failing ⇒ PEX and PEX simulation are `SKIP`, never run on a layout known to be wrong. |

### Historical measured example

The regression inverter, biased at its own trip point, is a real small-signal
amplifier. Extraction costs it most of its bandwidth:

| Metric | Pre-layout | PEX | Δ |
| :--- | ---: | ---: | ---: |
| DC gain | 38.5 dB | 38.5 dB | ~0 |
| −3 dB bandwidth | **158.5 MHz** | **63.1 MHz** | **−60%** |

Gain is untouched and bandwidth collapses — the signature of capacitive
loading. A flow that stops at "PEX extraction completed" reports this design
as finished. `tests/test_pex_regression.py` reproduces these numbers.

### A real PEX-aware run

Earlier recorded output from the inverter above, with `bw_hz >= 100 MHz` — a target it
meets before layout and misses after. These measurements are preserved examples,
not fresh validation of this checkout:

```text
[FLOW] Pre-layout iteration: 1/2
[SPECS]
  gain_db       38.52 dB       >= 30 dB  PASS
  bw_hz     1.585e+08 Hz  >= 1e+08 Hz    PASS
[FLOW] Pre-layout specifications satisfied.
[FLOW] Starting layout generation.

[VERIFY] DRC PASS      [VERIFY] LVS PASS      [PEX] Extraction PASS
[FLOW] Stage: PEX_SIMULATION
[SPECS]
  gain_db       38.52 dB       >= 30 dB  PASS
  bw_hz      6.31e+07 Hz  >= 1e+08 Hz    FAIL      <-- parasitics

[PEX] Pre-layout vs post-layout:
  bw_hz: 1.585e+08 Hz -> 6.31e+07 Hz  delta -9.54e+07 Hz (-60.2%)  worse  [FAIL]
[OPTIMIZE] Entering PEX-aware fine-tuning iteration 2.
                                   ... layout regenerated, DRC/LVS/PEX re-run

[SPECS]
  gain_db       35.81 dB       >= 30 dB  PASS
  bw_hz     8.913e+07 Hz  >= 1e+08 Hz    FAIL
```

| Metric | Pre-layout | PEX iter 1 | PEX iter 2 | Target | |
| :--- | ---: | ---: | ---: | ---: | :--- |
| `gain_db` | 38.52 dB | 38.52 dB | 35.81 dB | ≥ 30 dB | PASS |
| `bw_hz` | 158.5 MHz | 63.1 MHz | **89.1 MHz** | ≥ 100 MHz | FAIL |

Widening the critical net recovered **41% of the lost bandwidth** (63.1 →
89.1 MHz). It still missed the target, so with `max_pex_iterations=2` the run
ended `NOT_CONVERGED / DESIGN_FAILURE` and reported iteration 2 as the best —
which is the honest outcome, not a failure of the flow. Raising the limit, or
supplying a better `tune_post`, is what closes the remaining gap.

Reproduce with `tests/test_pex_regression.py`.

### Running the flow

```python
from mg import Spec, DesignPoint, FlowConfig, DesignFlow, make_hooks

specs = [Spec("gain_db", ">=", 30.0, " dB"),
         Spec("bw_hz",   ">=", 100e6, " Hz")]

hooks = make_hooks(cell="inverter", in_node="in", out_node="out",
                   supplies={"vdd": 3.3, "vss": 0.0},
                   spec_names=[s.name for s in specs])

res = DesignFlow(hooks, FlowConfig(specs=specs, outdir="outputs/inv")).run(
    DesignPoint(cell="inverter", netlist=netlist))

res.status              # PASS | FAIL | NOT_CONVERGED | ERROR
res.failure             # SPEC_FAILURE | TOOL_FAILURE | VERIFICATION_FAILURE | ...
res.degradation         # pre-layout vs PEX, worst metric first
res.best_pex_iteration  # the best design is never silently lost
print(res.summary())
```

Iteration history is written to `<outdir>/history.json`. Both loops are
bounded (`max_pre_iterations`, `max_pex_iterations`, plus a `patience` stop
when tuning stops helping), so a run always terminates.

Diagnostics name the stage and the iteration:

```text
[FLOW] Stage: PEX_SIMULATION
[FLOW] PEX iteration: 1/8

[SPECS]
  gain_db      38.52 dB       >= 30 dB  PASS
  bw_hz     6.31e+07 Hz  >= 1e+08 Hz    FAIL

[PEX] Pre-layout vs post-layout:
  bw_hz: 1.585e+08 Hz -> 6.31e+07 Hz  delta -9.54e+07 Hz (-60.2%)  worse  [FAIL]

[PEX] Post-layout specification target not met.
[OPTIMIZE] Entering PEX-aware fine-tuning iteration 2.
```

### What is automated, and what is not

Being precise about this, because "automatic analog optimization" claims a lot:

| | Status |
| :--- | :--- |
| Two-loop flow, stage sequencing, verification gating, stop conditions, history, best-design tracking | **framework-supported** — `mg.flow`, fully implemented and tested |
| Spec evaluation and pre-layout vs PEX degradation analysis | **framework-supported** — `mg.specs` |
| PEX simulation of the extracted netlist | **framework-supported** — `mg.flow_runtime` |
| Choosing *what* to change when PEX misses spec | **agent-assisted** — the bundled `tune_pre`/`tune_post` are documented heuristics (scale widths, widen critical nets), not an analog optimizer. Supply your own via `FlowHooks`. |
| Layout-constraint feedback (critical-net width, matched routing) reaching the placer/router | **partial** — constraints are carried on `DesignPoint.layout` and passed through; not every constraint is consumed by the router yet |
| Automatic topology change | **not implemented** |

`DesignPoint` keeps `circuit` and `layout` parameters separate because
post-layout tuning is not only sizing — a parasitic problem caused by a long
coupled route is not fixable by resizing a transistor.

### Primary Pipeline API

```python
from mg.pipeline import spice_to_gds_with_checks

r = spice_to_gds_with_checks(netlist)
r["all_pass"]     # True only if DRC, LVS *and* internal connectivity all pass
r["drc"], r["lvs"], r["pex"]
r["gds_path"], r["outdir"]
r["views"]        # GDS · LEF · LIB · Verilog · SCH SPICE · PEX SPICE · SVG
```

Supported runs emit downstream views for macro integration. Validate the
separate macro result and execute LibreLane before claiming chip integration:

```python
from mg.analysis import Testbench          # op / dc / ac / tran / monte_carlo
from mg.integrate import integrate         # multi-macro chip assembly
```

`spice_to_gds_with_checks` runs the **DesignContext** engine (analog-aware
placement, DRC-aware grid router, union-find connectivity verification). Pass
`legacy=True` to reproduce the original shape-router behaviour.

### Chip integration

```bash
python scripts/integrate_modules.py --librelane \
       --top mg_top --search outputs/regression --outdir integration/
```

Discovers every block that published a `*.views.json`, assembles them into one
top cell and signs it off — emitting the integration **GDS · LEF · LIB · SCH
SPICE · PEX SPICE · Verilog · DRC · LVS**, plus `info.yaml` and one
`lvs_config_<cell>.json` per block in the [SSCS Chipathon
2026](https://github.com/sscs-ose/sscs-chipathon-2026/tree/main/resources)
submission format. Add `--run` to hand the generated config to LibreLane.

Two things it will tell you rather than hide:

- **Ground is global.** The macros share a p-substrate, so substrate-tied
  grounds really are one net and the top netlist says so. A pin declared as
  ground that *isn't* tied gets named in a warning — Magic splits it off as
  `vss_uq2`, which means that block's ground is floating.
- **Top-level LVS of disconnected macros is inconclusive**, and is reported as
  such rather than as a pass. With no PDN and no inter-block nets the blocks
  are symmetric islands and netgen cannot assign net classes uniquely. Each
  macro's own LVS is authoritative; run LibreLane for a chip-level verdict.

See the [test circuits](../../tests/netlists) and [regression tests](../../tests).

### Operating-point confirmation

`sim run --analysis op` checks each operating point against a supply ramp. It
compares port voltages and supply currents. Status values:

| Status | Meaning |
| :--- | :--- |
| `OP_UNCONFIRMED` (FAIL) | The plain op disagrees with the ramp. The result lists the ramp values. |
| `OP_RAMP_UNSETTLED` | The ramp did not settle, so no verdict is given. |
| `OP_RAMP_INCOMPLETE` | Some supplies were not ramped, so the check is partial. |

Use `--no-confirm-op` only when the plain operating point is trusted
independently. The skip is stated in the result.

Motivating case: `outputs/tt-feedback/ldo-triage/FINDINGS.md`. An extracted LDO
was identical to its source. The plain op gave a false point of 1.979 V and
11.68 mA. The ramp gave 1.20331 V and 29.15 uA. PEX provenance is recorded in
`pex_provenance.json`.

### LDO (regulator) recipe

`mg measure ldo`, or `flow run --recipe ldo`, screens a regulator over
corners, supplies, temperatures and loads. It reports quiescent current,
dropout, line and load regulation, loop gain and phase margin (Tian
injection), and load-step response. Terminals are bound by name, not by
position. It reports the worst sample by name and a pre- versus post-layout table.

Status rules:

* `PASS` only when every point is confirmed by a plain op.
* `PARTIAL` with `OP_RECOVERED` when some points were recovered from a ramp.
* `OP_NOT_CONFIRMED` when points are unverified.
* `DYNAMIC_INCOMPLETE` when the loop or the load step was dropped.

```bash
scripts/mg measure ldo ldo.spice --pdk sky130A --supplies 1.62 1.8 1.98 --temps -40 27 125 --loads 0 1e-3 --vref 1.2
```

### Verification detail (DRC, LVS, PEX)

- **Top cell.** Magic runs on a copy named `<cell>.gds`, so a `cell_name` that
  differs from the GDS file stem is honoured. A cell that is not in the GDS is
  refused, not silently read by its file stem.
- **Deep vs flat KLayout.** This policy applies to both GF180MCU and sky130A.
  When deep mode reports violations, the same deck is re-run flat. For sky130A,
  the `sky130A_mr.drc` deck hard-codes `deep`, so the flat run uses a run-local
  copy `<run dir>/sky130A_mr.flat.drc` with only that line changed to `flat`;
  the installed deck is never modified, and if the line does not occur exactly
  once no flat run is made and the deep FAIL stands. The result records both
  deck SHA-256 values (`flat_deck_sha256`, `installed_deck_sha256`). A deep-only marker (reported by deep, not reproduced by flat) is
  demoted to the warning `KLAYOUT_DEEP_DISCREPANCY` only when its cell is a PDK
  library cell (name prefixes from the profile's `foundry_cell_prefixes`, never
  the top cell); the verdict then comes from the flat run. A deep-only marker in
  the top cell or any other designer cell keeps the deep FAIL, and the issue
  (severity `error`) names those cells. The warning lists, per rule, the deep
  and flat counts and the cells holding the markers. This deep-then-flat
  reconciliation applies to the ordinary split foundry runner only. The MIM-A
  path (Metal2/Metal3 MIM) does not use it: it runs deep and flat
  unconditionally and each mode must be clean on its own. A custom monolithic
  deck (`MG_KLAYOUT_DECK`) runs once in deep mode and is never re-run flat. The
  timeout applies to each of the deep and the flat run separately, so the worst
  case is twice the timeout.
- **DRC attribution.** Each marker keeps its lyrdb cell. A marker inside a
  sub-cell has `frame: "cell-local"`, `bbox_cell_um` and top-level `placements`.
  Totals equal the deck counts; nothing is merged. Net names come only from a
  `layout.json` whose `gds_sha256` matches the checked GDS. Without one,
  `DRC_ATTRIBUTION_UNAVAILABLE` (info) explains that `--layout` is needed. An
  explicit `--layout` bypass is flagged `DRC_ATTRIBUTION_UNVERIFIED`. The verdicts
  do not change.
- **LVS counts.** `device_mismatch` and `net_mismatch` are integers or `null`,
  never `"?"`. Only the top circuit's `Final result` decides a match.
  `unmatched_devices` is reported. When counts are equal but the circuits differ,
  `counts_equal` and a `reason` are given.
- **Provenance.** DRC, LVS and PEX results carry `inputs` with the full
  `gds_sha256` (and the netlist `sha256` for LVS). LVS and PEX keep a copy of the
  GDS in their run directory. PEX provenance includes `gds_sha256`.
- **`--pdk-path`.** Accepts a directory named for the variant (`<dir>/gf180mcuD`)
  or a root that contains exactly that directory. A symlinked child must resolve
  to the same name. Provenance records the root that was given.
- **Netlist check of extracted netlists.** GF180 extracted names `nfet_05v0` and
  `pfet_05v0` are aliases of `nfet_06v0` and `pfet_06v0` (info
  `EXTRACTED_MODEL_ALIAS`; the `X` prefix is required). `.option scale=` is
  honoured for unitless W/L. Lumped R/C parasitics are info `LUMPED_ELEMENT`.
  Extracted netlists remain simulation-only and are blocked from layout.
- **Magic warnings.** `unknown CIF layer ndiff_missing_pwell` and
  `mvndiff_missing_pwell` come from the stock `gf180mcuD.tech`, not from MG's
  compatibility patch. They are tool-deck messages, not an MG defect.
- **GF180 KLayout deck (open_pdks 2fdf40d5).** The GF180 deck is one script,
  `libs.tech/klayout/tech/drc/gf180mcu.drc`, with `rule_decks/*.rb` rule files.
  The split `libs.tech/klayout/drc/run_drc.py` runner is no longer present. MG
  runs the deck in deep mode and re-runs it flat when deep fails. Deep-only
  markers are reported as `KLAYOUT_DEEP_DISCREPANCY`; the flat result decides.
  Variant F (M2/M3 MIM) runs the same script with `metal_top`, `mim_option` and
  `metal_level` overrides. Provenance hashes the `.rb` rule files. The split
  runner is still used only when it is the only deck installed.
- **Antenna rules.** The default GF180 deck run includes the antenna rules (`ANT.*`).
- **Density rules are pre-fill findings.** DCF.1a, DCF.1b, PL.8, Mx.4 and MT.3
  are density checks. Fill is inserted by the chip-level flow, so these markers
  are reported before fill.
- **Magic DF.8.** Magic now runs DF.8 (P-well enclosure of N-diffusion inside a
  deep N-well). Before this release the layers were undefined and the rule did
  not run. DF.8 flags foundry 7t5v0 standard cells placed in a DNWELL, because
  Magic resolves their LVPWELL/NWELL overlap as N-well. The foundry KLayout deck
  passes the same cells.

### Chip integration on both PDKs

`scripts/integrate_modules.py` takes `--pdk {gf180mcuD,sky130A}`. Wrapper and
LibreLane modes, and their limits, are in the [macro guide](macros.md#harden-and-integrate-on-both-pdks).

## Tool surface and limits

Use `scripts/mg tools flow.run` for the current CLI schema. A recipe of
`none` requests no electrical characterization. `ota` and `vref` require the
corresponding supplies, bias and analysis inputs; inspect their tool schemas
before treating a flow result as specification acceptance.

`spice_to_gds_with_checks` is the checked layout entry point. Its `all_pass`
requires clean Magic DRC, a passing dual-engine DRC verdict, matching LVS and
clean internal connectivity. Successful extraction, extracted simulation and
post-layout specifications remain additional gates.

MG checks net count and fanout against the tested range for each process.
For GF180, designs above 11 nets or a maximum net degree of 16 trigger
an advisory. A larger device count alone does not block validation.
Routability still depends on topology, geometry and available resources.

For local hierarchy, use `--top auto` for a single root or name the
subcircuit explicitly. See [portable SPICE](multi-pdk.md) for parameter
expansion and unit conventions.

### MOS dimensions and parallel devices

Use `mg pdk info --pdk gf180mcuD` to check terminals and dimensions for the
selected variant. The following ranges apply to core models in the shipped
profiles. Dimensions are in µm. Keep each result with its own PDK and deck.

| PDK | MOS models | Width per finger | Length | Gate count |
|---|---|---:|---:|---|
| GF180MCU-D | nfet_03v3, pfet_03v3 | 0.22–100 | 0.28–50 | nf |
| SKY130A | sky130_fd_pr__nfet_01v8, sky130_fd_pr__pfet_01v8 | 0.42–99.99 | 0.15–99.99 | nf |
| IHP SG13G2 and SG13CMOS5L | sg13_lv_nmos, sg13_lv_pmos | 0.15–10 | 0.13–10 | ng |

GF180 uses the bins in `sm141064.ngspice`. SKY130A uses the TT 01v8 bins
with an exclusive 100 µm upper edge. The IHP limits follow the valid model
range in `cornerMOSlv.lib`. Each centered channel needs both edges on the
5 nm manufacturing grid, giving a 10 nm step for W per finger and L.
A layout can still fail if the installed PCell changes the requested size.
See the [SKY130A guide](sky130.md) and [IHP guide](ihp.md).

For example, a GF180 transistor specified as follows has 20 fingers of
5 µm in each of four parallel copies. Its effective width is 400 µm.

```spice
.subckt wide D G VSS
XM1 D G VSS VSS nfet_03v3 W=100u L=0.5u nf=20 m=4
.ends wide
```

Use unitless microns for SKY130A and explicit SI suffixes for GF180 and IHP.
Choose a positive integer gate count so W divided by the count is legal.
The hybrid placer folds the resulting physical channels across rows when
appropriate. Changing m scales the effective width and leaves W per finger
unchanged. Automatic matching may skip a centroid if it would change an
explicit gate count. Choose compatible counts to enable a matched array.
