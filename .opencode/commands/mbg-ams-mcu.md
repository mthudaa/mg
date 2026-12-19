---
description: Execute the GF180MCU D mixed-signal MCU gates with separate physical, converter and system evidence.
agent: build
---
<!-- GENERATED FILE — do not edit by hand. Source: .ai/workflows/mbg-ams-mcu.md. Regenerate with: python3 scripts/sync_agent_tools.py -->

Upgrade or qualify the mixed-signal MCU project described in `$ARGUMENTS`.

Owner: Jabir (agent orchestration). Dependencies: Huda (analog devices, sizing,
layout, power and simulation); Ahmad (DRC/LVS/PEX and physical sign-off).

Read AGENTS.md, `mbg-agent-interface`, `mbg-harden-macro`,
`projects/ams_mcu8/README.md`, and `docs/plans/ams-mcu8.md`. Required input is a
repository-relative `mg.ams/1` project configuration. Use `scripts/mg doctor`
and `scripts/mg ams check --config <path>` first. Reject absolute paths, parent
traversal, secret paths, technology mixing and missing dependencies.

Prepare the pinned 3.3 V standard-cell overlay with
`scripts/prepare_ams_standard_cells.py`; never change native PDK files. Execute
`scripts/mg ams run --config <path> --stage <leaves|electrical|compose|mcu|firmware|all>`.
A qualified resume configuration may explicitly select `leaf_manifests`,
`macro_manifests`, and hashed `extracted_leaves`; never borrow historical PASS
labels without revalidation and source/hash checks. Keep AVDD/DVDD at 3.3 V,
common VSS, and protect analog ports from digital buffering. Nested composites
use explicit `macro_power_bridges`; their generated metal requires fresh DRC/LVS.
The firmware stage requires a revalidated `mcu_manifest` and `functional_library`
(or prepared `pdk_extension`). It executes actual mapped parent/ADC logic with
ideal analog loopback; it does not qualify extracted analog behavior.

Outputs are an AMS stage report, netlists, simulation data, view manifests and
physical reports in the ignored run directory. Preserve failed attempts. Store
AI transcripts and review histories only in ignored memory/log directories.
Never delete prior outputs or overwrite a populated dependency installation.
No external publication, Git attribution, stage/commit/push or GitHub access
changes are implied.

Success test: configuration validation plus actual selected-stage artifacts;
for integration, require route, exact-GDS dual DRC, LVS, supply connectivity and
unaltered analog connections. Failure test: a changed manifest/view hash or
unresolved SPEF coupling must fail explicitly. Missing setup is NOT AVAILABLE;
unexecuted timing or converter accuracy is NOT RUN. Partial electrical checks
remain PARTIAL. Do not treat files, ideal comparator decisions, source-level
firmware simulation, zero-delay GLS, or leaf RC alone as complete system proof.

Report physical, timing, loaded reference, ADC/DAC accuracy, startup, sample/hold,
routed controller, composed signal RC and full firmware behavior separately.
The current runner leaves timing and extracted-system gates explicit until
supporting checks are implemented and executed; do not claim tapeout readiness.
