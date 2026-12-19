# Planar spiral inductors

Use `scripts/mg inductor generate` or the local MCP tool `inductor_generate`
to draw a two-terminal GF180MCU-D spiral. The generator takes explicit
dimensions or sizes the outer diameter for a target inductance.
It runs independently of transistor placement and the SPICE netlist parser.

## Generate and inspect

```bash
scripts/mg inductor generate --name oct_3n --shape octagon --turns 4 \
  --target-nh 3 --width-um 6 --spacing-um 2 --frequency-ghz 1 --wait-s 600

scripts/mg inductor generate --name sq3 --shape square --turns 3 \
  --outer-um 160 --wait-s 600
```

The first example selects 153.63 µm across the outer flats. Its estimated
inductance is 2.99996 nH. The two leads extend the height to 167.63 µm.
Open the SVG in the result's `artifacts.preview` to inspect the actual GDS
contours, pin locations and layer colors. Add `--preview-only` to skip
DRC, ngspice, PEX and openEMS. That mode returns `NOT RUN` with exit code 3.

| Option | Default | Accepted values |
| --- | --- | --- |
| `--name` | `spiral_inductor` | Safe cell identifier up to 32 characters |
| `--pdk` | `gf180mcuD` | GF180MCU-D five-metal stack only |
| `--shape` | `octagon` | `square` or `octagon` |
| `--turns` | 3 | 1–20 whole turns |
| `--width-um` | 6 | 2–10 µm in 0.01 µm increments |
| `--spacing-um` | 2 | 0.6–50 µm in 0.005 µm increments |
| `--outer-um` | 160 | Up to 1000 µm, in 0.01 µm increments, excluding leads |
| `--target-nh` | unset | Replaces `--outer-um` and keeps all other winding parameters fixed |
| `--frequency-ghz` | 1 | 0.001–100 GHz for the ideal series RL check |

The minimum diameter leaves room for all tracks, gaps, the last corner and
the inner landing. In target mode MG reports the feasible estimate range
when the request falls outside it. It chooses the closer of the two adjacent
diameters on the sizing grid.

## Views and connections

Each run under `~/mg/runs/` (or the configured output root) contains
`inductor.json` with schema `mg.inductor/1`, PDK revision, parameters,
geometry, model assumptions, checks, relative view paths and SHA-256 hashes.

| File | Use |
| --- | --- |
| `views/gds/<name>.gds` | Metal5 winding, Metal4 underpass, two Via4 arrays and P/N labels |
| `views/lef/<name>.lef` | Two Metal5 access windows and Metal1–5 routing obstructions over the rest of the block |
| `docs/<name>.svg` | Scaled view from the GDS contours |
| `views/spice/<name>.spice` | Series RL subcircuit with terminal order P N |
| `views/spice_em/<name>_em.spice` | After a passing openEMS run, separate P N series RL fit at the operating frequency with an ngspice port check. Use it alone for the fitted impedance. |
| `views/spice/impedance.cir` | Unit-current AC testbench. Run `ngspice -n -b impedance.cir` from this directory |
| `views/spice/ngspice.log` | AC output when ngspice ran |
| `verification/result.json` | Magic and KLayout reports after DRC |

P connects to the outer winding. N reaches the inner end through Metal4.
The underpass crosses the intervening turns without vias. The GDS uses
1 nm database units and a 5 nm manufacturing grid. Reserve the aperture
from unrelated circuitry and review fill, adjacent structures and return
currents in the parent design.

## Extracted RC and openEMS

The default run attempts both stages. Use `--skip-em` for RC only or
`--skip-pex` to omit the RC check. Skipped stages are `NOT RUN` and the
overall status is at most `PARTIAL`. A missing solver leaves earlier views
and evidence available. A CLI timeout with exit 4 means the job continues
locally. Use `scripts/mg job wait <id>` to collect the result.

```bash
scripts/mg inductor generate --name oct_3n --turns 4 --target-nh 3 \
  --frequency-ghz 1 --em-start-ghz 0.1 --em-stop-ghz 10 --em-points 21 \
  --wait-s 600
```

| File | Contents |
| --- | --- |
| `pex.json` | Sheet R, total substrate C, mesh change and RC simulation result |
| `pex/<name>.pex.spice` and `pex/pex_provenance.json` | Raw Magic coupled capacitance extraction and GDS provenance |
| `pex/<name>.rc.spice` | Reduced RC ladder, terminal order P N SUB |
| `pex/post_layout.cir` and `pex/ngspice.log` | DC and AC verification with N and SUB grounded |
| `em.json` | openEMS status, runtime, mesh size, time window, L, Q and impedance at the operating point |
| `em/input.json`, `em/worker.py`, `em/openems.xml` | GDS polygons, stack, simulation settings, local driver and solver geometry |
| `em/solver.log`, `em/openEMS_stats.txt` | Solver messages and actual time steps |
| `em/port_ut_1`, `em/port_it_1`, `em/port.csv` | Time-domain voltage and current plus complex spectra |
| `em/response.svg`, `em/impedance.csv` | Impedance, equivalent series inductance, series Q and reflection over the sweep |
| `em/<name>.s1p` | One-port Touchstone, real and imaginary S11 at 50 Ω |

### RC method

Magic sees a single continuous net through the coil. MG uses its mode 2
total substrate capacitance and independently solves DC conduction on
the saved GDS. KLayout triangulates Metal4 and Metal5. Each Via4 cut
connects the nearest mesh vertices with the nominal PDK cut resistance.
Sheet resistance comes from the nominal technology LEF. P and N contact
windows have fixed potentials. The check requires current balance and a
change of at most 5% in resistance after mesh refinement.

MG assigns the total C by metal area to 17 nodes ordered by DC potential,
with 16 equal resistors between them. It compares ngspice DC and complex
AC impedance with an independent ladder calculation. Run
`ngspice -n -b post_layout.cir` from `pex/` to repeat the check.
This is a reduced interconnect model. It omits inductance and interturn C.
Use the original Magic netlist only as capacitance evidence. An ordinary
transistor full-RC or LVS gate would require devices absent from this spiral.
Avoid adding this RC ladder to the measured openEMS impedance, which
already includes conductor and substrate effects.

### Local openEMS setup

Use Python bindings for openEMS and CSXCAD in the MG environment or a
locally installed IIC-OSIC-TOOLS image. MG uses native Python first.
The fallback uses `hpretl/iic-osic-tools:chipathon26-fixed` or a local
image named by `MG_OPENEMS_IMAGE`. It requires a local Docker Unix socket
and never pulls an image. The solver container runs without network access
and mounts only the run's `em/` directory. The Python driver reads
`input.json` and writes its results there. To rerun manually, copy those
inputs and `worker.py` to a fresh working directory with openEMS installed.

| Control | Default | Meaning |
| --- | --- | --- |
| `--em-start-ghz`, `--em-stop-ghz` | f/10, 10f | Logarithmic sweep clipped to 0.001–100 GHz containing the operating frequency f |
| `--em-points` | 21 | 2–401 samples plus f if absent |
| `--em-steps` | 90000 | Fixed record length from 1000 to 1000000 time steps |
| `--em-end-db` | −36 | Solver energy decay threshold from −80 to −30 dB |
| `--em-grid-um` | min(width/3, spacing/1.6) | In-plane maximum pitch inside the coil. Reduce to check spatial convergence, minimum 0.1 µm |
| `--em-excitation-ghz` | 200 | Gaussian cutoff from 20 to 500 GHz, at least twice the sweep stop |
| `--substrate-s-m` | 10 | Assumed silicon conductivity from 0 to 10000 S/m |

The solver uses the PDK Magic heights and thicknesses, nominal LEF sheet
resistances and actual GDS polygons. The two via arrays are effective
conductive boxes preserving parallel DC cut resistance. Assumptions include
100 µm silicon with relative permittivity 11.9, uniform oxide with relative
permittivity 3.9 through 2 µm above the Metal5 center, a PEC backside and
Mur boundaries on the other faces. A 350 Ω driven lumped port spans the
P–N gap. The extracted impedance uses total voltage divided by total current.
The reference for S11 is 50 Ω. The in-plane mesh expands outside the coil.
A 3 million cell limit bounds local runs.

## What PASS covers

- MG checks GDS connectivity, labels, vias, grid and LEF pin coverage.
  Magic and KLayout must each report zero DRC violations.
- The analytical RL check compares ngspice with the Mohan current-sheet
  estimate and nominal series resistance. The sizing target uses this model.
- The extracted RC checks above must pass.
- The openEMS run uses the entire time window. A modulated Gaussian
  centered at 55% of the cutoff reduces residual DC excitation. For limits
  below −42 dB the center moves to 61% with the same upper cutoff.
  Check the signal level at the low end of the requested band. The higher
  of the last two energy samples relative to the sampled peak must meet
  the requested decay threshold. Incomplete traces fail the check.
  Inspect `em/openEMS_run_stats.txt` and `residual_db` in the report. The port
  spectra must agree with the Fourier transforms of the stored signals.
  Removing the last 10% of the traces may change complex impedance by at
  most 3% across the sweep. The resistance must be positive and the operating
  point inductive. MG keeps partial results and explains unmet checks in
  `checks.em.reasons`. Equivalent series L = X/(2πf) and Q = X/R are reported
  only for positive reactance and resistance.

These are screening checks. The sweep does not certify spatial convergence,
de-embed the feed, guarantee an RF specification or validate the assumed
dielectric stack. Repeat with a finer grid and a stricter decay criterion,
and verify stack parameters and neighboring structures before RF use.
LVS remains `NOT AVAILABLE`. The standalone views do not qualify the cell
as an IP package.
