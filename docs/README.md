# Documentation

Start with the repository [README](../README.md) for a supplied-netlist example.
Commands in these guides run from the repository root unless stated otherwise.

## Setup

- [Installation](setup/installation.md): native stages, tool versions and container setup.
- [Troubleshooting](setup/troubleshooting.md): interpreter, PDK, EDA and container issues.
- [Migration from MBG](setup/installation.md#upgrading-from-mbg)

## Design and verification

- [Isolation, BJT pins and output paths](guides/isolation-and-bjts.md): selectable GF180 isolation and `~/mg` workspaces.

- [Design flow](guides/design-flow.md): simulation, layout, extracted specifications and limits.
- [Bounded SPICE optimization and sign-off](guides/full-auto.md)
- [Guarded macros](guides/macros.md) and [qualification record](guides/macro-qualification.md).
- [Schematic workflow](guides/schematic.md) and [layout workflow](guides/layout.md).
- [sky130A support](guides/sky130.md): install, per-device status, flow results and known limits.
- [PDK updates](guides/pdk-updates.md): PDK release management, the updater, the timer and rollback.
- [Analog matching](guides/matching.md): circuit symmetry, shared isolation islands, dummy gates and what is not done yet.
- [Tool reference](TOOLS.md): generated CLI/MCP schemas.

## Development

- [Architecture](development/architecture.md): active modules and compatibility paths.
- [Contributing](development/contributing.md): ownership and review workflow.
- [AI interface](development/ai-interface.md): CLI/MCP clients and status semantics.
- [Agent setup](development/agents.md) and [extension authoring](development/agent-authoring.md).
