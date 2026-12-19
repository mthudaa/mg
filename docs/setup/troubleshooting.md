# Troubleshooting

<details>
<summary><b>PDK_ROOT missing / <code>TypeError: ... not NoneType</code></b></summary>

gLayout calls `Path(os.getenv("PDK_ROOT"))` at import time, so an unset
variable used to surface as a `TypeError` from inside gLayout. `import mg`
now populates the PDK environment first. If the PDK itself is missing:

```bash
./install.sh --stage pdk
```
</details>

<details>
<summary><b>Magic incompatible</b></summary>

```text
Magic version 8.3.411 is required by this techfile, but this version of magic is 0.0.0
Nothing in "cifinput" section of tech file.
```

A Magic that predates the techfile reads no GDS and extracts nothing — and
still exits 0. It is rejected rather than used:

```bash
./install.sh --stage eda     # builds a known-good Magic locally
```
</details>

<details>
<summary><b>netgen incompatible or hanging</b></summary>

Some builds sit waiting on stdin under `-batch`; the mesh generator of the
same name isn't the LVS tool at all. Both are caught by the batch probe.

```bash
./install.sh --stage eda
```
</details>

<details>
<summary><b>Building Magic/netgen fails on a Tcl 9 system (Fedora 43+)</b></summary>

```text
couldn't load file ".../tclnetgen.so": cannot open shared object file
make[2]: *** No rule to make target '../base/libbase.o', needed by 'tclnetgen.so'
```

Magic and netgen build their Tcl extensions against the system Tcl and
support **8.6**. Distributions that have moved to **Tcl 9** (Fedora 43 and
newer) produce a launcher script with no working library behind it.

`./install.sh --stage eda` detects this and **refuses to install the broken build** rather than
leaving you with a tool that exists and never works. Options, in order of
least effort:

1. **Use what you have.** MG detects and reuses any working Magic/netgen —
   run `./install.sh --check` first; you may not need to build
   anything.
2. Install Tcl 8.6 development files and rebuild.
3. Use the optional Docker image, which ships working tools.

</details>

<details>
<summary><b>KLayout not found — DRC sign-off unavailable</b></summary>

```text
DRC sign-off (Magic + KLayout)   CONFIGURATION_FAILURE
```

KLayout is **required**: it runs the GF180 foundry rule deck and is the
sign-off authority. Without it the gate reports `CONFIGURATION_FAILURE`
rather than passing on Magic alone.

The **`klayout` pip package is not enough** — it ships no executable and
cannot run the deck's Ruby DSL. You need the standalone binary.

`./install.sh --stage eda` installs it where upstream publishes a build,
unpacking the official package **into `$MG_TOOLS_ROOT` without sudo**:

| Distribution | Package used |
| :--- | :--- |
| Ubuntu 16/18/20/22/24/26, Debian | `klayout_0.30.10-1_amd64.deb` |
| Rocky / RHEL / AlmaLinux 9 | `RockyLinux_9` RPM |
| CentOS 7/8 | `CentOS_7` / `CentOS_8` RPM |
| openSUSE Leap 15 | `openSUSE_Leap_15` RPM |
| **Fedora, Arch** | **no upstream build** — see below |

**Fedora has no official KLayout package, and the EL9 build does not work
there.** Extracting the Rocky 9 RPM on Fedora 43 leaves it unable to start:

```text
libpython3.9.so.1.0 => not found      libruby.so.3.0 => not found
libhttp_parser.so.2 => not found      libQt5Multimedia.so.5 => not found
```

Ruby is the decisive one — the GF180 DRC deck *is* Ruby, so a KLayout without
it cannot run the deck at all. On Fedora, either build from
[source](https://www.klayout.org/downloads/source/) or point MG at an
existing binary:

```bash
export MG_KLAYOUT=/path/to/klayout
./install.sh --stage eda   # adopts it: stable path + nix GC root if applicable
```

Adoption gives you a stable `$MG_TOOLS_ROOT/klayout-<version>/bin/klayout`
so nothing depends on remembering a store hash, and — for a nix-store binary
— registers a GC root so `nix-collect-garbage` cannot delete it out from
under you.

Version ≥ 0.30.9 — the GF180 deck warns that parallel runs below that hit
KLayout issue #2339.
</details>

<details>
<summary><b>KLayout reports violations Magic did not</b></summary>

Expected, and the reason both run. They implement different rule sets: Magic
checks its techfile rules, KLayout runs the ~600-check foundry deck. Counts
are never compared — only statuses.

Two common cases:

- **Die-level density rules** (`M1.4`, `PL.8`, `DCF.1b`) — *"metal coverage
  over the entire die shall be >30%"*. A leaf cell cannot satisfy these; they
  are met by fill during chip assembly. Cell sign-off runs
  `decks=all,-density,-dummy`; use `decks=all` for an assembled die.
- **Real defects Magic does not check** — e.g. `DBU`, `V4.1`, `MIMTM.9`,
  `PRES.6`, `DN.3`. These are genuine; fix them.

Open the markers to see exactly where:

```bash
klayout <design>.gds -m <design>/verification/<cell>.klayout.lyrdb
```
</details>

<details>
<summary><b>Extraction failure / LVS skipped</b></summary>

```text
[ERROR][MAGIC_EXTRACTION]
  ...
LVS was SKIPPED because no valid extracted SPICE netlist was generated.
Full log: outputs/regression/inverter/logs/magic_extract.log
```

This is correct behaviour. LVS depends on extraction; with no extracted
netlist there is nothing to compare. Fix the extraction — the log names the
cause. MG will never substitute the `.gds` for the missing netlist.
</details>

<details>
<summary><b>Tool timeout</b></summary>

```text
netgen exceeded 900s during netgen_lvs and was terminated.
```

The process group is killed and the log kept. Raise the bound if the design
is genuinely that large:

```bash
export MG_NETGEN_TIMEOUT=1800
```
</details>

<details>
<summary><b>Where are the logs?</b></summary>

Next to each result, never discarded:

```text
outputs/regression/<cell>/logs/
    magic_drc.log
    magic_extract.log
    netgen_lvs.log
```
</details>


## Container troubleshooting

### Docker finishes building but reports `No such image: sha256:…`

Older MG installers used the Buildx image ID file. Some Docker installations
write a configuration digest there that the local engine cannot use to run
the image. If installation stops at this step, the launcher is still missing
and `mg doctor` may report `command not found`.

From your MG checkout, update the installer and run it again. Keep the
Docker build cache so that Buildx can reuse completed layers.

```bash
git pull --ff-only &&
./install.sh docker &&
export PATH="${MG_HOME:-$HOME/.mg}/docker/bin:$PATH" &&
./install.sh docker --check &&
mg doctor
```

The installer now loads the runtime under a tag and reads its local ID
with `docker image inspect`. The launcher pins that ID after validation.
A first installation may still need to download PDKs.

## Troubleshooting

### Common Issues:

**Docker container fails to start:**
- Ensure Docker Desktop is running
- Check if ports 5901 and 80 are not in use by other applications
- On Windows, ensure WSL2 is properly configured

**Cannot connect via VNC:**
- Verify the container is running: `docker ps`
- Check firewall settings
- Try connecting to `127.0.0.1:5901` instead of `localhost:5901`

**Permission issues on Linux:**
- Add your user to the docker group: `sudo usermod -aG docker $USER`
- Log out and log back in

### Getting Help:

If you encounter issues:
1. Check the container logs: `docker logs <container-name>`
2. Restart the container: Stop and run the launch script again
3. Create an issue in the repository for persistent problems

## Complexity test warnings or a skipped layout test

`python tests/test_complexity_ladder.py --mode full` runs the actual checked
layout flow for every fixture: connectivity, Magic and KLayout DRC, LVS and
PEX extraction. The standalone command now defaults to full verification.
Expect several minutes and inspect the printed summary/report paths.

`--mode metrics` is the fast structural-only mode. It does not import gLayout
or require the EDA tools and explicitly reports DRC/LVS/PEX as NOT RUN.
Pytest discovery defaults to structural coverage; use
`MG_LADDER=full python -m pytest tests/test_complexity_ladder.py -v` for physical
checks through pytest. `MG_LADDER=layout` requests layout/connectivity only.

Older versions of this metrics test imported gLayout needlessly. That exposed
gLayout's Pydantic V1-API deprecation warnings, gdsfactory's import-time temporary
directory cleanup warning, and an optional readline notice. The metrics test
now builds the logical DesignContext without a physical PDK object. Full runs
use isolated MG CLI processes; dependency diagnostics remain in each run's
`log.txt`, while the terminal shows per-circuit check results. Warnings are not
globally disabled and checker failures still fail the ladder.

A missing checker or missing/empty verification artifact never counts as PASS.
PEX in this ladder means extraction only: it does not qualify post-layout
performance, PVT behavior or tapeout readiness.
