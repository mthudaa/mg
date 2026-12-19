---
name: mbg-harden-macro
description: Generate versioned analog, digital and mixed-signal IP for GF180, SKY130 and IHP SG13. Verify SPICE macros, implement RTL with native standard cells and check timing and functional evidence.
license: Apache-2.0
compatibility: opencode
metadata:
  owner: jabir
  project: microelectronic-block-generator
  status: experimental
---
<!-- GENERATED FILE — do not edit by hand. Source: .ai/skills/mbg-harden-macro/SKILL.md. Regenerate with: python3 scripts/sync_agent_tools.py -->

# Harden an analog or digital macro

## Purpose

Generate a GF180 (or sky130A, with `--pdk sky130A`) physical macro interface and integration bundle through MG.
Owner: Jabir; physical layout depends on Huda, verification on Ahmad.

## When to Use

Guard rings, configurable peripheral pins, or LibreLane analog macro delivery.

## When Not to Use

Digital timing characterization or manual placer/router calls. SKY130A DesignContext uses ordinary guard rings. PDN tuning scripts remain GF180-only.

For complementary MOS-only Hybrid macros use `--hints '{"routing_style":"hybrid","isolation":"dnwell"}'` on GF180MCU-D, SKY130A or SG13G2. SG13CMOS5L prohibits the buried layer under rule 3.2. Never substitute ordinary wells for an explicit deep-well request. See `docs/guides/multi-pdk.md`.

## Four-PDK IP and mixed integration

Use `ip generate --netlist <file> --pdk <variant>`, `ip check --package <manifest.json>`
and `ip characterize` for unate full-RC timing. Use `rtl generate` for
clocked IP. For a mixed `mg.rtl/1` project, run `ams check` and `ams run`.
Require a self-checking bench and measured PEX logic for functional claims.
Use `ip qualify` with a matching package referenced in `spice_macros`.
Follow `docs/guides/multi-pdk.md` for supported interfaces and coverage.

## IHP SG13

Use `scripts/mg rtl generate --config tests/rtl/ihp/mixed_sg13g2.json --wait-s 600`
or the SG13CMOS5L counterpart. The JSON selects a PDK and binds an LV MOS
SPICE macro to a flat RTL instance. Require source verification, embedded
geometry equality, top physical checks and digital STA. Paths through
the macro are excluded from timing. See `docs/guides/ihp.md` for dependencies.

## Required Inputs

A single flat GF180 3.3 V subcircuit, optional macro configuration, and optional
performance specifications. Paths must stay inside the worktree; reject absolute
input paths and parent traversal. Never inspect credentials or environment files.

## Preconditions

Read AGENTS.md and docs/guides/macros.md. Run `scripts/mg doctor`.
MOS body convention: pfet_03v3 -> VDD only; nfet_03v3 -> VSS only, except
explicitly supported existing body-bias designs with legal isolated body ties.

## Workflow

1. Run `scripts/mg netlist check <netlist>`.
2. Validate configuration: names, supply mapping, legal modes/layers and outline.
3. Run `scripts/mg layout generate <netlist> --macro-config <config>`.
4. Inspect the result envelope, layout view, physical interface and view manifest.
5. Check exact-GDS DRC, LVS, extraction, ring ties and every boundary pin.
6. Inspect explicit top-level supply maps and LibreLane configuration. Actual
   integration is a separate run; missing tools never imply PASS.
7. Simulate extracted netlists against specifications before any tapeout claim.

Ordinary mode is inner VSS/outer VDD; DNW adds the mandatory outside substrate
VSS ring and device-aware isolation. Common VSS is required. Preserve original
DUTs and document wrapper-only ring supply ports. Never silently change ring type.
Refinement is bounded by the configured placement attempts, never an endless loop.

Inverter integration regression (13 cases) runs on both PDKs:
`scripts/qualify_macro_integration.py --inverter-regression --pdk sky130A`
(default `gf180mcuD`). Hierarchical LVS for one case: `scripts/qualify_hier_lvs.py --pdk ... --case ...`.
PASS is reported per PDK only from the recorded case outputs; see `docs/guides/sky130.md`.

## Both PDKs, integration and fixed geometry

- `mg macro harden` runs on `sky130A` and `gf180mcuD`. The PDK comes from the
  composition. Recorded streamed and bind sky130A runs are in
  `outputs/sky130-port/harden-integrate/`.
- `python3 scripts/integrate_modules.py --pdk {gf180mcuD,sky130A}` runs wrapper
  mode by default. Add `--librelane` to build an `mg.composition/1` and the
  qualification flow. Without `--run` it only writes configs. With `--run` it
  uses a native `librelane` binary when present, else the pinned LibreLane 3.0.17 image.
- `--fixed-geometry` (`mg.fixed/1`) keeps template pins and project stripes
  exact. A moved shape is `FIXED_GEOMETRY_CHANGED`. `macro harden` refuses
  net-carrying supply shapes, because its PDN is not planned by MG.
- Do not claim PASS for a tapeout from macro integration alone. See
  `docs/guides/macros.md` and `docs/guides/sky130.md`.

## Outputs

Required macro views, physical pin/isolation metadata, hashes and separate
bundle/physical/integration/specification results. Execution logs stay ignored.

## Failure Modes

Unknown pin, impossible outline, illegal grid/layer, floating ring, wrong body
connection, view disagreement, unavailable checker or incomplete export must
report a failure or explicit NOT RUN/NOT AVAILABLE. Never force-add AI logs.

## Validation

Success: run the inverter ordinary/DNW qualification fixture and verify bundle,
connectivity, both DRC engines, LVS and extraction.
Failure: request an unknown pin or undersized outline; reject before generation.

The layout/flow tools accept `isolation: "dnwell" | "auto"`. Legacy `guardring: "ordinary"` selects auto: ordinary MOS circuits contain no DNW, while body-biased devices and native NPNs retain necessary wells. Explicit conflicts are rejected. Generated run outputs default to `~/mg`, overridden by `MG_OUT`.

## Full-RC packages

Use `mg ip generate --netlist tests/netlists/inverter.spice` or pass a verified
`.views.json` with `--manifest`. Run `mg ip check --package <manifest.json>`
before using the relocated views. `ip characterize` measures nominal or PVT input charge and unate
arcs with explicit input and output directions. `ip qualify` takes the package
and an RTL composition with the native standard cells. Keep physical, electrical,
timing and PVT evidence separate. See `docs/guides/professional.md` for limits.

## Clocked GF180 RTL

Use `scripts/mg rtl generate --config examples/rtl/divider.json --prepare-only`
for a local source snapshot and recipe. Expect `NOT RUN`. Remove
`--prepare-only` for physical implementation and digital IP export, or use
`scripts/mg ip generate --rtl-config examples/rtl/divider.json`. The input
is a repository-relative `mg.rtl/1` project with self-contained synthesis
sources, a single clock and an explicit die. Keep the supplied sources local.
Use the returned package with `ip check` and the views manifest as the
composition child. Check `ip qualify` on the actual parent with RTL.
See `docs/guides/rtl.md` for the PDK, local image, owner dependencies and
failure modes. Keep nominal STA, logical simulation and analog performance
separate.

## Versioned IP delivery

Use `scripts/mg ip generate` with one of `--netlist`, `--rtl-config`,
`--composition` or `--manifest`. Select the IP release with `--ip-version`.
MG records the active PDK build independently of that release. Preserve
`unknown` when migrating old designs without build evidence. Use
`scripts/mg ip catalog` for discovery, `ip check --package` for integrity
and the returned views manifest for composition. Keep indexed packages
immutable during revalidation. Read `docs/guides/ip-package.md` for the v2
layout, local-only archive rules and test scope.
