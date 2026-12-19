# Routing layer configuration

One `router` object controls layout generation, placement optimization and flow
runs. Defaults are:

```json
{
  "device_connection_layers": ["met1", "met2"],
  "routing_layers": ["met2", "met3", "met4", "met5"],
  "access_layer": "met3",
  "supply_rail_layer": "met5"
}
```

`device_connection_layers` controls added lateral device connections and short
pin escapes. General maze routing uses `routing_layers`. The two sets can
overlap: M2 is available for both purposes, subject to device obstacles and
spacing checks. `access_layer` is their handoff to the routing grid; it must
belong to the general set. It defaults to M3 when available, otherwise the
lowest general layer. Supply rails use `supply_rail_layer`; automatically
assigned supply pins follow it. Explicit macro pin overrides remain explicit.

Native cell internals are preserved. For example, the GF180 MIM capacitor
still has M4/M5 plates and M3 ports. If its port lies outside the selected
local range, a via at the port transitions to an allowed local escape layer.
The one exception is a port inside a keep-out that forbids every net on that
escape layer: the Metal2/Metal3 MIM (see [mim-m2m3.md](mim-m2m3.md)) keeps all
Metal2 out of a 1.2 um halo around its plate (MIM.1), so its Metal3 ports
escape on Metal3.
Required via stacks include intermediate metal pads. Physical macro/rail pin
access is interface geometry, separate from local device escapes. This policy
is not a blanket prohibition on all other metal inside fixed devices or
explicitly overridden interface pins.

## CLI

Use RouterConfig overrides directly:

```bash
scripts/mg layout generate tests/netlists/inverter.spice \
  --router '{"device_connection_layers":["met1","met2"],"routing_layers":["met2","met3","met4"],"supply_rail_layer":"met4"}'
```

The same `--router` argument works with `layout optimize` and `flow run`.
Layer names accept `met1` or `M1` notation. Each list must be nonempty, unique
and contiguous; unavailable PDK layers and unknown router option names fail
explicitly. A valid policy can still be unroutable for a particular placement;
connectivity, DRC, LVS, macro and extraction gates remain mandatory.

## Design JSON

A reusable example is `examples/configs/routing-m4.json`:

```bash
scripts/mg layout generate tests/netlists/inverter.spice \
  --config examples/configs/routing-m4.json
scripts/mg layout optimize tests/netlists/inverter.spice \
  --config examples/configs/routing-m4.json --max-candidates 2
scripts/mg flow run tests/netlists/inverter.spice \
  --config examples/configs/routing-m4.json --recipe none
```

`--config` accepts an inline object or a repository-relative JSON path. Absolute
paths, parent traversal, paths escaping through symlinks and secret files are
rejected. The file can contain `{"router": {...}}` or
`{"layout": {"router": {...}}}`. Flat routing keys under `layout` are also
supported. Explicit `--router` values override the file field by field; lists
are replaced as a whole.

New workspaces save an editable `design.json` automatically:

```bash
scripts/mg design init routing-demo --netlist tests/netlists/inverter.spice \
  --config examples/configs/routing-m4.json
scripts/mg layout generate --design routing-demo
scripts/mg flow run --design routing-demo --recipe none
```

Without `--config`, commands using `--design` read that workspace's
`design.json` when present. An explicit `--config` replaces workspace defaults,
and `--router` has final precedence. Existing workspaces without the file use
the new defaults. These overrides affect the current run; they do not rewrite
the workspace file.

## Python and evidence

Pass `RouterConfig(...)` as `router_config=` to
`spice_to_gds_with_checks`. The existing explicit `rail_layer=` argument takes
precedence over the policy without mutating the caller's config.
`DesignPoint.layout` accepts a nested `router` object and existing flat routing
keys. Optimizer Python calls use the same object as `router={...}`.

Layout tool metrics expose the effective `routing_policy`. Optimizer candidate
records preserve it, and flows include it in their layout-stage metrics.
Generation still uses the checked pipeline and rebuilds power structures and
output views for the selected layers. No policy change implies successful
extracted electrical performance without a supplied specification and its
measurement evidence.

## Metal1-4 coverage

Run `scripts/qualify_m4only_routing.py` with the supplied GF180 netlists.
Place additional designs in subdirectories of `tests/netlists_extra/`.
The script substitutes Metal2/Metal3 MIM models in run-local copies.
A pass requires Magic and KLayout DRC, LVS, clean internal connectivity,
and zero Metal5 polygons in the hierarchy. See the generated summary for
excluded inputs and their reasons.
