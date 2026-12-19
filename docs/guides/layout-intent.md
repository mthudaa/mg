# Layout intent: hints that steer placement and routing

A hints file is the agent's **layout intent**: which devices are matched,
mirrored and guarded, how nets are routed, and how power is distributed. MG
owns all of the geometry. The hints never change sizing or connectivity:
`w`, `l`, `nf`, `m`, `model` and terminals always come from the netlist, and a
hints file that tries to set them is rejected with `HINT_SPEC_OVERRIDE`.

The flow is adapted from TSUMIKI (Keio-CSG, arXiv 2612.03056). In TSUMIKI,
intent goes in, a compiler owns the geometry, the verifier checks the result,
and the agent repairs it in a bounded loop. MG expresses the intent as
declarative JSON instead of a sandboxed Python program, so the same file works
from the command line and over MCP.

```bash
scripts/mg layout plan     --design ota --hints hints.json   # compile only, seconds
scripts/mg layout generate --design ota --hints hints.json   # place, route, DRC, LVS, PEX
```

## Keys

### Floorplan keys

These keys hand the floorplan to the agent. When any of them is present, the
automatic symmetric floorplan, matched arrays and shared islands are switched
off, exactly as before this guide existed.

| Key | Shape | Effect |
| :--- | :--- | :--- |
| `rows` | `{dev: row}` | Row assignment; row 0 is on top. |
| `order` | `{row: [devs]}` | Left-to-right order; that row is not reshuffled. |
| `groups` | `[{kind, devices, name?, symmetric?}]` | Matching groups, used ahead of detected ones. |
| `array` | `[{devices, cols, gap}]` | Whole devices placed as a grid. |
| `fixed` | `{dev: {x, y}}` | Lower-left corner, applied last. An overlap it causes is reported, not fixed. |
| `wrap` | `{row: n}` | Splits one row into `n` stacked sub-rows. |
| `align` | `[{devices` or `group, ref, side, gap?, align?}]` | Moves a rigid block to `left`, `right`, `above` or `below` the bbox of `ref`, aligned `min`, `center` or `max`. Cycles raise `HINT_ALIGN_CONFLICT`. |
| `row_pattern` | `[{row, pattern, dummies?}]` | Finger-level interleave in one shared row. For example, `["M1","M2","M2","M1"]` is ABBA. Each name's count must equal its netlist `nf` × `m`. Exactly two devices per entry. |

### Intent keys

These keys leave the automatic analog placement on.

| Key | Shape | Effect and limits |
| :--- | :--- | :--- |
| `orient` | `{dev: "R0"\|"R180"\|"MX"\|"MY"}` | Device orientation. Plain MOS only. Not for members of a matched array or shared island (`HINT_ORIENT_UNSUPPORTED`). |
| `symmetry` | `{axis: "y", pairs: [[A, B]], self: [C]}` | Declared mirror pairs. They win over extracted symmetry wherever the two conflict, and extracted pairs for devices you did not mention are kept. The axis is vertical only. When a floorplan key is also present, a declared `symmetry` is ignored and the metric `symmetry_declared_ignored` is set. |
| `guard` | `[{devices, kind: "nfet"\|"pfet", margin?, width?}]` | One shared tie ring around the group, on the group's bulk net. Mixed bulks raise `HINT_GUARD_BULK`. The ring is not available for array, shared-island or deep-n-well members (`HINT_GUARD_UNSUPPORTED`). `width` is a minimum, because the ring is drawn at the PDK tap width. |

### Routing intent: `nets`

This section does not affect placement. Net names are case-sensitive.

| Field (`nets.<NET>.…`) | Effect |
| :--- | :--- |
| `width` | Wire width in µm. Clamped up to each layer's minimum, with the warning `NET_RULE_CLAMPED`. |
| `via_cuts` | n-cut via arrays built from the PDK cut rules. Where the larger pad does not fit, it falls back to fewer cuts with `NET_RULE_CLAMPED`. |
| `layers` | The routing layers this net may use, for example `["met3","met4"]`. |
| `priority` | Added to the router's net ordering. |
| `spacing` | Extra keep-out, in µm, from other nets' wires. |
| `waypoints` | `[[x, y, layer?], …]`, passed through in order. Coordinates use the placement frame shown in `layout plan`'s `layout.txt`. An unreachable point is the issue `ROUTE_WAYPOINT`. |

Two reserved sub-keys of `nets` are not net names:

- **`diff_pairs`**: `[{p, n, axis: "auto"|{x: µm}}]`.
  - Both nets route first, and `n` takes the mirror image of `p`'s route when it is legal.
  - Otherwise `n` routes independently, with the warning `DIFF_PAIR_ASYMMETRIC`.
  - `DIFF_PAIR_NOT_MIRRORED` means the terminals themselves are not mirror images, for example macro pins that are not symmetric.
  - Results are in `metrics.diff_pairs` (`symmetric`, lengths, `mismatch_um`) and `metrics.diff_pair_length_mismatch_um`.
- **`shield`**: `[{net, with, width?, gap?, layers?}]`.
  - Shield wires run on the adjacent track on both sides of each straight run of `net`. Each piece is stitched to `with`, which must be a ground or power net, or else discarded, so no floating metal is left.
  - Coverage is reported in `metrics.shields`, with the warning `SHIELD_PARTIAL` when it is incomplete.

### Power: `power`

`{rail_width, margin, drop_pitch, layer, ring: {sides: 2|4, width, layer}}`

- `sides: 2` is the default edge bus: VDD above the core and VSS below.
- `sides: 4` draws closed VDD/VSS rings around the core, with drops on every side.
- The values are also accepted through `--router` / `--config` for
  `layout generate`, `layout optimize` and `flow run`.

## Issues point at the line to change

Every rejected hint is an issue with a `HINT_*` code and a `ref`, a path into
the hints file such as `row_pattern[0].pattern`, `symmetry.pairs[1]` or
`nets.out.waypoints[0]`. Fix the entry at `ref` and run `layout plan` again.

| Code | Meaning |
| :--- | :--- |
| `HINT_SPEC_OVERRIDE` | The hints tried to set sizing or connectivity. Remove that key. |
| `HINT_INVALID`, `HINT_UNKNOWN_DEVICE` | Malformed value or unknown device. |
| `HINT_PATTERN_INVALID` | Wrong finger count, incompatible devices, or more than two devices in a `row_pattern`. |
| `HINT_ORIENT_UNSUPPORTED` | The device cannot be re-oriented (it is a passive, an array member or an island member). |
| `HINT_SYMMETRY_INVALID` | Unknown device, a device in two pairs, mismatched pair, or `axis: "x"`. |
| `HINT_GUARD_BULK`, `HINT_GUARD_KIND`, `HINT_GUARD_OVERLAP`, `HINT_GUARD_UNSUPPORTED` | Guard-ring problems. |
| `HINT_ALIGN_CONFLICT` | `align` cycle, a device moved twice, or a block aligned to itself. |
| `HINT_NET_UNKNOWN`, `HINT_NET_RULE_INVALID` | Unknown net or bad rule value. |
| `HINT_DIFF_PAIR_INVALID`, `HINT_SHIELD_INVALID`, `HINT_POWER_INVALID` | Bad `diff_pairs`, `shield` or `power` entry. |
| `ROUTE_WAYPOINT` | A waypoint could not be reached. |
| `HINT_OVERLAP` | `fixed` or `align` left devices overlapping. |
| `PIN_BLOCKED` | Warning: a terminal's access points are all buried. |
| `LAYOUT_STRIP`, `LOW_DENSITY` | Warning: quality metrics are out of range. |
| `CONSTRAINT_UNMET` | Warning: a declared pair is not mirrored in the GDS, or a guard ring is missing. |

## `layout plan`: compile only

`layout plan` validates the hints, generates the devices and places them, then
stops. It does no routing, DRC, LVS or PEX, and takes about 6 s for a 5-T OTA.
It writes:

- `layout.json` and `layout.txt`: the floorplan, in the coordinates that `fixed`
  and `waypoints` use.
- `pin_access.json`: the status of each terminal: `ok`, `lower_only` (the only
  access is on non-routing layers, so the router must via out) or `blocked`
  (with the blockers).
- `metrics.layout_quality`: active density, area ratio, aspect ratio, row count
  and the strip flag.

A plan does not draw macro rings, macro pins or power rails.

## Quality metrics and the constraint report

`layout generate` adds two things:

- **`metrics.layout_quality`**: active density, the bbox ÷ Σ device area ratio,
  the core aspect ratio, and strip detection (one row, at least 4 devices, aspect
  above `strip_aspect`).
- **`constraint_report.json`**, read back from the written GDS: the mirror error
  of every symmetry pair, the presence of every guard ring, and the diff-pair
  mismatch. It is summarised in `metrics.constraints`.

Thresholds live in each PDK profile under `layout_quality`. All of these are
warnings and never change a verdict. Sign-off is still the four legs: Magic
DRC, the KLayout deck, LVS and internal connectivity.

## The bounded intent-repair loop

An agent that drives a layout through intent runs this loop:

1. `layout plan`, then fix every `HINT_*` issue at its `ref`.
2. `layout generate`, then read the routing, DRC, LVS and `CONSTRAINT_UNMET`
   issues and edit the intent.
3. Repeat for **at most 5 intent rounds**. Record the round count and each
   round's hints file in `experiment.json`. If the layout has not converged,
   stop and report it as `PARTIAL` or `FAIL` with the remaining issues. Do not
   keep iterating.

## Example: 5-T OTA (`tests/netlists/ota_5t.spice`)

```json
{
  "symmetry": {"axis": "y", "pairs": [["XM1", "XM2"], ["XM3", "XM4"]]},
  "guard":    [{"devices": ["XM3", "XM4"], "kind": "pfet"}],
  "nets": {
    "out": {"width": 0.56, "via_cuts": 4},
    "diff_pairs": [{"p": "inp", "n": "inn", "axis": "auto"}],
    "shield":     [{"net": "vb", "with": "vss"}]
  },
  "power": {"ring": {"sides": 4}}
}
```

This file contains only intent keys, so the automatic symmetric floorplan and
the dnwell shared island for XM1/XM2 stay on. That is also why `orient` is not
used on XM1/XM2.

Measured on gf180mcuD on 2026-12-07, this file passes all four legs at 78.2 × 120.2 µm:

- `vb` shield coverage is 94%.
- `out` uses 4-cut vias.
- The 4-sided ring has 48 drops.
- The XM3/XM4 guard ring is present, and the symmetry error is 0.

The diff pair reports `DIFF_PAIR_NOT_MIRRORED` with a 21 µm mismatch, because
the default macro pins put `inp` and `inn` on opposite edges at different
heights. Give them mirrored pins through `--macro-config` (for example, `inp`
on E and `inn` on W at the same height) and `n` takes `p`'s mirrored route; in
one run the mismatch was 1.5 µm.

## Interactive placement for CLI and MCP

The `layout.edit` tool (MCP `layout_edit`) compiles one placement revision per call.
Huda owns placement, Jabir owns the agent interface and Ahmad owns verification.
Supply a netlist or design workspace. Keep the PDK, isolation, placement, router
and macro options consistent across calls. Use a new initial call after changing
the baseline. The tool writes a new run directory and leaves earlier revisions intact.

```bash
net=tests/benchmarks/gf180/ota_5t.spice
base=$(scripts/mg layout edit "$net" --isolation dnwell | jq -er '.artifacts.hints')
rev=$(scripts/mg layout edit "$net" --isolation dnwell --hints "$base" \
  --edits '{"move":{"XM1":{"dy":-1}},"lock":["XM5"]}' | jq -er '.artifacts.hints')
scripts/mg layout generate "$net" --isolation dnwell --hints "$rev" --pex-mode 3
scripts/mg layout optimize "$net" --isolation dnwell --hints "$rev" --max-candidates 5
```

In MCP, pass the same JSON object as `edits` and the prior `artifacts.hints`
path as `hints`. The operation order is unlock, move, lock. For example,
`{"unlock":["XM5"],"move":{"XM5":{"y":-1}}}` releases XM5 and sets its
absolute slot Y to −1 µm. A move accepts absolute `x` and/or `y`, or relative
`dx` and/or `dy`. Deltas must follow the manufacturing grid. Omitted axes stay
unchanged. Slot origins include isolation and guard spacing. Physical device
boxes in `layout.json` may start further inside the slots. All coordinates
here precede final macro translation.

- Inspect `metrics.slots`, `fixed_x`, `rigid_groups`, `locked` and `grid_um`
  before moving. A move of one member translates its whole rigid unit.
  Arrays retain their finger pattern and shared isolation islands stay together.
  A locked member prevents translation of its unit. Existing `fixed` hints
  are permanent for that baseline. Interactive revisions preserve the original
  symmetry axes and disable automatic channel widening. They support GF180
  `auto` and `dnwell`. Unified deep wells can reposition neighboring slots
  after planning and are excluded.
- Inspect `placement.svg` for numbered slots, device outlines and pin access.
  The colors reflect terminal-level access. Consult `pin_access.json` for
  terminals with no access point. `placement.json` includes individual pin
  positions and per-net estimates. GF180 estimates use terminal medians,
  horizontal M2 and vertical M3 half-perimeter spans and nominal 0.28 µm
  technology LEF wire coefficients. They omit vias, detours, fringing,
  coupling, pads, device capacitance and power. Other PDKs report estimates
  as unavailable.
- Unknown names, illegal moves, split groups and slot overlaps fail the edit.
  A changed baseline raises `HINT_EDIT_STALE`. Reuse the last successful
  revision to retry. A successful edit establishes placement only. Check
  routing, both DRC engines, LVS, full-RC extraction and post-layout behavior
  separately. The optimizer exports `artifacts.selected_hints` for a selected
  interactive placement, including a retained baseline. Check the optimization
  report for improvement and physical gates before reopening the selection.
