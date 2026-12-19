# Schematic capture with Xschem

These library conventions apply to manual Xschem work alongside MG. For
SPICE-driven layout, use the [checked design flow](design-flow.md).

## Library organization

Keep a library/cell/view hierarchy rather than putting every schematic and
symbol in one directory. In the container, `/foss/designs/libs` maps to
`projects/chipathon2026/designs/libs/` in the repository.

```text
libs/
  core_analog/
    ota_5t/
      ota_5t.sym
      ota_5t.sch
      ota_5t.gds
      ota_5t.spice
    unit_nmos/
      unit_nmos.gds
  tb_analog/
    tb_ota_5t/
      tb_ota_5t_dc.sch
      tb_ota_5t_tran.sch
```

Each directory under `libs/` is a library, each child is a cell, and the
files inside are views. Keeping schematic, symbol, netlist and layout views
in the same cell directory makes their relationship easier to review.

## Netlisting and LVS

Check exported model names, terminal order, body connections and dimension
units against `scripts/mg pdk info`. Finger-width conventions depend on the
symbol/netlister and device model. The earlier Xschem notes interpreted
`w=6u nf=2` as total width 6 µm split into two 3 µm fingers; confirm the
actual exported PDK call before applying that interpretation to MG sizing.
Compare against extracted widths rather than relying on the symbol display.
