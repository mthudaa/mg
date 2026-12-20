# Installation

## Upgrading from MBG

Finish running jobs before migrating. From the checkout, preview the moves
and then apply them once, before creating a new project or installing a
new profile.

```bash
python3 scripts/migrate_mg.py
python3 scripts/migrate_mg.py --apply
```

The script renames the default directories in place. A compatibility
symlink at each old path keeps existing absolute references working.
If a destination already exists independently, the script stops before
moving any directories. It never merges two project trees. Keep custom
output directories where they are and point `MG_OUT` at them.

| Previous | Current |
|---|---|
| `~/mbg` | `~/mg` |
| `~/.mbg` | `~/.mg` |
| `~/.local/mbg-tools` | `~/.local/mg-tools` |
| `.venv/share/mbg` | `.venv/share/mg` |
| `mbg`, `scripts/mbg`, `python -m mbg` | `mg`, `scripts/mg`, `python -m mg` |
| `import mbg`, `from mbg import …` | `import mg`, `from mg import …` |
| `MBG_ROOT`, `MBG_VENV`, `MBG_OUT` | `MG_ROOT`, `MG_VENV`, `MG_OUT` |
| MCP server `mbg` | MCP server `mg`, command `scripts/mg`, arguments `["mcp"]` |
| `mbg.result/1`, `mbg.views/2`, `mbg.ip/2` | `mg.result/1`, `mg.views/2`, `mg.ip/2` |

Install the preferred profile below, then open a new shell. For an existing
editable Python installation, verify that `.venv/bin/python -m pip show mbg`
points to this checkout before removing that obsolete distribution with
`.venv/bin/python -m pip uninstall mbg`. The new distribution is named `mg`.
Update imports, commands and environment settings in your own scripts.
The directory migration leaves user code and archived evidence unchanged.
Supported legacy schemas remain readable with their original version numbers.
Keep the original manifests and checksums together.

Restart MCP clients to pick up the generated project configurations. Update
any separate user-level server entries to use the new name and executable.

## Updating MG

Run these commands from any directory after finishing active jobs.

```bash
mg update --check
mg update
mg doctor
```

- `--check` reads the remote commit without fetching objects or changing the checkout.
  Check `metrics.current`, `metrics.latest` and `metrics.update_available`.
- `mg update` updates the checkout that supplied your launcher. It requires
  `main` with an official `mthudaa/mg` origin and no changes to tracked files.
  It refuses divergent history and file collisions. It never resets or stashes.
- Changes to installation inputs trigger the matching runtime setup. Use
  `mg update --refresh` to rerun it even when the source is current. Docker
  reuses its build cache. Full native installs rerun the native profile.
  A basic native install refreshes its Python environment.
- A failed runtime refresh reports `PARTIAL`. The source stays updated.
  Retry with `mg update --refresh` after resolving the installer error.
  Restart any running MCP clients after a successful update.

The command uses Git on the host. The Docker launcher also needs host
`python3` (standard library only). It uses no container socket for version
checks. The updater follows commits on `main`, so a change may keep the
same version number. It does not select new PDK versions independently.

### First update from MG 0.2.0

Earlier checkouts do not have the update command. In a clean official
clone on `main`, run the following once, adjusting the path as needed.

```bash
cd "$HOME/src/mg"
git fetch --no-tags origin main &&
git merge --ff-only --no-autostash --no-overwrite-ignore FETCH_HEAD
mg update --check
mg doctor
```

Existing Docker launchers load the updated code at the next invocation.
For a native installation, also run `mg update --refresh` to refresh installed
Python package metadata. A legacy MBG clone has a separate migration path
described above.

## Complete profiles

**We recommend Docker for stability.** The Docker profile
isolates [gLayout 0.1.2](https://pypi.org/project/glayout/0.1.2/) by the
OpenFASOC Team and its NumPy 1.24 dependency in Python 3.11. The openEMS
solver runs under the image's own Python. The IIC-OSIC-TOOLS and LibreLane
base images are selected by digest. The local MG sources are used on every
call, so edits to the checkout take effect immediately.

### Docker hosts

Install Git and start a local Docker engine with Buildx before running MG.
Run the installer as a regular user. The first build needs internet access
and tens of GB for images, cache and PDKs. MG reuses compatible local PDKs.

| Host | Setup |
| --- | --- |
| Fedora and other Linux distributions | Use Docker Engine or [Docker Desktop](https://docs.docker.com/desktop/setup/install/linux/). Install Bash, GNU coreutils, tar and awk. On Fedora, keep SELinux enabled. |
| macOS on Intel or Apple Silicon | Install [Docker Desktop](https://docs.docker.com/desktop/setup/install/mac-permission-requirements/) and Python 3. The installer works with the system Bash. Keep the checkout and projects in folders shared with Docker. |
| Windows | Use [Docker Desktop with the WSL2 backend](https://docs.docker.com/desktop/features/wsl/) in Linux container mode. In Settings → Resources → WSL Integration, enable a distribution with Bash and the Linux tools above. |

MG uses the `default` or `desktop-linux` context on a local Unix socket and
the matching Buildx `docker` driver. Check `docker context show` and
`docker buildx inspect`. The toolchain targets `linux/amd64`. On ARM hosts,
including Apple Silicon, [emulation](https://docs.docker.com/build/building/multi-platform/)
must be enabled and can slow down builds and simulations. The installer
checks the advertised platforms before building. Both full profiles build
a local LibreLane image with Magic 8.3.709 to support all four PDKs.
The headless checks do not test KLayout GUI forwarding. Interactive windows
require a compatible display server and accessible Wayland or X11 socket.

#### Windows PowerShell

Run `wsl.exe --list --verbose` to find your distribution name and confirm
version 2. From the Windows checkout on a drive accessible to WSL, run

```powershell
.\install.ps1 docker -Distro Ubuntu
.\install.ps1 docker -Check
mg doctor
mg project init inv --template inverter --pdk gf180mcuD
Set-Location inv
mg layout generate --args '@layout-args.json'
```

Omit `-Distro` to use the default WSL distribution. The script selects
`mg` in the current session only. Run `.\install.ps1 docker -Distro Ubuntu -Check`
from the checkout in a new session. Use `-Uninstall` to remove the Linux
launcher while preserving images, projects and PDKs. The launcher uses the
WSL user's `~/.mg` and `~/mg/runs`. Use relative project paths or Linux
paths in arguments. If your policy restricts PowerShell scripts, run the
shell commands below directly inside WSL2. A checkout inside the Linux
filesystem is also suitable for projects with heavy file I/O.

#### Fedora, Linux, macOS and WSL2 shells

From the cloned repository, run

```bash
./install.sh docker
export PATH="${MG_HOME:-$HOME/.mg}/docker/bin:$PATH"
./install.sh docker --check
mg pdk list
mg project init inv --template inverter --pdk gf180mcuD
cd inv
mg layout generate --args @layout-args.json
```

The Docker launcher is separate from the native launcher. Keep the PATH
line in your shell profile to make it persistent. Jobs run in the foreground
because each CLI container exits with the command.

The command `mg project init inv` creates `./inv` where you launch it.
Use `cd inv` before running the commands in the project README. Docker
mounts the project read-only and allows writes to its `result/` directory.

After a successful run, look in `result/layout/` for GDS, PEX and macro
views, and in `result/pre_simulation/summary.json` for simulation metrics.
MG keeps the last successful files for each stage. Earlier delivery
folders stay untouched. Rerun a stage to populate `result/` in an existing
project. Save manual edits elsewhere before rerunning.
Run logs and earlier outputs stay under
`~/mg/runs/<name>-<path-id>/` or `$MG_OUT/runs/<name>-<path-id>/`.
The path ID separates projects with identical names. Moving a project starts
a new run history. `mg design status inv` reports both paths. Existing
workspaces created in the output tree keep their original layout.

For other external inputs, set
`MG_DOCKER_INPUT="$PWD"` to mount just that project read-only. The launcher
mounts selected repository subdirectories read-only. It never needs your
entire home directory. Files in these mounts are visible to the container.

For digital and mixed-signal runs that start LibreLane containers, use
`mg --librelane rtl generate ...`, `mg --librelane ip qualify ...` or
`mg --librelane ams run ...`. This flag gives that invocation access to the
local Docker socket. It can confer root-equivalent host control. Use it
only with trusted code, images and projects. Regular runs have no Docker
socket and run with networking disabled. PDKs are copied once per image
under `$MG_HOME/docker` so sibling containers see the same absolute paths.

### Full native profile on Linux

To install the full native profile, start a new shell with Python 3.11,
the build prerequisites, ngspice with OSDI support and local Docker.
The setup reuses installed compatible EDA tools and PDKs, builds the
IHP HBT and SKY130 PNP Magic variants, and uses the pinned IIC image for
openEMS and for OpenVAF if the compiler is absent. Use `./install.sh --deps`
to review OS packages. `./install.sh native --yes` permits installation
of OS dependencies through sudo. Fedora systems with Tcl 9 may need a
separate Tcl/Tk 8.6 toolchain and an existing KLayout with Ruby support.

```bash
./install.sh native
source "${MG_HOME:-$HOME/.mg}/activate.sh"
./install.sh native --check
```

The full checks inspect all four PDKs, standard-cell configurations, IHP
models, Python dependencies, solver bindings and the digital toolchain.
A successful check establishes runtime readiness. Verify each design with
its own simulation, DRC, LVS, PEX and timing reports. Agent plugins, global
shortcuts and the scheduled PDK updater remain optional integrations.
`./install.sh docker --uninstall` removes only the Docker launcher.
After moving the checkout or updating the toolchain, repeat the installation.

### Open a layout

```bash
mg klayout inv.gds --pdk gf180mcuD
```

The CLI always starts KLayout in **edit mode** (`-e`). It opens the existing
GDSII or OASIS file from the current directory
or an absolute path, with the matching KLayout technology and layer palette.
Select `sky130A`, `ihp-sg13g2` or `ihp-sg13cmos5l` for those designs.
Save edits explicitly. For a read-only input mount, use Save As under the
writable output directory. The desktop command requires a display. It overrides
an inherited offscreen Qt setting only for the editor window.
MG opens the current view at hierarchy depth 2 or deeper, so the geometry
of newly placed instances stays visible. If an existing window shows only
a cell name, raise the right **Levels** value from 1 to 2. This changes the
view without flattening or editing the GDS.
The command waits for the window to close. Docker forwards just the local
Wayland or X11 display socket for this command. The display server must
permit access. Use the native launcher if the desktop denies access.

### GF180 MOS placement in KLayout

The GF180 editor runs the PDK's own PCells with gdsfactory 7.23 and
NumPy 1.26.4. The full installer isolates them from the layout engine
and the desktop's Python packages. Install a Python interpreter with venv
matching KLayout's embedded Python (3.10–3.12) for native use. Repair an
existing native installation from the repository using the following commands.

```bash
.venv/bin/python scripts/install_klayout_pcells.py
.venv/bin/python scripts/check_install.py
```

After an update, open a new window with `mg klayout inv.gds --pdk gf180mcuD`.
Choose **Instance**, select the **gf180mcu** library and choose **nfet** or
**pfet**. The editor fills blank choices with the PDK defaults (3.3 V,
bulk None, top gate contact) and refreshes empty MOS variants loaded from
GDS with PCell metadata. Inspect the result before saving. A flattened
file with no polygons or PCell metadata requires placing a new instance.
The installation check verifies physical layers for both device types
with omitted, blank and explicit None, Bulk Tie and Guard Ring options.
Run DRC and LVS on your actual design after manual edits.

## Classic native installation

Use the original staged installer for a smaller local setup. Its core
stages work without Docker. Everything lands in three places you
control: `.venv/` inside the clone, `$MG_TOOLS_ROOT` (default
`~/.local/mg-tools`) for EDA builds, and `$MG_HOME` (default `~/.mg`) for
activation and launchers. Nothing is written to `/usr`, `/usr/local`, or the
system package database unless you explicitly ask for OS build dependencies.

### Prerequisites

| | |
| :--- | :--- |
| **OS** | Linux — Debian/Ubuntu, Fedora/RHEL-like, Arch-like, openSUSE are detected |
| **Python** | 3.10 – 3.12 (`MG_PYTHON=/path/to/python3.11` to pin one) |
| **Git** | any recent version |
| **Disk** | ~2 GB (the GF180 PDK is most of it) |

Building Magic or netgen needs a C toolchain, Tcl/Tk, Cairo and X11 headers.
You only need these if you don't already have compatible tools:

```bash
./install.sh --deps        # prints the exact packages for your distro
./install.sh --deps --yes  # installs them (prompts for sudo)
```

Installing OS packages is the one step that needs root, so it is never done
silently.

### Quick Start

```bash
git clone https://github.com/mthudaa/mg.git "$HOME/src/mg"
cd "$HOME/src/mg"

./install.sh          # classic stages, including optional integrations
source scripts/activate_mg.sh  # venv + PDK vars + tool PATH, in one step

./install.sh --check  # preflight; non-zero if anything required fails
scripts/mg doctor
# Optional full physical regression after doctor succeeds:
python tests/test_all_designs.py
```

`install.sh` reuses whatever already works. If you have a compatible Magic,
netgen and PDK, it detects them and builds nothing.

<details>
<summary><b>Step by step, on a blank machine</b></summary>

If nothing is installed yet, run the stages individually so a failure tells
you exactly which one it was:

```bash
# 0. OS build packages — the only step that needs root.
#    Skip it if you already have working Magic and netgen.
./install.sh --deps          # review the list first
./install.sh --deps --yes    # then install

# 1. Python: .venv, pinned dependencies, `pip install -e .`
./install.sh --stage python

# 2. GF180MCU PDK via volare (~1.5 GB download)
./install.sh --stage pdk

# 3. Magic, netgen and KLayout — builds only what is missing or incompatible
./install.sh --stage eda

# 4. Activate, then confirm
source scripts/activate_mg.sh
./install.sh --check
```

Each stage is idempotent: re-running one that already succeeded does nothing.

</details>

### Installation modes

One script, six stages. Run it whole, or one stage at a time.

| Command | What it does |
| :--- | :--- |
| `./install.sh` | every stage below, in dependency order |
| `./install.sh --list` | show the stages and stop |
| `./install.sh --stage python` | `.venv`, pinned dependencies, `pip install -e .` |
| `./install.sh --stage pdk` | GF180MCU via volare into `$PDK_ROOT` |
| `./install.sh --stage eda` | Magic, netgen and **KLayout** into `$MG_TOOLS_ROOT` — only what is missing or incompatible |
| `./install.sh --stage shell` | `~/.mg/activate.sh`, the `mg` launchers, one `~/.bashrc` line |
| `./install.sh --stage agents` | repo-scoped `/mbg-*` adapters + the Codex plugin *(optional)* |
| `./install.sh --stage global` | `/mbg-*` for the whole user account *(optional)* |
| `./install.sh --deps` | print (or with `--yes`, install) OS build packages |
| `./install.sh --check` | full preflight, installs nothing; non-zero only on a real failure |
| `./install.sh --uninstall` | remove shell + agent integration; keeps venv, PDK and built tools |

`--check` and `--uninstall` accept `--stage` too, so you can inspect or undo a
single layer. `agents` and `global` are optional: if one does not complete the
install still succeeds, because MG itself works without the agent layer.

### Tool versions

| Tool | Requirement | Tested |
| :--- | :--- | :--- |
| Python | 3.10 – 3.12 | 3.10.20, 3.11.15 |
| Magic | **≥ the version the techfile names** (`requires magic-8.3.411`) | 8.3.669, 8.3.681 |
| netgen | ≥ 1.5.200, must terminate in `-batch` | 1.5.322, 1.5.323 |
| **KLayout** | **required for DRC sign-off** — ≥ 0.30.9 (the GF180 deck warns that parallel runs below this hit KLayout issue #2339) | 0.30.9 |
| PDK | `gf180mcuD` via volare, incl. `libs.tech/klayout/tech/drc/gf180mcu.drc` | — |
| ngspice | optional — simulation only | 45 |

KLayout is no longer optional: without it there is no foundry-deck DRC, and
the sign-off gate reports `CONFIGURATION_FAILURE` rather than passing on
Magic alone. Point MG at a binary with `MG_KLAYOUT=/path/to/klayout` if it
is not on `PATH` — note the **`klayout` pip package is not sufficient**: it
ships no executable and cannot run the deck's Ruby DSL.

The Magic floor is read from *your* installed techfile rather than hard-coded,
so the check tracks the PDK you actually have. An exact-version pin would
reject working installations for no reason.

### Environment variables

`source scripts/activate_mg.sh` sets all of these — and once the `shell`
stage has run, every new shell has them already. You shouldn't need to export
them by hand. Any value you set first is respected.

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `PDK_ROOT` | `$HOME/.volare` | where PDKs live |
| `PDK` | `gf180mcuD` | active PDK |
| `PDKPATH` | `$PDK_ROOT/$PDK` | active PDK root |
| `STD_CELL_LIBRARY` | `gf180mcu_fd_sc_mcu7t5v0` | standard cells |
| `MG_TOOLS_ROOT` | `$HOME/.local/mg-tools` | where MG builds EDA tools |
| `MG_HOME` | `$HOME/.mg` | activation script and the `mg` launchers |
| `MG_ROOT` | the clone | repository root |
| `MG_VENV` | `<repo>/.venv` | MG's Python environment |
| `MG_MAGIC` / `MG_NETGEN` | — | pin an exact executable |
| `MG_KLAYOUT` / `MG_NGSPICE` | — | pin an exact executable |
| `MG_MAGIC_ROOT` / `MG_NETGEN_ROOT` / `MG_KLAYOUT_ROOT` | — | pin a prefix (`<prefix>/bin/<tool>`) |
| `MG_TOOL_TIMEOUT` | per tool | seconds before an EDA call is killed |
| `MG_MAGIC_TIMEOUT` / `MG_NETGEN_TIMEOUT` | 900 | per-tool override |

`PDK_ROOT` has to exist **before** anything imports gLayout, which reads it at
import time. `import mg` sets it for you, so this is handled even if you
forget — but a wrong value is still your value.

### Which binaries am I actually running?

Every run prints what it resolved, because "there is a `magic` on PATH" and
"Magic can drive this PDK" are different claims:

```text
[TOOLS] magic: $HOME/.local/mg-tools/magic-8.3.681/bin/magic (8.3.681, via MG_TOOLS_ROOT)
[TOOLS] netgen: $HOME/.local/mg-tools/netgen-1.5.323/bin/netgen (1.5.323, via MG_TOOLS_ROOT)
[TOOLS] klayout: $HOME/.local/mg-tools/klayout-0.30.9/bin/klayout (0.30.9, via $MG_KLAYOUT)
```

Resolution order, per tool: `MG_<TOOL>` → `MG_<TOOL>_ROOT` → `$MG_TOOLS_ROOT`
→ `PATH`. A tool is accepted only after a version check *and* a functional
probe. If you name one explicitly and it doesn't work, that's an error — MG
will not quietly run a different one instead.

KLayout is the case this matters most for. Several distributions ship no
`klayout` package at all, so the working binary often lives somewhere `PATH`
never looks; the `shell` stage pins it by absolute path for exactly that
reason.

### Verify the install

Run the installer preflight and the tool-surface environment report:

```bash
./install.sh --check
scripts/mg doctor
```

These checks report tool paths, versions, PDK availability and missing
components. A preflight result is environment evidence; it does not prove
that a circuit passes DRC, LVS or electrical specifications. KLayout is
required for the dual-engine physical sign-off gate; ngspice is required
for simulation and extracted specification checks.

Run the cheapest relevant regression first:

```bash
python tests/test_complexity_ladder.py --mode metrics
python -m pytest tests/ -q
```

Physical regressions require the installed PDK and EDA tools and are opt-in
under pytest:

```bash
python tests/test_all_designs.py
MG_RUN_DESIGNS=1 python -m pytest tests/test_all_designs.py -q
python tests/test_complexity_ladder.py --mode full
```

Fixture counts and runtimes change. Inspect the actual test summary and
reports rather than an earlier pass count. The physical `all_pass` gate
requires Magic DRC, dual-engine DRC reconciliation, LVS and internal
connectivity; extracted simulation and specifications are additional gates.

### Installation locations and removal

| Location | Contents |
| :--- | :--- |
| `<repo>/.venv/` | Python environment |
| `$PDK_ROOT` (default `$HOME/.volare`) | Installed PDK versions |
| `$MG_TOOLS_ROOT` (default `$HOME/.local/mg-tools`) | Local EDA builds and sources |
| `$MG_HOME` (default `$HOME/.mg`) | Activation and launchers |

`./install.sh --uninstall` removes shell and agent integrations while
retaining the virtual environment, PDK and EDA builds. `--stage` can target
one integration layer. Review shared installation locations before removing
anything manually; they may serve other projects.

## Container alternative

Local installation is the supported path. The IIC-OSIC-TOOLS container
remains available if you'd rather not install EDA tools at all:

<details>
<summary>Container instructions</summary>

```bash
./scripts/container/start_chipathon_vnc.sh     # Linux/macOS
.\scripts\container\start_chipathon_vnc.bat    # Windows
```

Use the address and access settings printed by the launcher. Review the launcher's container configuration before exposing a VNC service beyond localhost.

The launcher mounts `projects/chipathon2026/designs/` at `/foss/designs`
and the repository at `/foss/mg`. Use `/foss/designs` for GUI libraries and
`cd /foss/mg` for repository-root CLI examples.

Inside the container:

```bash
cd /foss/mg
unset PYTHONPATH PYTHONHOME LD_LIBRARY_PATH
source /headless/conda-env/miniconda3/etc/profile.d/conda.sh
conda activate GLdev
export MG_PYTHON="$CONDA_PREFIX/bin/python"
export PDK_ROOT=/foss/pdks PDK=gf180mcuD PDKPATH=/foss/pdks/gf180mcuD
export STD_CELL_LIBRARY=gf180mcu_fd_sc_mcu7t5v0
```

The container supplies a separate EDA toolchain. Run `scripts/mg doctor`
inside it before generating layouts; do not assume host tool versions apply.
</details>

---
