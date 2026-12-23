# MG · Microelectronic Block Generator

**Take an analog circuit from a SPICE netlist to a layout you can inspect, extract, and integrate with RTL.**

MG continues the development of [Microelectronic Block Generator (MBG)](https://github.com/mthudaa/Microelectronic-Block-Generator). It brings analog layout, device generation, physical verification, and mixed-signal integration into one local workflow. You can run the entire command-line flow without an AI model or API key.

[Quick start](#quick-start) · [PDK support](#pdk-support) · [Command reference](docs/TOOLS.md) · [Installation](docs/setup/installation.md) · [Migration from MBG](docs/setup/installation.md#upgrading-from-mbg)

![MG workflow from SPICE through physical layout and verification to extracted simulation feedback](docs/assets/readme/mg-flow.gif)

[Static illustration](docs/assets/readme/mg-flow.png) · Built with [gLayout](https://pypi.org/project/glayout/) by the **OpenFASOC Team** and [gdsfactory](https://github.com/gdsfactory/gdsfactory).

## What’s new in MG 0.5.0

- **Free aspect ratio.** The outline follows the routed design. Blanket deep N-wells are opt-in, and device-required well isolation stays in place.
- **Verified area search.** Compare complete layouts with horizontal and native resistor banks. Keep the selected GDS, the full RC deck and the candidate report together.
- **Manual controls.** Lock Manhattan segments, place individual resistors at R90, or preserve the unit centres in a folded array.
- **Generated components and hierarchy.** Connect a reusable SPICE block to an RF component, place the blocks and check the parent connections.

Read the [layout controls](docs/guides/layout-controls.md) and [component guide](docs/guides/components.md) for examples and verification scope. Physical verification alone does not establish electrical performance or tapeout readiness.

## MG 0.4.0

- **Independent MOS body connections.** Hybrid placement reads the fourth MOS terminal and separates well domains. Try the [body-bias inverter](examples/spice/body_bias.spice) and [see the isolation guide](docs/guides/isolation-and-bjts.md#independent-mos-body-terminals) for process support.
- **Model-aware sizing.** MG checks finger width, gate length and grid alignment before layout. Wide devices can fold across rows and use additional contacts and metal straps. [Sizing and examples](docs/guides/design-flow.md#mos-dimensions-and-parallel-devices).
- **Capacitor arrays from SPICE.** Try the [five-bit CDAC](examples/spice/cdac5.spice) to see how MG groups parallel MIM capacitors and chooses a two-dimensional array. [Array controls](docs/guides/devices.md#capacitor-matrices).
- **Hierarchy and power checks.** Use `--top auto` to select a unique root. A full-RC layout can also provide [DC voltage-drop estimates](docs/guides/isolation-and-bjts.md#current-and-resistance-screening).

## Quick start

Start with a two-transistor inverter. This example creates a GF180MCU-D project, checks its netlist, calculates the DC operating point, and generates a layout with physical checks.

### 1. Install MG

**Docker is recommended** for Fedora and other Linux distributions, macOS, and Windows with WSL2. The tools run in Linux x86-64 containers. Use a local Docker engine with Buildx and allow tens of gigabytes for images and PDKs.

**Linux, macOS or a WSL2 shell**

```bash
git clone https://github.com/mthudaa/mg.git "$HOME/src/mg"
cd "$HOME/src/mg"
./install.sh docker
export PATH="${MG_HOME:-$HOME/.mg}/docker/bin:$PATH"
./install.sh docker --check
mg doctor
```

**Windows PowerShell** with [Docker Desktop and WSL2](https://docs.docker.com/desktop/features/wsl/). Enable WSL integration for your Linux distribution. Replace `Ubuntu` with its name.

```powershell
git clone https://github.com/mthudaa/mg.git "$HOME\src\mg"
Set-Location "$HOME\src\mg"
.\install.ps1 docker -Distro Ubuntu
.\install.ps1 docker -Check
mg doctor
```

The installer adds `mg` to the current PowerShell session. In a new session, run `.\install.ps1 docker -Distro Ubuntu -Check` from the checkout. Quote filenames such as `'@layout-args.json'` in PowerShell. See [Docker host setup](docs/setup/installation.md#docker-hosts) for requirements and limitations.

<details>
<summary>Prefer a native installation?</summary>

From the checkout, with Python 3.10–3.12 and the [native prerequisites](docs/setup/installation.md#prerequisites) installed, run

```bash
./install.sh native
source "${MG_HOME:-$HOME/.mg}/activate.sh"
./install.sh native --check
mg doctor
```

The complete native profile also uses Docker for LibreLane. See the [installation guide](docs/setup/installation.md) for individual stages and troubleshooting.

</details>

### 2. Create and run the inverter

```bash
mg project init first-inverter --template inverter --pdk gf180mcuD
cd first-inverter

mg netlist check --design first-inverter --pdk gf180mcuD
mg sim run --args @simulation.json
mg layout generate --args @layout-args.json
mg design status first-inverter
```

The project contains a SPICE source you can edit and two JSON files that capture the simulation and layout settings. Change a transistor width in `generated_netlist.spice`, rerun the checks, and compare the new layout with the first one. Use `mg project templates` to see other starting circuits.

### 3. Inspect the result

On a desktop with a working display, open the first layout in KLayout edit mode.

```bash
mg klayout result/layout/first_inverter.gds --pdk gf180mcuD
```

| File in the first run | What to look for |
| --- | --- |
| `result/layout/first_inverter.gds` | Device placement, routing, guard rings, and pins |
| `result/layout/first_inverter.pex.spice` | Extracted netlist for post-layout simulation |
| `result/layout/first_inverter.views.json` | Physical views and their provenance |
| `result/layout/constraint_report.json` | How the layout satisfies its constraints |

MG creates the project in the current directory. Successful stages copy their final files to `result/<stage>/` inside the project. A failed rerun leaves the previous delivery intact. Full logs, intermediate files, and earlier runs stay in `~/mg/runs/` or `$MG_OUT/runs/`. Run `mg design status first-inverter` to locate them.

> [!IMPORTANT]
> A successful extraction gives you a netlist. Simulate it under the intended loads, supply voltages, temperatures, and process corners before judging electrical performance. See [how to verify a design](docs/guides/design-flow.md).

## Update MG

From any directory, check the official `main` branch and apply a fast-forward update.

```bash
mg update --check
mg update
mg doctor
```

Finish running jobs first. MG preserves local edits and refuses to merge diverged
histories. Source-only updates reuse your installed tools. See the
[update guide](docs/setup/installation.md#updating-mg) for older installs and runtime refreshes.

## What you can build

| Task | Start here |
| --- | --- |
| Turn a custom SPICE subcircuit into GDSII | [Netlist and layout flow](docs/guides/layout.md) · [Manual placement and routing hints](docs/guides/layout-intent.md) |
| Match transistor pairs and passive arrays | [Common-centroid placement, dummies, and shared diffusion](docs/guides/matching.md) · [Isolation and BJTs](docs/guides/isolation-and-bjts.md) |
| Reduce interconnect parasitics | [Placement optimization](docs/guides/placement-optimization.md) · [Routing layers and constraints](docs/guides/routing-policy.md) |
| Generate passive and RF structures | [Device catalog](docs/guides/devices.md) · [Spiral inductors and openEMS](docs/guides/inductor.md) · [Planar-device measurements](docs/guides/planar-functional.md) |
| Package an analog or digital block for reuse | [Versioned IP packages](docs/guides/ip-package.md) · [Physical interfaces](docs/guides/macros.md) |
| Combine custom macros with digital logic | [RTL to GDSII](docs/guides/rtl.md) · [LibreLane integration](docs/guides/librelane.md) · [Multi-PDK examples](docs/guides/multi-pdk.md) |

### Explore a larger design

The [AMS examples](projects/ams8) pair analog SPICE blocks with RTL for a SAR ADC, DAC, PLL, and SERDES. The [mixed-signal MCU](projects/ams_mcu8/README.md) shows how an 8-bit CPU can interact with analog peripherals. These are design examples. Check the functional, physical, and timing results separately for your own implementation.

Try these commands from the repository root to explore the toolchain without starting a full digital implementation.

```bash
mg pdk list
mg device list --pdk gf180mcuD
mg layout plan tests/netlists/ota_5t.spice --pdk gf180mcuD
mg rtl generate --config examples/rtl/divider.json --prepare-only
```

The last command prepares the digital flow. Its implementation status stays `NOT RUN` until LibreLane executes. For Docker commands that launch LibreLane, use `mg --librelane` only in trusted workspaces. That option grants the container access to the local Docker socket.

## PDK support

| PDK ID | Nominal core supply | Standard-cell library |
| --- | ---: | --- |
| `gf180mcuD` | 3.3 V | `gf180mcu_fd_sc_mcu7t5v0` |
| `sky130A` | 1.8 V | `sky130_fd_sc_hd` |
| `ihp-sg13g2` | 1.2 V | `sg13g2_stdcell` |
| `ihp-sg13cmos5l` | 1.2 V | `sg13cmos5l_stdcell` |

Device models, isolation options, verification decks, and timing corners vary by process. Run `mg pdk info --pdk gf180mcuD` with your target ID before choosing devices. The [Sky130](docs/guides/sky130.md) and [IHP](docs/guides/ihp.md) guides describe process-specific constraints.

## Automation and development

Use `mg tools` to discover commands or `mg tools layout.generate` for a single input schema. Design commands return a `mg.result/1` JSON envelope. Look at `status`, `issues`, and `artifacts`. If a job is still running, collect it with `mg job wait <id>`.

The same tool registry is available through **MCP**. Configure the server name as `mg`, the executable as `scripts/mg` from the checkout, and the argument as `mcp`. See the [agent interface](docs/development/ai-interface.md) for client configurations.

- [Documentation index](docs/README.md) and [CLI reference](docs/TOOLS.md)
- [Architecture](docs/development/architecture.md) and [contribution guide](docs/development/contributing.md)
- [SPICE test circuits](tests/netlists), [RTL examples](examples/rtl), and [verification tests](tests)

## Origins and credits

MG builds on [Microelectronic Block Generator](https://github.com/mthudaa/Microelectronic-Block-Generator), developed by Team D08 for the SSCS Chipathon 2026 gLayout track.

| Contributor | Area |
| --- | --- |
| M. Taufiqul Huda | Analog design, placement, routing, and simulation |
| Ahmad Jabar Ilmi | Physical verification and automation |
| Moh. Jabir Mubarok | Agent tools, integration, and experiment metadata |

We thank the **OpenFASOC Team** for [gLayout](https://pypi.org/project/glayout/) and the developers of gdsfactory, KLayout, Magic, Netgen, ngspice, openEMS, LibreLane, and the open PDKs.

MG is distributed under the [Apache License 2.0](LICENSE). External tools, PDKs, and libraries retain their own licenses.
