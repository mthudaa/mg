# Applying the analog layout lectures to MG

The references below use PDF page numbers from Poki Chen's eleven NTUST
lecture decks. Treat the process examples as design guidance. Use the active
PDK for device limits and manufacturing rules.

| Deck | Pages | Decision and evidence |
|---|---|---|
| 01 Introduction | 11, 21 | Compare the same stimulus before layout and after extraction. Keep both measurements. |
| 02 Manufacturing Process | 106, 127 | Mask alignment and etch effects motivate repeated geometry. Require the process deck and independent DRC checks. |
| 03 Mismatches vs Strategies | 31, 48–51 | Split only into identical units, preserve orientation and inspect dummy counts at both ends. |
| 04 Failure Mechanisms | 3–7, 15–17 | Review antenna exposure and protection paths separately. Clamp and leakage measurements cannot establish an ESD rating. |
| 05 Layout of MOS Transistor | 45, 76–78 | Cluster matched fingers, compare leads, and inspect nearby well edges and gate crossings. |
| 06 Case study of MOS Layout | 46, 63–64 | Minimize linear and second-order gradient sensitivity of two-row mirrors. |
| 07 The Wire | 18, 103 | Compare route lengths, via counts and extracted capacitance. Review coupling under opposite switching as well. |
| 08 Layout of Resistor | 34, 44–45 | Review candidate unit groups for equal contact count, current orientation, shielding, spacing and end dummies. |
| 09 Yield Consideration | 9, 49, 57 | Keep deterministic PVT and statistical yield separate. A contact mismatch distribution requires measured process data. |
| 10 Layout of Capacitor | 77–78 | Review repeated plate sizes for compact spacing, fringe environment, plate routing and perimeter dummies. |
| 11 Layout of Inductor | 26–27, 53 | Block unsupported L elements. Require an RF macro with substrate and guard-ring extraction, Q and self-resonance data. |

## Two-row MOS arrays

Use `scripts/mg layout generate --netlist tests/benchmarks/gf180/current_mirror.spice --layout-profile professional --placement '{"array_rows":2}'`.
For equal counts divisible by four MG repeats the following tile.

```
A B B A
B A A B
```

Each column gives the devices the same x distribution. Each row gives
them equal population and equal x sums. Thus differences in the means
of x, y, x², xy and y² vanish even if the row and column pitches differ.
The previous alternating pattern could have zero radial error while still
responding to xy. Compare `second_moment_error_um2` in the matching JSON
at the actual pitches. Unequal counts keep the existing point-symmetric
construction when feasible. Manual patterns retain priority.

The calculation assumes identical, uniformly spaced units. Check the
generated geometry, connections, full RC and simulated behavior independently.
`netlist check` reports `passive_matching_candidates` by drawn dimensions
requested in SPICE. Equal dimensions do not establish matching intent.
The table includes manual review items. MG does not automatically add
passive dummies, model thermal stress or certify reliability. Use the
[standalone inductor generator](inductor.md) for GF180MCU-D spirals.

## Extracted load and offset

The matching report groups Magic wire suffixes such as `inn.n2` and
`inn.t0` only when numbered parasitic resistors connect them to the same
base net. The opposite-switching estimate adds the mutual capacitance
once to each total for equal opposite swings. Ngspice retains distributed
resistance and coupling.

For OTA and comparator mismatch runs pass a positive `limit_v` with
`runs` to `ota_offset` or `comparator_offset`. The observed sample bounds
assign unresolved simulations first to failures and then to successes.
Comparator sweeps with multiple transitions remain unresolved. These
bounds do not estimate population confidence or silicon yield.
