<!-- GENERATED FILE — do not edit by hand. Source: .ai/manifest.json, .ai/skills/**, .ai/workflows/** (via scripts/sync_agent_tools.py). Regenerate with: python3 scripts/sync_agent_tools.py -->

@AGENTS.md

## Claude Code Adapter for Microelectronic Block Generator

This section is generated. Shared project rules live in AGENTS.md above (Claude Code does not read AGENTS.md natively, hence the `@AGENTS.md` import); this section adds the Claude-Code-specific inventory of generated skills and commands.

### Local memory, logs and human authorship

Read `.ai-memory/README.md` when present; it is optional local context,
ignored by Git. Follow AGENTS.md for memory updates and keep all AI
session logs, transcripts and traces in ignored locations. Never
force-add them. Do not add AI GitHub collaborators, bot commit identities,
AI co-author trailers or generated-by signatures to commits or PRs.
Preserve required AI model/prompt metadata in scientific experiments.

### Generated skills (`.claude/skills/`)

- `mbg-agent-interface` — Operate MG on supplied circuit inputs using CLI or MCP. Check netlists, run simulations, plan placement, generate layouts and inspect verification results.
- `mbg-ai-experiment-audit` — Audits an MG AI-assisted analog-design experiment record for reproducibility, prompt independence, bounded LLM refinement, artifact completeness, AI metrics, and evidence-based results. Use this skill when reviewing experiment.json, generated SPICE, GDS, simulation outputs, or DRC/LVS/PEX reports for an AI experiment. Do not use it to modify analog-design, simulation, routing, or verification implementations.
- `mbg-context-economy` — How to work in this repository without burning the context window - resolve the repo from $MG_ROOT instead of searching $HOME, read a file once at the right granularity, never poll git state, and climb the verification ladder cheapest-first instead of re-running the whole flow. Use at the start of any multi-step task in this repo, and whenever a session starts feeling slow or repetitive. Do not use it to decide what a design should be - it governs how you gather information, not what you conclude.
- `mbg-design-regression` — Inspect preserved experiment results and compare them with new runs under outputs. Inventory actual artifacts and report only evidence-supported DRC, LVS, PEX and simulation status. This skill is read-only and never overwrites archived results.
- `mbg-extension-authoring` — Creates or reviews canonical agent skills and workflows under .ai/, plus OpenCode-only custom tools under .opencode/tools, for the Microelectronic Block Generator repository. Use this for authoring or reviewing SKILL.md files, .ai/workflows entries, or .opencode/tools/*.ts files. Do not use it for analog design, simulation, routing, DRC, LVS, or PEX implementation.
- `mbg-harden-macro` — Generate versioned analog, digital and mixed-signal IP for GF180, SKY130 and IHP SG13. Verify SPICE macros, implement RTL with native standard cells and check timing and functional evidence.
- `mbg-ic-verify` — Runs DRC, LVS, and PEX physical verification for GDSII layouts using Magic and netgen, with automatic port-order fixing for LVS. Use when the user asks to "run DRC", "check LVS", "extract parasitics", "verify layout", "run pex", or otherwise wants post-layout verification of an existing GDS under GF180MCU or sky130A (`--pdk sky130A`). Do not use it to generate layout (use mbg-spice-to-gds) or to run SPICE simulation.
- `mbg-pex-aware-flow` — Run pre-layout and PEX-aware post-layout checks on a supplied SPICE circuit with explicit performance targets.
- `mbg-placement-debug` — Inspects analog device placement — matching groups, symmetry constraints, device bounding boxes and overlap, pin access points, reserved zones, routing channels, congestion, and the placement-routability feedback loop. Use when a layout's device placement looks wrong, a net cannot find a routable path, or you need to explain why the placer chose a given floorplan. Do not use it to change the router or to generate a new layout end to end.
- `mbg-repo-analysis` — Maps the Microelectronic Block Generator repository, traces the active execution path from a design script to the layout pipeline, separates active implementations from legacy code kept only for backward compatibility, and analyzes SPICE netlists (devices, nets, terminals, connectivity). Use before modifying or debugging any core module, or when asked what a design script actually calls. Do not use it to generate layout, run verification, or modify implementation — this skill is read-only.
- `mbg-routing-debug` — Traces nets, inspects vias and metal-layer usage, and detects shorts, opens, and route conflicts using the DesignContext grid router and internal connectivity checker. Use when a route failed, a net looks shorted or open, or you need to verify physical connectivity against the SPICE netlist before external DRC/LVS signoff. Do not use it to change the router implementation or to run external Magic/netgen signoff — that is mbg-ic-verify.
- `mbg-setup` — Sets up this repository on a new machine — the Python environment, the GF180MCU PDK, the EDA tools (Magic, netgen, KLayout), the shell integration in $HOME/.mg, and the OpenCode / Claude Code / Codex agent integrations, repo-scoped or for the whole user account — then verifies the result. Use when someone has just cloned the repository, when imports fail, when the PDK or EDA tools cannot be found, when `mg check` or a `/mbg-*` command does not work, or when a teammate asks how to install. Do not use it to design or verify a circuit.
- `mbg-spice-sim` — Runs ngspice simulations for analog blocks in this repository and turns the raw output into readable data, using mg.simulation (run_spice, raw_to_csv, parse_dat). Use when the user asks to simulate a netlist, measure gain, bandwidth, delay or offset, sweep corners, or compare pre-layout against post-layout behaviour. Do not use it to generate layout (use mbg-spice-to-gds) or to run DRC, LVS or PEX (use mbg-ic-verify).
- `mbg-spice-to-gds` — Converts a SPICE subcircuit netlist into GDSII with physical checks using the DesignContext analog engine and four PDK adapters, via the single entry point spice_to_gds_with_checks(netlist). Use when the user asks to generate GDS from SPICE, convert a netlist to layout, "layout my circuit", or "spice to gds" for GF180MCU, sky130A, SG13G2 or SG13CMOS5L. Do not use for manual step-by-step placement/routing, simulation-only tasks, or verification-only tasks on an already-built GDS (use mbg-ic-verify for that).
- `mbg-voltage-reference` — Characterize a supplied GF180 voltage-reference netlist across temperature, supply, corners and bias current using the MG measurement recipe.

### Generated commands (`.claude/commands/`)

- `/mbg-ams-mcu` — Execute the GF180MCU D mixed-signal MCU gates with separate physical, converter and system evidence.
- `/mbg-harden-macro` — Harden a GF180 analog block with guard rings, physical pins and validated LibreLane macro deliverables.
- `/mbg-install` — Set up this repository for AI-agent use — Python, PDK, EDA tools, the $HOME/.mg shell integration, then the OpenCode / Claude Code / Codex integrations, repo-scoped or user-wide — and verify the result.
- `/mbg-new-command` — Scaffold a new canonical MG workflow under .ai/workflows using the project authoring standard, then resync all platform adapters.
- `/mbg-new-skill` — Scaffold a new canonical MG skill under .ai/skills using the project authoring standard, then resync all platform adapters.
- `/mbg-review-ai-experiment` — Review an MG AI experiment for reproducibility, bounded refinement, artifact completeness, metrics, and evidence-backed status.
- `/mbg-review-extension` — Review an MG agent extension (skill, workflow, or OpenCode tool) against the project authoring and safety rules.
- `/mbg-setup-env` — Create or repair the Python environment, EDA tools and shell integration for this repository, and report exactly what is installed, what is missing, and what the PDK looks like.

### Keeping this in sync

```bash
python3 scripts/sync_agent_tools.py          # regenerate adapters + project index
python3 scripts/sync_agent_tools.py --check  # CI: fail if adapters are stale
python3 scripts/validate_agent_integrations.py  # validate the result
./install.sh --stage agents                     # setup / refresh Codex
```

### Tools

Design stages are tools, not Python snippets: `scripts/mg tools` lists
them, every call prints one JSON envelope, and the same tools are
registered as the project MCP server `mg` (`.mcp.json`). See
`docs/TOOLS.md` and the `mbg-agent-interface` skill.
