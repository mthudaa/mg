# Placement, area and route controls

The same options are available in the CLI and MCP. Use snake case for MCP
fields, for example `optimize_area`. The generated tool reference lists
the accepted inputs for each backend.

## Start with the actual footprint

MG no longer adds whitespace to enforce a width-to-height ratio. A fixed
macro outline must still fit its geometry. Use `metrics.final_outline`
to inspect the GDS width, height, area and aspect ratio. The compatibility
field `within_limits` is null when no limits apply. An optional DesignContext
optimizer window applies only to that search.

Blanket deep N-wells are off by default. Explicit isolation remains available.
A body that requires its own domain still needs a suitable well and contacts.
Unsupported isolation is reported instead of shorting the body to a rail.

## Compare resistor orientations

```sh
mg layout generate tests/netlists/rc_filter.spice --pdk gf180mcuD --optimize-area --wait-s 600
mg layout optimize tests/netlists/ihp/resistors.spice --pdk ihp-sg13g2 --objective area --wait-s 600
```

The Hybrid area search compares the adaptive baseline with horizontal and
native resistor banks. It checks the final GDS after routing, connectivity,
dual DRC, LVS and full RC extraction. A matched group rotates together,
including its edge dummy units. The returned artifacts belong to the
selected layout. Inspect `artifacts.area_search` for the candidates, their
orientations and reasons for rejection. Equal area retains the baseline.
For a specific resistor in DesignContext, use `--hints '{"orient":{"XR1":"R90"}}'`.
A quarter turn swaps the reserved footprint. It does not exchange electrical
width and length. Protected members of a rigid group cannot turn individually.

## Preserve manual placement

In DesignContext use `hints.fixed` in micrometres for explicit slot origins.
An overlap is an error. For a Hybrid design with isolated bodies use
`layout plan` with `routing_style: "adaptive_hv"`, a complete `placement_order`
list and `manual_row_width_nm`. MG folds at the requested row width while
preserving bundles and tap reach. Inspect the plan and supply `unit_centers_nm`
as a map of physical unit names to integer centre coordinates from the plan.
Include each dummy and finger. MG rejects a different placement at generation.

For assemblies with generated RF components use `--component-slots @slots.json`.
Each entry is an absolute GDS instance transform, for example
`"XL1": [120000, 80000, "R0"]`. Include every instance, the active core
and any clamps in the final assembly. Use `R0` for the upper row and `MX`
for the lower row. Coordinates must follow the 5 nm grid. The parent routes
in the gap between the rows. Internal core layout remains automatic.

## Lock a routing segment

```sh
mg layout generate tests/netlists/inverter.spice --pdk gf180mcuD --pex-mode 3 \
  --hints '{"nets":{"out":{"lock_path":true,"waypoints":[[5.1,28,"met3"],[5.1,32,"met3"]]}}}'
```

Consecutive points change only one coordinate or one adjacent layer. A
blocked leg fails. The router still connects the ends to the terminals.
Check `metrics.net_rules_applied` for snapped coordinates, via transitions
and continuous coverage of every required leg.

## Interpret extracted balance

Professional mode reports `internal_pair_rc` for differential MOS branches
identified uniquely in the schematic and extracted network. Internal R
is the maximum terminal-to-terminal effective resistance. Internal C
counts discrete capacitors crossing the conductor boundary. This differs
from port-to-terminal R. Ambiguous nodes remain unavailable. A mismatch
of 2% or more fails this diagnostic. Electrical simulation, EM coupling
and physical verification each require their own evidence.
