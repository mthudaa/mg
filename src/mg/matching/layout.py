"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Draw a matched group as one array of identical unit cells.

``patterns`` decides which unit belongs to which device; this module draws
the row. Every unit is the same single-finger transistor, so every unit of
every device sees the same geometry, and the units of the different devices
are interleaved in the order the pattern gives.

The construction follows gLayout's own ``two_transistor_interdigitized`` step
for step — the same ``multiplier`` unit, the same per-device strap offsets,
the same "extend every unit to the outermost strap so parasitics are equal"
routes, the same tie ring — and generalises the one thing gLayout fixes: the
order. gLayout draws ``A B A B`` for two devices; this draws any row for any
number of devices, so ``A B B A`` and ``A B B A B A A B`` come out of the same
code as ``B A B`` for a 1:2 mirror.

    device 0 straps ─────────────────────────────  (nearest the diffusion)
    device 1 straps ─────────────────────────────  (one step further out)
         │ D │ A │ B │ B │ A │ D │                 D = dummy, tied to the well

Each device gets its own source, drain and gate strap across the whole row,
and one port set per strap: ``<label>_<source|drain|gate>_<N|E|S|W>``. The
well tie ring is shared and exposed as ``welltie_*``.

Two-row arrays retain independent straps and ties per row. The grid router
connects both sets of endpoints and internal verification checks connectivity.
"""

from typing import Dict, List, Sequence, Tuple

KINDS = {"nmos": ("nfet", "n+s/d", "p+s/d", "pwell"), "pmos": ("pfet", "p+s/d", "n+s/d", "nwell")}

TERMINALS = ("source", "drain", "gate")


def labels_of(sequence: Sequence[str]) -> List[str]:
    """Device labels in order of first appearance; a label's position is its
    strap index (0 = straps nearest the diffusion)."""
    seen: List[str] = []
    for label in sequence:
        if label not in seen:
            seen.append(label)
    return seen


def matched_row(
    pdk,
    kind: str,
    sequence: Sequence[str],
    *,
    width: float,
    length: float,
    dummies: bool = True,
    with_tie: bool = True,
    tie_layers: Tuple[str, str] = ("met2", "met1"),
    trim_gate_bus: str = "none",
):
    """One row of single-finger unit transistors, interleaved as ``sequence``.

    Args:
        pdk: gLayout MappedPDK.
        kind: ``"nmos"`` or ``"pmos"``.
        sequence: device label per unit, left to right, e.g. ``"ABBA"``.
        width: finger (= unit) width in um.
        length: channel length in um.
        dummies: one dummy gate at each end of the row, tied to the well.
        trim_gate_bus: stop each gate strap at its own outermost unit contacts.
        with_tie: draw the shared well tie ring. Required for dummies, which
            have nothing else to be tied to.

    Returns:
        A gdsfactory Component centred on the row. ``info`` carries
        ``unit_pitch`` (um), ``sequence``, ``labels`` and ``dummy_gates``.
    """
    from gdsfactory.component import Component
    from gdsfactory.functions import transformed
    from mg.glayout_devices import (
        align_gate_contacts,
        channel_dimensions,
        contacted_channel,
        fill_source_drain_contacts,
        landing_width,
        physical_cell,
    )
    from glayout.primitives.fet import multiplier
    from glayout.primitives.guardring import tapring
    from glayout.routing.straight_route import straight_route
    from glayout.util.comp_utils import evaluate_bbox, prec_ref_center
    from glayout.util.port_utils import add_ports_perimeter

    if kind not in KINDS:
        raise ValueError(f"matched_row draws nmos or pmos, not {kind!r}")
    sequence = [str(s) for s in sequence]
    if not sequence:
        raise ValueError("matched_row needs at least one unit")
    if dummies and not with_tie:
        raise ValueError("dummy gates are tied to the well ring; with_tie is required")
    _device, sdlayer, tie_doping, well = KINDS[kind]
    labels = labels_of(sequence)
    n = len(sequence)

    width, length = channel_dimensions(pdk, width, length)
    drawn = landing_width(pdk, width)
    base = dict(pdk=pdk, sdlayer=sdlayer, width=drawn, length=length, fingers=1)
    plain = multiplier(sd_route_extension=0, gate_route_extension=0, dummy=False, **base)
    # How far one device's straps reach beyond the diffusion: the next
    # device's straps start a metal separation past that (gLayout's rule).
    sd_step = pdk.util_max_metal_seperation() + abs(
        plain.ports["drain_N"].center[1] - plain.ports["diff_N"].center[1]
    )
    gate_step = pdk.util_max_metal_seperation() + abs(
        plain.ports["row0_col0_gate_S"].center[1] - plain.ports["gate_S"].center[1]
    )

    cache: Dict[tuple, object] = {}

    def unit(k: int, dummy: Tuple[bool, bool]):
        key = (k, dummy)
        if key not in cache:
            cache[key] = multiplier(
                sd_route_extension=pdk.snap_to_2xgrid(k * sd_step),
                gate_route_extension=pdk.snap_to_2xgrid(k * gate_step),
                dummy=dummy if any(dummy) else False,
                **base,
            )
        return cache[key]

    row = Component()
    pitch = pdk.snap_to_2xgrid(evaluate_bbox(plain)[0] + pdk.get_grule("active_diff")["min_separation"])
    refs = []
    for i, label in enumerate(sequence):
        dummy = (bool(dummies and i == 0), bool(dummies and i == n - 1))
        ref = row << unit(labels.index(label), dummy)
        ref.movex(i * pitch)
        refs.append(ref)
        row.add_ports(ref.get_ports_list(), prefix=f"u{i}_")

    # Every unit reaches the outermost strap level, whichever device it
    # belongs to, so all units carry the same wiring parasitics.
    outer = refs[max(range(n), key=lambda i: labels.index(sequence[i]))]
    for i, ref in enumerate(refs):
        for port in ("row0_col0_rightsd_top_met_N", "leftsd_top_met_N"):
            layer = pdk.layer_to_glayer(ref.ports[port].layer)
            row << straight_route(pdk, ref.ports[port], outer.ports["drain_E"], glayer2=layer)
        if labels.index(sequence[i]) < len(labels) - 1:
            row << straight_route(pdk, ref.ports["row0_col0_gate_S"], outer.ports["gate_E"], glayer2="poly")
    # one implant over the whole row
    row << straight_route(pdk, refs[0].ports["plusdoped_W"], refs[-1].ports["plusdoped_E"])

    # Keep diffusion straps full width. A shorter gate strap must move the
    # corresponding access ports as well, including the case of one unit.
    strap_ports = []
    for label in labels:
        first = refs[sequence.index(label)]
        last = refs[max(i for i, item in enumerate(sequence) if item == label)]
        for term in TERMINALS:
            p = first.ports[f"{term}_W"]
            y, h = float(p.center[1]), float(p.width)
            trim = term == "gate"
            x0 = float((first if trim and trim_gate_bus in ("west", "both") else refs[0]).ports[f"{term}_W"].center[0])
            x1 = float((last if trim and trim_gate_bus in ("east", "both") else refs[-1]).ports[f"{term}_E"].center[0])
            row.add_polygon(
                [(x0, y - h / 2), (x1, y - h / 2), (x1, y + h / 2), (x0, y + h / 2)], layer=p.layer
            )
            strap_ports.append((f"{label}_{term}", (x0, x1, y, h), p.layer))

    row = transformed(prec_ref_center(row))
    row.unlock()
    # strap ports are added after centring, from the centred geometry
    shift = _centre_shift(row, refs, pitch, n)
    for name, (x0, x1, y, h), layer in strap_ports:
        _add_rect_ports(row, name, x0 + shift[0], x1 + shift[0], y + shift[1], h, layer)

    dummy_gates = 0
    if with_tie:
        sep = max(
            pdk.util_max_metal_seperation(), pdk.get_grule("active_diff", "active_tap")["min_separation"]
        )
        sep += pdk.get_grule(tie_doping, "active_tap")["min_enclosure"]
        ring = row << tapring(
            pdk,
            enclosed_rectangle=(2 * (sep + row.xmax), 2 * (sep + row.ymax)),
            sdlayer=tie_doping,
            horizontal_glayer=tie_layers[0],
            vertical_glayer=tie_layers[1],
        )
        row.add_ports(ring.get_ports_list(), prefix="welltie_")
        for name, side in (
            ("u0_dummy_L_gsdcon_top_met_W", "W"),
            (f"u{n - 1}_dummy_R_gsdcon_top_met_E", "E"),
        ):
            if name in row.ports:
                row << straight_route(
                    pdk, row.ports[name], row.ports[f"welltie_{side}_top_met_{side}"], glayer2="met1"
                )
                dummy_gates += 1
    row.add_padding(
        layers=(pdk.get_glayer(well),), default=pdk.get_grule(well, "active_tap")["min_enclosure"]
    )
    row = add_ports_perimeter(row, layer=pdk.get_glayer(well), prefix="well_")
    out = physical_cell(pdk, row.flatten())
    if drawn != width:
        out = contacted_channel(pdk, out, width, length, n + dummy_gates)
    out = fill_source_drain_contacts(pdk, out)
    out = align_gate_contacts(pdk, out, labels, n)
    out.info["unit_pitch"] = float(pitch)
    out.info["sequence"] = "".join(sequence) if all(len(s) == 1 for s in sequence) else " ".join(sequence)
    out.info["labels"] = " ".join(labels)
    out.info["dummy_gates"] = dummy_gates
    return out


def _centre_shift(row, refs, pitch: float, n: int) -> Tuple[float, float]:
    """How far ``prec_ref_center`` moved the row: the strap rectangles were
    drawn before centring, their ports are added after."""
    # unit 0 was placed at x = 0 and every unit is symmetric about its own
    # origin in y, so the row's pre-centring midpoint is ((n-1)*pitch/2, *).
    # Read the shift back from a port that exists in both frames instead of
    # assuming it.
    before = refs[0].ports["diff_N"].center
    after = row.ports["u0_diff_N"].center
    return (float(after[0] - before[0]), float(after[1] - before[1]))


def _add_rect_ports(comp, name: str, x0: float, x1: float, y: float, h: float, layer) -> None:
    """N/E/S/W ports of a horizontal strap, named ``<name>_<side>``."""
    xm, length = (x0 + x1) / 2.0, abs(x1 - x0)
    for side, centre, width, angle in (
        ("N", (xm, y + h / 2), length, 90),
        ("S", (xm, y - h / 2), length, 270),
        ("E", (max(x0, x1), y), h, 0),
        ("W", (min(x0, x1), y), h, 180),
    ):
        comp.add_port(name=f"{name}_{side}", center=centre, width=width, orientation=angle, layer=layer)


def array_terminal_ports(label: str) -> Dict[str, List[str]]:
    """Port names of one device inside a :func:`matched_row`, per terminal —
    the array's counterpart of ``placement_engine.terminal_port_names``."""
    out = {t: [f"{label}_{t}_{d}" for d in "NESW"] for t in TERMINALS}
    out["body"] = [f"welltie_{d}_top_met_{d}" for d in "NESW"]
    return out


def stack_rows(pdk, lower, upper):
    """Assemble two independently contacted rows. Each strap is a routing endpoint."""
    from gdsfactory.component import Component

    if lower.info["unit_pitch"] != upper.info["unit_pitch"]:
        raise ValueError("inconsistent row pitch")
    pair = Component()
    a = pair << lower
    b = pair << upper
    spacing = max(2.0, float(pdk.util_max_metal_seperation()))
    pitch = float(pdk.snap_to_2xgrid(a.ymax - b.ymin + spacing))
    b.movey(pitch)
    pair.add_ports(a.get_ports_list())
    pair.add_ports(b.get_ports_list(), prefix="upper_")
    out = pair.flatten()
    out.info["unit_pitch"] = lower.info["unit_pitch"]
    out.info["row_pitch"] = pitch
    out.info["dummy_gates"] = lower.info["dummy_gates"] + upper.info["dummy_gates"]
    return out
