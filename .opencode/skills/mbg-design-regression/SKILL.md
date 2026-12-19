---
name: mbg-design-regression
description: Inspect preserved experiment results and compare them with new runs under outputs. Inventory actual artifacts and report only evidence-supported DRC, LVS, PEX and simulation status. This skill is read-only and never overwrites archived results.
license: Apache-2.0
compatibility: opencode
metadata:
  owner: huda
  project: microelectronic-block-generator
  status: experimental
---
<!-- GENERATED FILE — do not edit by hand. Source: .ai/skills/mbg-design-regression/SKILL.md. Regenerate with: python3 scripts/sync_agent_tools.py -->

# MG Design Regression

## Purpose

Owner: Huda. Read `experiments/results/` as preserved scientific evidence and
compare it with new work under `outputs/`. Driver portability changes do not
constitute rerunning or requalifying an archived circuit.

## When to Use

Before comparing runs, reporting a circuit's verification history, or selecting
an existing baseline. Read `experiments/README.md` and the relevant run report.

## When Not to Use

Do not generate layouts or run verification here. Use `mbg-spice-to-gds`,
`mbg-ic-verify` or `mbg-spice-sim` for those actions.

## Required Inputs

Repository-relative experiment or output paths and the intended comparison.
Reject absolute user paths and parent traversal. Never inspect secret files.

## Preconditions

Read `mbg-context-economy`. Discover the actual files; different experiments
have different layouts and artifact names. Keep GF180 and SKY130 evidence separate.

## Workflow

1. Read `experiments/results/RESULTS_SUMMARY.md` and the selected report.
2. Inventory source SPICE, GDS, layout metadata, DRC/LVS/PEX reports and simulation
   results. Some live under `final/` or `iterations/`; absence is not a pass.
3. Associate each claim with its exact artifact, PDK, source revision and run.
4. Compare circuit inputs, conditions, checker configuration and measured values.
   Record missing stages explicitly. Do not infer post-layout performance from
   PEX extraction alone.
5. Place any new comparison outputs under a distinct `outputs/` run directory.
   Never overwrite the baseline or archived scientific inputs and reports.

## Outputs

A concise inventory and comparison with `PASS`, `FAIL`, `PARTIAL`, `NOT RUN`
or `NOT AVAILABLE` labels and paths to the supporting reports.

## Failure Modes

Missing inputs, incompatible PDKs, unavailable checkers, incomplete reports,
stale absolute paths and incomparable test conditions must be reported explicitly.
Rewritten driver paths are not evidence that an experiment was reproduced.

## Validation

Success: select an existing reported experiment and tie each verification claim
to a real artifact. Failure: a missing report must yield NOT RUN or NOT AVAILABLE,
never PASS. This inspection has no simulation or filesystem mutation side effects.

## Dependencies

Huda owns circuit interpretation and simulation; Ahmad owns verification evidence.
Jabir owns experiment metadata and canonical agent definitions.
