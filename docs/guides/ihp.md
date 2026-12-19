# IHP SG13G2 and SG13CMOS5L

Use `--pdk sg13g2` or `--pdk sg13cmos` explicitly. Both technologies share
MOS model names and some GDS layer numbers. Their upper metal stacks and
available devices differ. Keep decks, includes and run evidence separate.

| Setting | SG13G2 | SG13CMOS5L |
| --- | --- | --- |
| Canonical ID | `ihp-sg13g2` | `ihp-sg13cmos5l` |
| Short names | `sg13g2` | `sg13cmos`, `sg13cmos5l` |
| LV / HV MOS | 1.2 / 3.3 V | 1.2 / 3.3 V |
| [Hybrid deep N-well](multi-pdk.md#hybrid-deep-n-well) | nBuLay 32/0 | Prohibited by rule 3.2 |
| Physical metal stack | Metal1–5, TopMetal1–2 | Metal1–4, TopMetal1 |
| Planar windings | TopMetal2 over TopMetal1, Metal5 over Metal4 | TopMetal1 over Metal4, Metal3 over Metal2 |
| Simulation catalogue | 17 entries including NPN HBTs and MIM | 12 entries including PNP and MOM |
| Standalone generation | 4 MOS PCells and 9 planar structures | 4 MOS PCells and 9 planar structures |

## Install and inspect

Use the repository virtual environment, ngspice with OSDI support, an
OpenVAF or OpenVAF-R compiler on PATH, Magic with Tcl, Netgen and KLayout.
The installer downloads a SHA-256-pinned
[IHP-Open-PDK revision](https://github.com/IHP-GmbH/IHP-Open-PDK/tree/e73adb4045731ddec21634146d536380057f6a26),
builds the Verilog-A modules for both variants and keeps the upstream
sibling symlinks intact. It leaves the active GF180/SKY130 installation and
the user's ngspice startup file untouched.

```bash
.venv/bin/python scripts/install_ihp.py
scripts/mg pdk list
scripts/mg doctor --pdk sg13g2
scripts/mg pdk info --pdk sg13cmos
scripts/mg device list --pdk sg13g2
```

For an offline installation add `--archive <pinned-tar.gz>`. The default
destination is `<sys.prefix>/share/mg/ihp`. The installer refuses an existing
destination. To install alongside other versions use `--dest <new-root>`
and set `PDK_ROOT` to that root. A matching PDKPATH or an existing variant
under PDK_ROOT takes precedence over the virtual environment. Keep both
directories together even if only using CMOS5L. An external installation
needs the compiled OSDI files in each variant's `libs.tech/ngspice/osdi`.

## Simulate and characterize

```bash
scripts/mg sim run tests/netlists/ihp/inverter.spice --pdk sg13g2 \
  --analysis op --corner tt --supplies '{"IN":0,"VDD":1.2,"VSS":0}' --probes OUT
scripts/mg device generate --kind nmos_lv --width-um 1 --length-um 0.18 \
  --pdk sg13cmos --wait-s 180
scripts/mg device characterize --kind all --pdk sg13g2 --wait-s 1200
scripts/mg device generate --kind all-planar --pdk sg13cmos --wait-s 900
scripts/mg device functional --kind transformer --benchmark --pdk sg13g2 --wait-s 900
```

Instantiate MOS subcircuits with X, a total width, explicit SI suffixes,
and `ng` for gate count. The order is drain, gate, source, body. The MOS
corners are tt, ss, ff, sf and fs. Resistors, capacitors and bipolar devices
use their respective nominal sections when a MOS corner is selected.
Check `pdk info --section sim` for the file and section mappings. The 1.08
to 1.32 V range is a local LV benchmark choice.

The standalone MOS kinds are `nmos_lv`, `pmos_lv`, `nmos_hv` and `pmos_hv`.
They use the PDK's Magic PCells with body contacts and M1 terminals.
Characterization requires dual DRC, Netgen LVS, full RC and paired 21-point
ngspice sweeps. [Planar devices](devices.md) instead use terminal net
comparison, coupled capacitance from Magic and sheet/via resistance from
the nominal ITF. The technology LEF supplies conductor heights. The
[RF fit](planar-functional.md) is specific to the tested operating point.
The legacy `inductor generate` command remains GF180-only. Select
`device generate --kind spiral` for IHP.

## Verification scope

For an existing GDS use `verify drc`, `verify lvs` and `verify pex --mode 3`
with the explicit matching PDK. MG uses Magic full DRC and the variant's
KLayout main tables in flat mode. Check the terminal order in each extracted
subcircuit. An isolated cell check cannot qualify a complete die.

## Automatic SPICE to GDS

```bash
scripts/mg layout generate tests/netlists/ihp/ota.spice --pdk sg13g2 --wait-s 180
scripts/mg layout generate tests/netlists/ihp/nand.spice --pdk sg13cmos5l --wait-s 180
```

Use one flat subcircuit, X instances and literal SI dimensions.
The default [DesignContext flow](multi-pdk.md#default-analog-layout)
uses the shared analog placer, ABBA planner and grid router. The SG13
adapter supports single-row LV MOS with ng or m, local body ties, native
passives and BJTs. Use the explicit compact backend for HV arrays or
shared diffusion. Normal rows, fixed positions, groups and ordering use
DesignContext coordinates. Supply a routing_style to replay old slot hints.
Verify physical and electrical results independently for each technology.

## Explicit SG13 backends

Use `--hints '{"routing_style":"compact"}'` for the original general router,
or `--hints '{"routing_style":"analog"}'` for eligible guarded OTAs.
Legacy shared_diffusion, shared_drain, locked and common_centroid options
also select the SG13 backend. The following geometry and verification
details describe these explicit modes. The compact router
uses M1 contacts, vertical M2 escapes, horizontal M3 buses and external
M4 trunks across rows. It reads back islands, cuts, channel centres and
shared active regions from GDS before physical checks. Check
`layout.json`, `verification.json`, the GDS, SVG, LEF and Verilog interface.
Review inferred signal directions before using an analog block.

| Device | Input and coverage |
| --- | --- |
| LV/HV MOS | `sg13_{lv,hv}_{nmos,pmos}`, D G S B, W total, L and optional positive integer ng, m. W/ng and L on the 10 nm grid up to 9.99 µm. |
| Resistor | `rsil`, `rppd`, `rhigh`, two terminals plus substrate, W and L. |
| Capacitor | G2 `cap_cmim`, CMOS5L `cap_cmomf`, two terminals, W and L. |
| PNP | Both variants, `pnpMPA`, C B E, a=1.4p p=5.4u or a=2p p=6u (default). |
| NPN | G2 `npn13G2`, C B E BN, we=70n le=0.9u. L uses we=70n, le=1–2.5u. V uses we=120n, le=1–5u. See the Magic dependency below. |

Substrate ties must agree. Expansion is capped at 256 physical units.
The telescopic OTA regression exercises 17. A limit on expansion does not establish
the maximum routable circuit complexity.

### Guarded OTA placement

For both SG13 variants, automatic placement recognizes the NMOS input
pair, tail current source and PMOS mirror from connectivity. The
telescopic variant also recognizes the two common-gate cascode pairs.
Use the original total widths and gate counts. These commands retain
the same electrical source while comparing the two layouts.

```bash
scripts/mg layout generate tests/netlists/ihp/ota_centroid.spice --pdk sg13g2 --layout-profile professional --hints '{"routing_style":"compact"}' --wait-s 300
scripts/mg layout generate tests/netlists/ihp/ota_centroid.spice --pdk sg13g2 --layout-profile professional --hints '{"routing_style":"analog"}' --rc-candidates 4 --wait-s 300
```

Replace `sg13g2` with `sg13cmos5l` for the second process. The automatic
template requires SG13 LV MOS, one tail unit, equal sizes within each
pair and uniform unit counts across pairs. The five-transistor version
accepts one or two units per member. The nine-transistor version requires
two. The pitch family uses a 20 nm sizing grid with per-unit W from 1 to
4 µm, pair L from 0.45 to 0.55 µm and tail L from 0.4 to 0.6 µm.
Always check the generated geometry at the requested sizes.

* A one-unit pair uses two mirrored PCells. A two-unit pair uses opposite
  AB and BA rows. Separate cascode PCells preserve the branch nets.
  Inspect `layout.json` for `row_roles` from bottom to top, matching
  grids, centroids, sharing and individual terminal coordinates.
* Edge dummies on both sides use the active finger dimensions, with
  D, G, S and B tied to the bulk. Verify the count against
  `lvs.summary.dummies_compared`. PCell body rings connect to the
  supply network. A contacted substrate ring surrounds the block.
  These are guarded individual PCells. Dummy pitch includes guard spacing.
* Metal1 ties local bodies and sources. Metal2 and Metal4 carry horizontal
  signals, with Metal3 vertical paths and pin access. The horizontal
  Metal3 supply bars put VDD at the top and VSS at the bottom.
* The professional profile requires full RC and a maximum 2% difference
  relative to the pair mean for both worst effective gate resistance
  and external discrete capacitance. This is a layout target, independent
  of the foundry checks. In `metrics.extracted_rc`, a coupling capacitor
  contributes to each connected port load, and once to the discrete total.
  Intrinsic device capacitances are excluded. The worst effective resistance
  solves the extracted resistor mesh from each port to its device terminals.
* The pitch search keeps the topology and rejects increases in either
  differential mismatch. Check `rc_search.json` for selection and reasons.
  To fix a pitch, set only `routing_style` to `analog`, `analog_dense`,
  `analog_wide` or `analog_close` and omit the search. Explicit template
  requests reject unsupported devices and manual constraints.
* Other netlists, placement edits and explicit placement hints use the
  general placement engine. Use `compact` to replay the previous router.

### Matching and manual placement

```bash
scripts/mg layout generate tests/netlists/ihp/ota_centroid.spice --pdk sg13g2 --wait-s 180
scripts/mg layout plan tests/netlists/ihp/inverter.spice --pdk sg13cmos5l --hints tests/netlists/ihp/manual.json
scripts/mg layout edit tests/netlists/ihp/ota_centroid.spice --pdk sg13g2 --edits '{"move":{"XM2":{"dx":0,"dy":2}},"lock":["XM2"]}'
scripts/mg layout generate tests/netlists/ihp/bridge.spice --pdk sg13cmos5l --hints tests/netlists/ihp/bridge.json --wait-s 180
```

* Automatic ABBA uses matched differential pairs and diode-connected
  current mirrors with equal, even physical counts. Set ng=2 on each
  member for two fingers. The single-finger OTA retains its original
  widths. Explicit `"common_centroid":true` also allows equal width splitting
  of eligible odd counts. Splitting changes the PSP operating point.
  Recheck the original schematic against PEX. Set false to disable inference.
* Two compatible MOS units can occupy one guarded two-gate PCell with
  a common source or drain. Neighbouring series devices can share an
  internal two-terminal node. Set `"shared_diffusion":false` to isolate units.
* Set `rows` and `order` to reserve slots. Larger row numbers are nearer the
  bottom. Use `fixed` with lower-left x/y in µm including terminal escapes
  on a 5 nm grid. Keep routing channels clear. `layout edit` accepts
  move (x/y or dx/dy), lock and unlock. A matched group moves as a unit.
  Replay the returned hints.json with `layout generate --hints`. Plan and
  edit produce placement previews only. Rerun generation to verify.
* Use `"groups":[{"kind":"common_centroid","devices":["XM1","XM2"]}]`
  for an explicit pair or `"row_pattern":[{"row":0,"pattern":["XM1","XM2","XM2","XM1"]}]`
  for finger order. Check measured centroids in layout.json. A requested
  row order by itself does not guarantee matching.
* The bridge example uses a 2×2 array of equal resistors. Assign two
  partitions in the array's common_centroid field to require equal geometric
  centres. Move arrays through their definitions. The current router
  uses fixed track directions and rejects unsupported GF180 hints.

### Physical and electrical evidence

The CLI requests full RC by default. Use `sim run --post-layout` on the
returned PEX. For full RC, the IHP script disables network
simplification and sets Magic's minimum resistor threshold to 1 milliohm.
This preserves small terminal networks on isolated HBT cells. Some
individual terminals still have no resolved resistance, especially the
HBT base and collector. Check `metrics.extracted_rc.unresolved_ports`.
A valid structural PEX check does not guarantee all port resistances.

### Routing comparison

```bash
scripts/mg layout generate tests/netlists/ihp/miller_cmim.spice --pdk sg13g2 --hints '{"routing_style":"compact"}' --wait-s 300
scripts/mg layout generate tests/netlists/ihp/miller_cmim.spice --pdk sg13g2 --hints '{"routing_style":"reference"}' --wait-s 300
scripts/mg layout generate tests/netlists/ihp/telescopic.spice --pdk sg13cmos5l --hints tests/netlists/ihp/telescopic.json --wait-s 300
```

The general `compact` router puts signal access over the local M3 route.
It packs disjoint intervals on the same track, scores alternative orders
by M2 escape length and retains full-width supply bars. Each M2/M3
connection uses two cuts on signals and four on supplies. Pin positions
can change. Regenerate LEF alongside GDS. `reference` uses separate tracks,
one cut per drop and right-edge signal pins. Keep all other hints and the
schematic identical when comparing. For a repeated MOS specify
`"shared_drain":["XM1"]` to share its drain. The default infers this on a
two-finger NMOS driving two NPN emitters. An empty list disables inference.

`metrics.extracted_rc.discrete_capacitance_ff` sums each explicit C once,
including coupling and any distributed MOM. Model-internal capacitance
is excluded. The metric is unsuitable as a single-node effective load.
`max_port_to_terminal_ohm` grounds one port at a time and computes the
largest equivalent resistance to a reachable X-device terminal by solving
the extracted conductance matrix. Parallel paths matter. Values for
unresolved ports are omitted. Compare the two metrics separately because
via arrays trade extra metal area for lower resistance.

### SG13G2 HBT verification

Magic 8.3.709 stops its cross-plane CIF seed search at the first matching
tile. The L and V collectors form two separate active islands within one
NPN region. The stock executable flags the second collector as unrelated.
The optional offline build below continues that search across all
overlapping seed tiles for CIF bloat-all into a native plane. It uses a
pinned local Git revision of Magic and leaves the installed PDK, DRC
rules, source checkout and normal Magic executable unchanged.

```bash
# The local Magic repository must contain 6ca126a72484ac58d1a7116fe5a32ce162b9a15c
.venv/bin/python scripts/build_ihp_magic.py /path/to/magic --tcl-lib /path/to/tcl/lib
scripts/mg layout generate tests/netlists/ihp/hbt.spice --pdk sg13g2 --wait-s 300
MG_IHP_HBT_MAGIC=stock scripts/mg verify drc /path/to/hbt_triplet.gds --pdk sg13g2 --wait-s 300
```

Requires a local C build toolchain, Git, make, tar and Tcl/Tk headers.
The private engine lives in the virtual environment. The original executable
fingerprint must match the build manifest. Without this build, or with
the stock override, MG reports any Magic disagreement. Look for
`ihp-magic-cif-bloat-all` and the run's `ihp_hbt_drc.json` with source and
binary hashes. KLayout checks the same polygons independently. The
negative regression inserts unrelated active in TRANS and requires
Magic to reject it. G2 emitter-to-Metal1 extraction compatibility is
recorded separately and never changes DRC.

For CMOS5L MOM, native KLayout LVS must recognize the capacitor and
match the schematic. Netgen compares the extracted device netlist as a
second check. Magic PEX represents the MOM through extracted capacitance.
The RC and biased mirror fixtures exercise these paths. A standalone MOM
without an extracted device does not satisfy the default PEX evidence gate.
Measure the cutoff on both decks before accepting filter performance.

## LibreLane with native standard cells

```bash
scripts/mg rtl generate --config tests/rtl/ihp/count_sg13g2.json --wait-s 600
scripts/mg rtl generate --config tests/rtl/ihp/count_sg13cmos5l.json --wait-s 600
scripts/mg rtl generate --config tests/rtl/ihp/mixed_sg13g2.json --wait-s 600
scripts/mg rtl generate --config tests/rtl/ihp/mixed_sg13cmos5l.json --wait-s 600
```

Use a local Unix Docker daemon and a locally installed LibreLane 3 image
with compatible Magic. The installer sets `MG_LIBRELANE_IMAGE_ID`.
The stock 3.0.17 image's Magic 8.3.623 cannot read the SG13CMOS5L deck.
MG runs offline and does not pull images. The wrapper mounts both PDK
trees read-only and translates CELL_LIBS into LIB in the container.
`--prepare-only` snapshots sources and verifies any requested SPICE macros.
It leaves LibreLane at NOT RUN. The snapshot relies on the MG launcher
for the Tcl mounts and PDN configuration.

The optional `spice_macros` list in an IHP `mg.rtl/1` file binds a
repository-relative source to each flat RTL instance. For example,

```json
"spice_macros": [
  {"netlist": "tests/netlists/ihp/inverter.spice", "instance": "u_custom", "location": [60, 70]}
]
```

With no explicit hints or pin configuration, mixed RTL compositions use
the SG13 native generator with shared diffusion disabled. This gives the
inverter its directional interface and Metal3 supply access. An explicit
macro pin configuration, placement hints or an existing package retains
precedence. Check both port directions and power reach when overriding it.

Use LV MOS, VDD and VSS pins, orientation N and lower-left coordinates
in µm. Place the macro across both VPWR and VGND stripes. MG connects
Metal3 to the PDK vertical grid, TopMetal1 on SG13G2 and Metal4 on
SG13CMOS5L. A disconnected grid fails qualification. The example counter
uses the inverter on enable. Check `qualification.json` and the final GDS,
DEF, LEF, netlists, nominal SPEF and metrics under the run directory.

Qualification checks source macro LVS at transistor level and top LVS
at the macro interface. The flow checks Magic and KLayout DRC, stream-out
XOR, placement and embedded macro polygons, antenna and power grid
errors, and digital setup and hold across fast, typical and slow corners
with nominal interconnect. SPICE macros have no Liberty arcs, so paths
through them are outside STA. IHP exports [versioned digital and mixed IP](multi-pdk.md) alongside the raw LibreLane views.
The optional testbench uses measured nominal PEX logic in RTL and gate simulations. No CVC,
full-chip analog co-simulation or tapeout certification is implied.

Run the live matrix with the installed tools and image.

```bash
MG_TEST_IHP_EDA=1 .venv/bin/pytest -q tests/test_ihp_flow.py
```

The complex cases cover a telescopic OTA, a unity-gain two-stage Miller
buffer with MIM or MOM compensation, a dual-output cascode mirror and
an SG13G2 HBT differential pair. The mirror uses VREF=0.75 × nominal
test supply and output biases of 0.70, 0.85 and 1.00 V. The analog
regression compares discrete extracted C and equivalent output resistance
between the compact and reference routes with the same netlist.
Use `-k complex_analog` for these cases or `-k hbt_drc` for the isolated
HBT devices and the unrelated-diffusion controls.

The matrix checks digital truth tables, the direction of a three-point
OTA DC response and nominal schematic versus extracted output agreement
within 10 mV. It also runs the four LibreLane examples. Set `MG_TEST_IHP_PVT=1`
alongside `MG_TEST_IHP_EDA=1` to repeat the DC checks on tt, ss, ff, sf
and fs at −40, 27 and 125 °C with 1.08/1.20/1.32 V for LV and
3.0/3.3/3.6 V for HV. These are benchmark points. The digital cases
require a DC output within 10% of the expected rail. The separate
`tests/rtl/ihp/tb.v` exercises 100 clock cycles with a zero-delay inverter
model. Define MIXED for the active-low enable variant.
