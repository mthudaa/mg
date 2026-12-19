# PDK updates

This guide describes how the GF180MCU (`gf180mcuD`) and sky130A PDKs are
installed and versioned, how the updater checks for and enables new releases,
and how to roll back. Commands assume the repository root as the working
directory.

## How versions are managed

- PDKs are installed and managed with `ciel`, a Python package in the project
  venv. Releases are open_pdks commits.
- PDK files live under `PDK_ROOT`, default `~/.volare`.
- Only one release per PDK family is active at a time. Older releases remain on
  disk, inactive, so a rollback needs no re-download.
- `./install.sh --stage pdk` and `./install.sh --stage sky130` install the
  latest ciel release by default. `MG_PDK_VERSION` (gf180mcuD) and
  `MG_SKY130_VERSION` (sky130A) pin a release.
- If an older PDK is already present, install.sh reports that a newer release
  exists and points to the updater. It does not switch the active release.

Current release for both PDKs: open_pdks `2fdf40d5`. Previous releases:
GF180MCU `c6d73a35`, sky130A `b01f6d28`.

## The updater

`scripts/mg_pdk_update.py` compares the enabled release with the latest ciel
release for `gf180mcu` and `sky130`, then:

1. Fetches the new release without enabling it.
2. Builds a newer Magic if the new GF180 techfile requires one.
3. Runs a smoke `layout generate` (inverter, all four legs) against the new
   release in a temporary `PDK_ROOT`.
4. Enables the new release only if the smoke test passes. Otherwise the
   current release stays active.

Options:

| Option | Effect |
| :--- | :--- |
| `--check` | Report only. Nothing is fetched or enabled. |
| `--dry-run` | Run the steps without enabling the release. |
| `--full` | Run the full reference matrix instead of the smoke design. |
| `--no-build-tools` | Skip the build step for Magic. |
| `--family` | Limit the update to one PDK family. |
| `--pdk-root` | Use a different `PDK_ROOT`. |

Reports are written to `${MG_OUT:-~/mg}/pdk-updates/<UTC>/report.json`, and
`latest.json` in the same directory points to the newest run. A lock prevents
overlapping runs.

Exit codes: `0` PASS, `1` FAIL or PARTIAL, `3` NOT RUN or NOT AVAILABLE.

## Timer

`./install.sh --stage pdk-updater` is opt-in. It installs the systemd user
units `mg-pdk-update.service` and `mg-pdk-update.timer`. The timer runs daily,
is persistent across missed runs, and has a randomized delay.

- `./install.sh --check --stage pdk-updater` reports the timer state.
- `./install.sh --uninstall --stage pdk-updater` removes both units.
- If `systemctl --user` is unavailable, the stage prints a crontab line to add
  manually instead.

## Manual commands

```bash
.venv/bin/python scripts/mg_pdk_update.py --check      # compare, report only
.venv/bin/python scripts/mg_pdk_update.py --dry-run    # full check, no enable
.venv/bin/python scripts/mg_pdk_update.py              # update if the smoke test passes
./install.sh --stage pdk-updater                        # install the timer
```

## Rollback

To make an earlier release active again, enable it with ciel:

```bash
.venv/bin/python -m ciel enable --pdk-root ~/.volare --pdk-family gf180mcu <hash>
```

This example is for gf180mcu. The sky130A family name is not given in this
guide; check it with `.venv/bin/python -m ciel list --pdk-root ~/.volare` before
rolling sky130A back. Confirm the result with `scripts/mg doctor` and
`scripts/mg pdk info --pdk gf180mcuD`.

## Changes in open_pdks 2fdf40d5 (GF180MCU)

- **Magic.** The GF180 Magic techfile requires Magic >= 8.3.693. MG builds
  Magic 8.3.709 by default. On hosts whose system Tcl is 9, Magic is built
  against Tcl 8.6; `install.sh` uses `$MG_TOOLS_ROOT/tcl86` automatically when
  present. `install.sh` reads `requires magic-X` from installed techfiles and
  raises the Magic version if needed.
- **Magic techfile.** The techfile is a stub that `include`s the `-extract`,
  `-cifout`, `-cifin` and `-drc` files. MG inlines these includes when it reads
  or patches the techfile.
- **PNP extraction order.** The native PNP now extracts in C B E order (the
  previous release used E B C). MG qualifies both forms and rejects any other.
- **Patch removed.** The `gf180-native-nbase-missing-nwell` Magic patch is no
  longer applied, because 2fdf40d5 fixes that rule upstream.
- **DF.8 now runs in Magic.** The P-well enclosure rule (DF.8) runs in Magic
  for the first time. It flags foundry 7t5v0 standard cells placed in a DNWELL,
  because Magic resolves their LVPWELL/NWELL overlap as N-well. The foundry
  KLayout deck passes the same cells. See
  [Design flow](design-flow.md#verification-detail-drc-lvs-pex).
- **KLayout deck.** The GF180 deck is a single script,
  `libs.tech/klayout/tech/drc/gf180mcu.drc`, with `rule_decks/*.rb` rule files.
  The split `libs.tech/klayout/drc/run_drc.py` runner is no longer present.
  MG runs the deck deep and re-runs it flat when deep fails. Deep-only markers
  are reported as `KLAYOUT_DEEP_DISCREPANCY`, and the flat result decides.
  Variant F (M2/M3 MIM) runs the same script with `metal_top`, `mim_option` and
  `metal_level` overrides. Provenance hashes the `.rb` rule files.
- **Rules.** DCF.1a is new (density and active fill). DF.11 is fixed. CO.5a and
  CO.5b are improved. The default deck run includes the antenna rules (`ANT.*`).
  Density rules (DCF.1a, DCF.1b, PL.8, Mx.4, MT.3) are pre-fill findings; fill
  is inserted by the chip-level flow.
- **Netgen.** The setup file changed its property from `par1` to `par`. Netgen
  1.5.323 is kept.

## Stale tool pins

**Symptom.** `doctor`, or an MCP call, reports `drc_magic`, `lvs` and `pex` as
blocked. The issue is `TOOL_PIN_STALE`, and its message names the pin, for
example `MG_MAGIC pins magic at ... (version 8.3.681), but the gf180mcuD techfile
requires magic >= 8.3.693`.

**Cause.** `MG_MAGIC`, `MG_MAGIC_ROOT`, `MG_NETGEN` or `MG_KLAYOUT` is set in
the environment of an agent harness (usually the `env` block of the `mg` MCP
server), or in `~/.mg/activate.sh`. An explicit pin is authoritative, so MG
does not fall back to another binary, even when a compatible build such as
`~/.local/mg-tools/magic-8.3.709` exists. The pin keeps the old binary in use.

**Fix.**

1. Remove `MG_MAGIC`, `MG_MAGIC_ROOT`, `MG_NETGEN`, `MG_NETGEN_ROOT` and
   `MG_KLAYOUT` from the harness MCP `env` block, or from `~/.mg/activate.sh`.
2. Restart the harness. Its MCP server reads its environment only at start.
3. Check with `./install.sh --check`. It scans the user-level MCP configs
   (`~/.claude.json`, `~/.codex/config.toml`,
   `~/.config/opencode/opencode.json`, `~/.gemini/config/mcp_config.json`) for an
   `mg` entry that pins a missing path or a Magic older than the techfile
   requires. It prints a `WARN` line with the file, the key and the fix. It never
   edits those files.

`doctor` also raises `TOOL_PIN_STALE` as a warning when a pin works but a newer
compatible build exists under `MG_TOOLS_ROOT`. Unset the pin to use the newer
build. `scripts/mg_pdk_update.py` prints the same warning after it builds a newer
Magic, if its own environment pins an older one.
