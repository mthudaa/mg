# Metal2/Metal3 MIM capacitor (foundry MIM option A)

`cap_mim_1f0_m2m3_noshield`, `cap_mim_1f5_m2m3_noshield` and
`cap_mim_2f0_m2m3_noshield` are drawn natively by
`spice_to_gds_with_checks(netlist)`, like the Metal4/Metal5 MIM. Use them when
Metal5 is not allowed (for example a Tiny Tapeout GF180 tile) or when a
Metal4/Metal5 plate is not wanted. Nothing needs to be installed, patched or
monkey-patched.

```
XC1 vout vss cap_mim_2f0_m2m3_noshield c_width=22u c_length=22u
```

Parameters are handled exactly as for the M4/M5 MIM: the plate is square with
edge `max(c_width, c_length)`; the minimum is 5 um (25 um^2, MIM.8a) and the
maximum 100 um (10000 um^2, MIM.8b — use capacitors in parallel beyond that).
A worked example is `tests/netlists_extra/rc_filter_m2m3.spice`.

## What is generated

`mg.passives.mim_cap_m2m3`, bottom to top: Metal2 bottom plate, FuseTop
(GDS 75/0, the top plate) with CAP_MK (117/5), a Via2 sea inside FuseTop,
Metal3 strap. The bottom plate is contacted by a Via2 column in the Metal2 ring
outside FuseTop. Both terminals (`p` top plate, `n` bottom plate) leave on
Metal3 pads on opposite sides; the cell is symmetric about the plate.

Every constant is a number in the installed deck
`libs.tech/klayout/tech/drc/rule_decks/mim_a.drc` (and
`tests/test_mim_m2m3_geometry.py` re-reads the file and fails if one drifts):

| Rule | Deck line | Value | Used for |
|---|---|---|---|
| virtual plate | 26 | FuseTop + 1.06 um, clipped to Metal2 | MIM.1 and MIM.3 reference |
| MIM.1 | 31 | 1.2 um | unrelated Metal2 to the virtual plate (router keep-out) |
| MIM.2 | 41 | 0.4 um | Metal2 encloses a bottom-plate Via2 |
| MIM.3 | 54 | 0.6 um | virtual plate encloses FuseTop (Metal2 extends 1.10 um) |
| MIM.4 | 64 | 0.4 um | FuseTop encloses a top-plate Via2 |
| MIM.5 | 75 | 0.4 um | FuseTop to the bottom-plate Via2 |
| MIM.6 | 82 | 0.6 um | plate to plate (placer gap is 1.5 um) |
| MIM.7 | 87 | 0 um | CAP_MK covers FuseTop (drawn 0.2 um beyond) |
| MIM.8a / 8b | 94 / 101 | 25 / 10000 um^2 | size limits |
| MIM.9 | 108 | 0.5 um | Via2 spacing in the top plate (pitch 0.76 um) |
| MIM.10 | 115 | none | no Via1 on the plate: a Metal2 keep-out forbids Via1 landings |

The three models are drawn identically: the layout carries no density marker.
The foundry LVS deck selects the density per run with a `MIM_CAP` switch
(`klayout/tech/lvs/rule_decks/mimcap_extraction.lvs:20-40`), and MG does the
same by naming the extracted device after the schematic's model. One layout may
therefore use only one M2/M3 model.

## Routing

An M2/M3 capacitor gets a `mim_keepout` zone on **Metal2**, centred on the
plate and `1.2 - 0.04 um` beyond its edge (the plate overshoots the virtual
plate by 0.04 um). Like the M4/M5 zone it blocks every net, the owner's
included, and it covers the Metal2 landing pads of vias, so no Via1/Via2 of
another net lands near the plate. Terminals inside the zone escape on Metal3
(`GridRouter._escape_layer`); everything else about routing is unchanged. No
post-hoc repair of Metal2 is needed.

The same zone also forbids **Metal4** (and therefore every Via3 landing pad):
variant D, the deck Tiny Tapeout's precheck runs, reads Metal4 that touches
FuseTop as an option-B bottom plate and adds MIMTM.1 and MIMTM.10 (Via3 on it)
to the MIMTM.3 it reports for any M2/M3 plate. With the zone, the top plate
leaves the footprint on Metal3 and the variant-D deep run reports MIMTM.3
only (checked on `rc_filter_m2m3`, `pll_lf`, `vco_stage_c`, `ring3_c` with
Metal1-4 routing). Variant F is unaffected. Cost: Metal4 is not available
across the plate and its 2.3 um halo.

### Metal1-4 only (no Metal5)

A tile that forbids Metal5 needs `routing_layers=[met2,met3,met4]` and
`supply_rail_layer=met4`:

```bash
scripts/mg layout generate tests/netlists_extra/rc_filter_m2m3.spice \
  --router '{"routing_layers":["met2","met3","met4"],"supply_rail_layer":"met4"}'
```

With an M2/M3 capacitor the layout then contains no Metal5 (the M4/M5
capacitor itself necessarily has Metal5 plates). The four designs
`rc_filter_m2m3`, `pll_lf`, `vco_stage_c` and `ring3_c` pass Magic DRC, KLayout
variant F deep and flat, LVS, connectivity and PEX on both default and
Metal1-4 routing .

Getting there fixed three defects of the same-net slit fill
(`router._same_net_notch_fills`), which closes spacing slits between two
conductors of one net. None is specific to the capacitor, but the capacitor's
large Metal3 pads exposed them:

* a via landing pad beside device metal of its own net (pll_lf: pad 0.13 um from
  the cap pad) was never paired with it, because only route segments were; via
  pads are now paired with the net's other metal;
* two shapes of one net facing each other over less than the minimum width
  (vco_stage_c Metal2: 0.16 x 0.02 um) got a sliver fill that violated the width
  rule; such a corner slit now gets a block of the minimum width reaching the
  minimum width into each shape, on the manufacturing grid, only if it keeps the
  layer spacing to every other net (the geometry was measured against the
  foundry deck);
* two perpendicular fills left a 0.05 x 0.05 um closed hole between them
  (ring3_c, M4/M5); such a hole is now closed.

The landing grid phase was not the cause: the router lands correctly; the
slits arise from where the grid places a via pad relative to device metal, and
the fill is the router's mechanism for them.

## Verification

Only for a layout that contains an M2/M3 plate (detected from the GDS: FuseTop
with Via2 inside and Metal2 under it). Layouts without one are verified exactly
as before.

| Stage | What MG does | Where it is recorded |
|---|---|---|
| Magic DRC, extraction, PEX | loads a run-local copy of the Magic technology with the patch `gf180-mim-m2m3`: Metal2-plane types `mimcap2`/`mimcc2`, Via2-in-FuseTop contact, the M4/M5 `mimcap` restricted to plates not over Metal2, and `device csubcircuit <model> *mimcap2 *m2` | `<run>/magic_compat/{gf180mcuD.tech,macro.magicrc,provenance.json}`; result key `compatibility` of `drc`, `lvs`, `pex` (`patch`, `original_sha256`, `patched_sha256`, `model`, `model_source`, `installed_pdk_modified: false`) |
| netgen LVS | the per-run `lvs_custom_setup.tcl` gains `lappend devices <model>` | `<run>/magic_compat/netgen_provenance.json`; `lvs["netgen_compatibility"]` |
| KLayout foundry deck | `run_drc.py --variant=F` (MIM option A, 6LM, 9K), run **deep and flat**; both must be clean | `drc_signoff.results[klayout].deck_config` |

It composes with the existing `gf180-native-nbase-missing-nwell` patch (both
are listed in `patches`). The installed PDK is never modified; PEX runs Magic
through a wrapper script in the run directory because `iic-pex.sh` hard-codes
the installed rcfile.

### Why variant F, and why never D

The shipped deck variants are A (3LM, 30K, MIM A), B..E (MIM B) and F (6LM, 9K,
MIM A) (`run_drc.py:27-33`). MIM option B, used by variant D, requires FuseTop to
be enclosed by Metal4 (`mim_b.drc:26,54-57`), so **every** Metal2/Metal3 plate
fails MIMTM.3 on variant D. MIM option A with four or more metals exists only as
variant F, so that is the configuration used; `deck_config` says so on every
verdict, with the variant, MIM option, metal level, modes, runner hash and the
sentence "NOT a variant D / MIM option B verdict".

### Magic DRC of the M2/M3 MIM

The run-local Magic technology (`mim_m2m3._patch_drc`, applied only to a layout
that has an M2/M3 plate, never to the installed PDK) adds these option-A rules.
Contact rules are checked 0.01 um tighter than drawn (Magic's contact types are
0.01 um larger per side; the installed M4/M5 rules do the same with 390/480).

| rule | Magic check |
|---|---|
| MIM.1 | other Metal2 within 1.2 um of the virtual plate (Metal2 within 1.06 um of FuseTop; polygon that carries the plate excluded) |
| MIM.2 | Metal2 encloses a bottom-plate Via2 by 0.4 um |
| MIM.3 | Metal2 around FuseTop is at least 0.6 um wide |
| MIM.4 | FuseTop encloses a top-plate Via2 by 0.4 um |
| MIM.5 | FuseTop is at least 0.4 um from a bottom-plate Via2 |
| MIM.6 | unrelated FuseTop shapes at least 0.6 um apart |
| MIM.8a | FuseTop area at least 25 um^2 |
| MIM.10 | no Via1 under FuseTop |

Not checked by Magic, KLayout only: MIM.7 (CAPM outside CAPDEF is not
recognised as a capacitor at all, so there is no type to check), MIM.8b (Magic
has no maximum-area rule; the generator refuses plates above 10000 um^2),
MIM.9 (Magic's contact input merges Via2 closer than 0.52 um, so no pair can
appear closer than 0.5 um) and MIM.11 (shared bottom-plate area).
`tests/test_mim_m2m3_magic_drc.py` shows a clean generated cap, a violating GDS
per rule and the exactly-at-the-limit cases.

What the verdict does not mean:

* It is not a variant D verdict. Tiny Tapeout's precheck runs the GF180 deck as
  variant D, MIM option B, deep mode (`variant: "gf180mcuD"`, `run_mode: "deep"`
  in its `klayout_gf180mcuD_rule_deck`), so **it would still report MIMTM.3 for
  an M2/M3 plate**. Whether a tile with such a capacitor is accepted there is
  that flow's decision; MG does not claim it.
* F treats Metal5 as an intermediate metal (6LM) rather than as the top metal of
  a 5LM stack. A layout that uses only Metal1..Metal4 is judged identically
  except for top-metal rules that no shape reaches; one that uses Metal5 is
  judged by rules that are not the 5LM top-metal rules. Constrain the router
  (`routing_layers`, `supply_rail_layer`) to Metal4 when Metal5 is forbidden.
* The installed Magic technology has option B rules only. The run-local
  `gf180-mim-m2m3` patch adds the option-A rules Magic can express (next
  section); the KLayout variant-F deck stays the sign-off authority.
* PASS means the extracted layout matches the schematic and the foundry deck is
  clean in that configuration. It is not a tapeout statement: the extracted
  design must still meet its specifications (see the project tapeout gate).

### Rejected in preflight

* M2/M3 and M4/M5 MIM in one netlist (`MIM_MIXED_STACKS`): no single deck
  configuration signs off both (option A needs variant F, option B variant D).
  A GDS that mixes them is refused at verification as well.
* More than one M2/M3 model in one netlist (`MIM_MIXED_DENSITY`).
* An M2/M3 plate below 5 um or above 100 um (`MIM_SIZE`).

Simulation has none of these restrictions.

## Limits

Check the PDK option and capacitor model before changing the routing stack.
See [Metal1-4 coverage](routing-policy.md#metal1-4-coverage) for a runnable check.
