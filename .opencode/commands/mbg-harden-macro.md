---
description: Harden a GF180 analog block with guard rings, physical pins and validated LibreLane macro deliverables.
agent: build
---
<!-- GENERATED FILE — do not edit by hand. Source: .ai/workflows/mbg-harden-macro.md. Regenerate with: python3 scripts/sync_agent_tools.py -->

Harden the analog block requested in `$ARGUMENTS`.

Read `mbg-harden-macro`, `mbg-agent-interface`, and AGENTS.md. Require a netlist
and identify the optional macro-config input; do not invent specifications.
Validate all paths inside the worktree and reject parent traversal and secrets.
Use `scripts/mg netlist check`, then `scripts/mg layout generate` with the
configuration. Inspect the layout and the macro interface/view manifest. Report
bundle validity, actual DRC/LVS/PEX, executed LibreLane integration, and extracted
specifications separately. Preserve the original DUT. Keep logs Git-ignored.
Do not call placement, power or routing functions manually. Never infer tapeout
readiness from files existing, `all_pass`, or an uncharacterized Liberty abstract.
