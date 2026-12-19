# Inspecting layouts with KLayout

The checked MG layout flow is described in [design flow](design-flow.md).
Use `scripts/mg layout generate` for generation and verification; these
notes cover manual inspection in the optional container environment.

## Open the generated layout

```bash
klayout path/to/layout.gds
```

Use the artifact path returned by the layout tool. In the IIC-OSIC-TOOLS
container, repository design libraries are mounted at `/foss/designs/libs`
from `projects/chipathon2026/designs/libs/` on the host. The full repository
is mounted at `/foss/mg`; these are different mount points.

The container's library-management plugin loads each GDS as a separate
library. Reload the library after creating or changing a GDS file so parent
cells show the updated geometry. A native KLayout session may require the
library plugin to be configured separately.

## LVS inspection

Put physical pin labels on the PDK's `metal{N}_label` layer. Match schematic
pin names and inspect the selected LVS deck's case handling. Set the substrate
net to the real ground name: the container's default `gf180mcu_gnd` is not
interchangeable with a design's `vss`, and substrate-net matching is case
sensitive.

For manual layout development, work on a separate schematic/layout copy and
verify small connected portions before adding more devices. Preserve the
complete source and final-design evidence; partial LVS is a development aid
and does not establish final-design equivalence.

A new manual edit invalidates earlier reports for that GDS. Re-run the
appropriate checks on the edited file before reporting success.
