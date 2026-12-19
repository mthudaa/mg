# Architecture

`src/mg` is the installed Python package. `scripts/mg`, `python -m mg` and
the `mg` executable dispatch through `mg.agent.cli`; the MCP server uses
the same registry in `src/mg/agent/registry.py`. CLI results follow the
`mg.result/1` envelope, while verbose logs stay with the run artifacts.

## Active layout path

`spice_to_gds_with_checks` in `pipeline.py` selects the DesignContext pipeline:
SPICE parsing, PDK resolution, context construction, analog placement, power
structures, grid routing, connectivity checks, port labels and physical checks.
Call this checked entry point through the agent tools; do not manually chain
placement, power and routing functions.

`legacy=True` selects the earlier shape-router implementation. The legacy
modules remain for compatibility callers and should not be removed without
reviewing their consumers.

| Area | Modules | Owner |
| :--- | :--- | :--- |
| Devices and topology | `spice_parser`, `design_context`, `pdk_profile`, `pdks/` | Huda |
| Placement | `placement_engine`, compatibility `placement` | Huda |
| Routing and power | `router`, compatibility `routing`, `power` | Huda |
| Physical checks | `connectivity`, `checks`, `drc`, `utils` | Ahmad |
| Simulation and metrics | `simulation`, `analysis`, `measure`, `specs` | Huda |
| CLI/MCP and experiments | `agent/`, `pipeline` | Jabir |
| Bounded orchestration | `flow`, `flow_runtime`, `search`, `full_auto` | Cross-owner review |
| Macro integration | `macro`, `macro_guardring`, `macro_transform`, `outputs`, `integrate` | Cross-owner review |

## Where to trace a change

| Symptom | First place to look | Invariant to check |
| :--- | :--- | :--- |
| A legal netlist raises a complexity warning | `netlist_check.check_netlist`, then `_netlist_metrics` and `_check_tested_ceiling` | Connectivity and counts use the same normalized nets. A ceiling warning alone does not reject the design. |
| A matched device moves away from its pin | `placement_engine.place` | Plan dummies and isolation before sizing slots in µm. Register pins and obstacles after the final move. |
| A hybrid pin has the wrong direction or a redundant wire | `hybrid._render`, then `_signal_direction` and `_draw_signal_spines` | Hybrid coordinates use nm. Coincident taps need a landing pad without a zero-length wire. |
| A layout candidate has unexpected RC data | `placement_opt/runtime.py` in `optimize` and `_record_pex` | Use full RC from the current candidate's directory. Only compare identified net pairs. |
| Netgen stops before comparison | `checks.run_lvs` | Check the prepared schematic, setup and subprocess report separately. Keep the original schematic intact. |
| An LDO sweep is incomplete | `measure.measure_ldo` | Compare requested and delivered points. Exclude unconfirmed DC samples from aggregates. |
| A macro passes preparation but has no sign-off report | `scripts/qualify_macro_integration.py` in `main` | Trace the run tag through implementation and evidence collection. Preparation alone does not run LibreLane. |

Use the [contributor checks](contributing.md#python-maintenance) before
running a physical regression. For a geometry-preserving refactor, compare
the same PDK, netlist, hints and extraction mode. A per-layer polygon XOR
detects geometric changes even when GDS timestamps differ. Check connectivity,
pin labels and extracted RC separately.

## Simulation and refinement

The agent `flow.run` handler runs a configured check/measure/layout/extracted-
measure recipe. `DesignFlow` and the full-auto wrapper add bounded search,
rollback and final packaging. The Python wrapper requires supplied SPICE,
numeric targets and measurement hooks. The default tuners use measured
heuristics. Circuit topology comes from the supplied netlist.

## Data and generated files

- `projects/ams8/` and `projects/ams_mcu8/` provide mixed-signal examples.
- `projects/chipathon2026/designs/` contains physical verification scripts.
- `~/mg/` holds new workspaces and standalone runs by default.
- `.ai/` holds canonical agent sources; platform adapters are generated.
- `.ai-memory/` holds ignored local working notes, not sign-off evidence.

The installer and tool launcher resolve the checkout rather than requiring a
particular personal directory. `pdk_profile` temporarily applies one PDK's
environment and restores it afterwards. Do not mix GF180 and sky130 results.
The sky130A support matrix is in the [sky130A guide](../guides/sky130.md).

See [design flow](../guides/design-flow.md), [macros](../guides/macros.md),
[agent authoring](agent-authoring.md) and [AGENTS.md](../../AGENTS.md) for
contracts and ownership boundaries.

## Historical routing boundary investigation

The following investigation is preserved from the earlier README. The counts
and pass statements describe that investigation, not a freshly tested checkout.

## 🧩 Complex Subcircuit Support

The reference blocks MG grew up on — an inverter, a ring oscillator, a 5T
OTA — are small and, more importantly, *regular*: each is built from one or
two distinct transistor sizes. A 12-MOS two-stage clocked comparator is
neither, and it found a real complexity boundary. What that boundary actually
was is worth stating plainly, because the obvious answers were wrong.

### Device count did not predict the failure

| Design | MOS | nets | max net degree | +rail taps | matched groups | distinct (W, L) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `rc_filter` | 0 | 3 | 2 | 5 | 0 | – |
| `inverter` | 2 | 4 | 2 | 6 | 0 | 2 |
| `ota_5t` | 5 | 8 | 4 | 8 | 1 | 2 |
| `ota_bb` | 5 | 9 | 4 | 8 | 2 | 1 |
| `ring_osc_3` | 6 | 5 | 6 | 10 | 0 | 2 |
| `vref_1v2` | 7 | 6 | 7 | 11 | 2 | 2 |
| `strongarm` | 11 | 10 | **12** | **16** | 2 | **1** |
| `cmp_2stage_clk` | 12 | 11 | **12** | **16** | 4 | **7** |

The 11-MOS StrongArm comparator has the *same* maximum net degree as the
12-MOS clocked comparator — 12 device terminals on `vdd`, 16 counting the
power-rail taps — and it passed throughout. Device count differs by one. What
separates them is the last column: every earlier design uses one or two
transistor geometries, and the clocked comparator uses seven. Heterogeneous
sizing produces heterogeneous tap rings and row heights, and it was that
floorplan in which some `body` terminals could find no legal via landing.

So **no scalar metric is a go/no-go predictor here**, and the regression is
built as coverage rather than as a threshold: reproduce the table with
`python tests/test_complexity_ladder.py --mode metrics`.

### What was fixed, and what generalises

| Root cause | Fix | Generalises to |
| :--- | :--- | :--- |
| A stranded terminal abandoned the **whole net** — so blast radius scaled with net degree, which scales with circuit size | `route_net()` returns a plan *and* a failure; reachable terminals stay routed, the net is not marked complete | Any high-degree net; both the via-landing and the congestion failure paths |
| The DRC predicate judged a **notch per polygon**, so a pin escape drawn on a device's own tap ring was rejected against pads that ring encloses | A same-net near-miss is legal only when the facing slot is covered by same-net metal the new shape merges with (exact rectangle cover) | Every device whose terminal sits on multi-polygon tap metal |
| One wire **width per net**, chosen before the layer was known | `_emit_segment` raises each segment to its own layer's minimum | GF180 top metal (MT.1 = 0.44 µm vs 0.28 µm); any non-uniform stack |
| The grid pitch multiplied the **widest layer's width by the widest multiplier** and added the largest spacing — a wire that exists on no layer | Per-layer pitch, from one function the router and the power rails both use | Any PDK whose layers do not share one rule |
| Notch filling looked only at **route segments**, so a route stopping short of its own net's rail via drop left a gap nothing could see | Segments are paired against their net's obstacle metal too, and no fill may overlap another net | Power rails, device tap metal, anything net-owned |
| `all_pass` read **Magic only**; a KLayout failure, or KLayout never running, still reported success | All four legs: Magic **and** the dual-engine sign-off verdict **and** LVS **and** internal connectivity | Every caller of the primary API |
| A port label fell back to an **arbitrary access point** when a net was unrouted — able to name a foreign node after a port and manufacture a false LVS match | Labelling is refused for a multi-terminal net with no routed geometry, and says so | Any design where routing does not complete |
| `missing_access` — a SPICE terminal that never got an access point — was computed, printed, and **left out of the gate** | Folded into `verification["clean"]` | Terminals dropped before routing ever sees them |

Also in the front end: `+` line continuations, `$` / `;` inline comments, and
PDK inference from device models when no `.lib` line is present — plus a
validation pass that refuses a transistor with no usable W/L, a truncated
instance line, or an unrecognised model, **by name**, before layout starts.

### Result

```text
12-MOS Two-Stage Clocked Comparator
  internal connectivity   CLEAN  (0 opens, 0 shorts, 0 missing access)
  Magic DRC               CLEAN
  KLayout DRC             CLEAN   (GF180 foundry deck)
  DRC sign-off            PASS
  LVS                     MATCH   (11 nets == 11 nets, 12 == 12 devices)
  PEX extraction          OK      (39 coupling capacitors)
```

No GDS was hand-edited, no rule deck weakened, no LVS rule relaxed, and the
reference SPICE is unchanged. All eight regression designs pass all four legs.

### Tested limits — and what is *not* claimed

- **Verified**: up to **12 MOS / 11 nets / max net degree 16**, on GF180MCU
  3.3 V, flat (single `.subckt`), 3 signal routing layers (met3–met5) over
  device metal on met1/met2, with differential-pair, current-mirror and
  matched-group constraints.
- **Not claimed**: hierarchical designs (nested `.subckt` are not flattened —
  the child's devices are not seen), `.param` expansion, case-insensitive net
  names, and anything above the tested device count. Larger blocks may well
  work; they have not been signed off here, and this table will say so when
  they are.

---
