# A small mixed-signal MCU

This project exercises MBG analog macros alongside an 8-bit CPU. It is a
core demonstration on **GF180MCU D, 3.3 V, 27 C**. The target includes eight
GPIO channels, an independent 4-bit DAC, a 1 ksample/s 4-bit SAR ADC and an
internally biased nominal 1.2 V reference. Physical analog leaves use DNW
guard rings; AVDD and DVDD share VSS.

See [project.json](project.json) for the integration contract. Pads, ESD, PVT, mismatch, substrate
noise and tapeout qualification are outside this first demonstration.

## Run

```sh
source scripts/activate_mg.sh
scripts/mg ams check --config projects/ams_mcu8/project.json
python -m pytest tests/test_ams_measurements.py tests/test_ams_digital.py -q
python -m pytest tests/test_ams_blocks.py tests/test_ams_cosim.py -q
python scripts/qualify_ams_leaves.py --outdir outputs/ams_mcu8/leaves/new-run
```

Macro composition accepts explicit manifest paths, typed connections, supply
maps and RTL sources. `macro harden --prepare-only` only prepares files;
complete physical and functional qualification is separate.

Remote Docker daemons can use `MG_CONTAINER_TRANSPORT=stream`: only declared
inputs are transferred, the content-attested PDK cache is read-only, and run
outputs are copied back. `MG_AMS_PDK_VOLUME` optionally selects a cache that
must match the native PDK hashes.

## Reproduce the integration

The digital flow uses the 3.3 V Avalon standard-cell library pinned at commit
`fb59310eb0065cdcc0f8c678a546f3806fd7b48d`. The selected flip-flop from the
original 5 V library did not pass this experiment's GF180 D DRC checks. This is
an explicit project dependency, not a change to your installed PDK.

Download the [pinned archive](https://codeload.github.com/AvalonSemiconductors/gf180mcu_as_sc_mcu7t3v3/tar.gz/fb59310eb0065cdcc0f8c678a546f3806fd7b48d)
into `outputs/`, then prepare it:

```sh
python scripts/prepare_ams_standard_cells.py --archive outputs/avalon.tar.gz
scripts/mg ams run --config projects/ams_mcu8/project.json --stage electrical
scripts/mg ams run --config projects/ams_mcu8/project.json --stage all
```

The installer checks the archive SHA256, preserves the provider license, and
adds only the nominal timing-corner setting needed by the pinned LibreLane
image. Run directories and third-party library downloads remain ignored.

`mbg.ams/1` currently qualifies the six canonical demo netlists; alternate
circuit text is rejected before a run. Use the generic composition interface
for custom circuits. This prevents the demo generator from measuring a different
circuit than the configured source.

`--stage leaves` generates the six DNW analog leaves. `--stage compose` hardens
ADC, DAC and reference using explicitly selected `leaf_manifests`. `--stage mcu`
integrates explicitly selected `macro_manifests`. A resume configuration can
extend the project JSON with those maps; leaf bundles are revalidated against
the current DUT, and composite bundles against their hashes, physical reports,
GDS pin coverage and analog connectivity policy. `extracted_leaves` maps each
leaf to `{ "path": "outputs/.../leaf.pex.spice", "sha256": "..." }` for optional
leaf-RC electrical checks. Fresh leaf qualification automatically supplies its
source-bound full-RC netlists to the following electrical stage. These checks
do not include parent routing.

Nested macros need `macro_power_bridges: true` to extend their internal power
straps to the parent grid. The MCU configuration builder sets this explicitly.
The builder aligns child supply-grid phases, reserves bottom rows for clock
buffers, and adds short edge bridges with existing-via reuse. Bridge generation
rejects overlap with another supply. Fresh final-GDS DRC and LVS remain
mandatory after adding straps. Composite export opens bottom M4 supply-access
corridors in LEF obstructions only after proving that each corridor is empty
or occupied by the intended supply in the actual GDS. Pin geometry is preserved,
and `power_access.json` records the proof and hashes. The integration runner gives final DRC the
requested `--timeout` budget; an explicit `MG_KLAYOUT_TIMEOUT` remains an
operator override. A checker still running never becomes a PASS.

`--stage firmware` revalidates a selected `mcu_manifest` and executes its
actual mapped MCU and ADC controller with the standard-cell functional models.
Set `functional_library`, or provide the prepared `pdk_extension` so it can be
resolved. All sixteen firmware loopback codes must appear on GPIO in order.
This gate uses ideal analog behavior and zero-delay cells; extracted analog
behavior and timing remain separate gates. `--stage all` runs it after a
successful MCU hardening run.

Electrical runs measure loaded DAC codes, reference startup and sample/hold.
They remain **PARTIAL** until ADC accuracy and the extracted system are checked.
The runner also leaves timing and full extracted-system gates **NOT RUN**;
`--stage all` is not an unconditional sign-off claim. Use the individual reports
to see exactly which checks executed.

The co-simulation harness can use either SAR RTL or the exact mapped powered
controller. Mapped-controller simulation preserves the digital cells but is
zero-delay functional GLS, without SDF. Routed signal RC is a separate input:
SPEF parsing uses SI units, deduplicates mirrored coupling and rejects unresolved
aggressors. Ideal supply distribution and omitted supply-only filler loads must
be stated when using the DAC/reference signal-RC model.

## CPU and firmware

The accumulator and data addresses are eight bits. ROM contains 256 16-bit
instructions; RAM is 64 bytes. Instructions use opcode[15:12], zero[11:8],
and immediate/address[7:0]. Every instruction takes two clocks; PC wraps at
256. Reset sets A=0, PC=0, Z=1, C=0. Illegal encodings halt with `fault=1`.

| Opcode | Instruction | Effect |
|---|---|---|
| 0 | NOP | No change |
| 1 | LDI imm | A=imm; update Z |
| 2 | LDA addr | A=memory/MMIO; update Z |
| 3 | STA addr | memory/MMIO=A |
| 4 | ADDI imm | A+=imm; update Z,C |
| 5 | SUBI imm | A-=imm; update Z,C; C means no borrow |
| 6–8 | ANDI / ORI / XORI imm | Update A,Z; preserve C |
| 9 | JMP addr | Branch unconditionally |
| A–D | JZ / JNZ / JC / JNC addr | Branch on flag |
| E | HALT | Stop until reset |
| F | Reserved | Halt with fault |

| Address | Register |
|---|---|
| 00–3F | Read/write RAM |
| F0 | GPIO input, read only |
| F1 | GPIO output |
| F2 | GPIO output-enable mask; 1=output |
| F3 | Write bit0=1 to request ADC start when ready and idle |
| F4 | Read status: bit0 busy, bit1 sticky done, bit2 reference ready |
| F5 | Read retained ADC result in bits[3:0] |
| F6 | DAC code in bits[3:0] |

Unmapped reads return zero; writes to read-only/unmapped registers are ignored.
Reset selects GPIO inputs, DAC=0 and ADC idle. GPIO uses input/output/OE
signals at the core boundary; pad drivers are not included.

`firmware/demo.asm` waits for reference readiness, sweeps DAC codes, samples
the ADC and writes its result to GPIO[3:0], with GPIO[7] marking valid data.
Loopback is supplied by the external testbench, not an on-chip analog mux.

## Analog measurement conventions

LSB=actual loaded VREF/16; DAC code15 is 15/16 of VREF. No gain/offset fitting
is used for INL/DNL. ADC transition measurements need sufficiently fine input
steps; a midpoint-only sweep cannot prove accuracy. Loopback is accompanied
by independent converter tests to prevent cancellation of matching errors.

Operating bias is generated with PDK devices. Ideal supplies and controls
in leaf testbenches are stimuli, not undisclosed sources inside the final IP.
Full-RC PEX uses only top labels to avoid shorting wire resistances through
retained hierarchical aliases. The extracted analog simulation gate is
separate from routed digital timing and top-level interconnect qualification.
