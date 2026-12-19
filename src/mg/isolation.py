"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: One isolation island for devices that must match.

gLayout isolates an NMOS by wrapping *that device* in a deep n-well and a
substrate guard ring. Two matched devices isolated that way are two islands:
on gf180mcuD a W=2um device becomes a 16x18um island, the islands must stand
a deep-n-well spacing apart, and the two halves of a differential pair end up
more than ten microns from each other — each inside its own ring, seeing its
own well edge. That is the opposite of what the pair needs.

A layout engineer draws one island and puts both devices in it. This module
builds the island's frame — the shared p-well, the deep n-well around it and
the substrate ring around that — with exactly the enclosures and separations
gLayout's own ``nmos(with_dnwell=True, with_substrate_tap=True)`` uses, so the
only thing that changes is how many devices are inside.

Sharing an island is only legal for devices on the same bulk net: one p-well
is one electrical node.
"""

from typing import Optional, Sequence, Tuple


def frame_inner_size(pdk, device_sizes: Sequence[Tuple[float, float]], gap: float) -> Tuple[float, float]:
    """Size of the rectangle the member devices occupy, side by side.

    Rounded up to twice the manufacturing grid so that half of it — the
    frame is drawn centred — is still on the grid.
    """
    width = sum(w for w, _h in device_sizes) + gap * (len(device_sizes) - 1)
    height = max(h for _w, h in device_sizes)
    return (_ceil_2xgrid(pdk, width), _ceil_2xgrid(pdk, height))


def _ceil_2xgrid(pdk, value: float) -> float:
    import math

    step = 2.0 * float(pdk.grid_size)
    return round(math.ceil(value / step - 1e-9) * step, 6)


def island_frame(pdk, inner_size: Tuple[float, float]):
    """The shared well and ring for an island, centred on the origin.

    ``inner_size`` is the rectangle the member devices occupy, each already
    carrying its own body tie ring and p-well. The frame adds, in gLayout's
    order and with gLayout's rule lookups:

    * one p-well over the whole rectangle, so the members' p-wells are one
      well rather than two a rule-violating distance apart;
    * the deep n-well, enclosing that p-well by ``pwell/dnwell``;
    * the substrate tap ring, ``dnwell/active_tap`` away from the deep
      n-well, with the same ``guardring_*`` ports a single isolated device
      exposes.
    """
    from gdsfactory import Component
    from glayout.primitives.guardring import tapring
    from glayout.util.port_utils import rename_ports_by_orientation

    w, h = float(inner_size[0]), float(inner_size[1])
    frame = Component()
    frame.add_polygon(
        [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)], layer=pdk.get_glayer("pwell")
    )
    enc = float(pdk.get_grule("pwell", "dnwell")["min_enclosure"])
    xmax, ymax = w / 2 + enc, h / 2 + enc
    frame.add_polygon(
        [(-xmax, -ymax), (xmax, -ymax), (xmax, ymax), (-xmax, ymax)], layer=pdk.get_glayer("dnwell")
    )
    sep = float(pdk.get_grule("dnwell", "active_tap")["min_separation"])
    ring = frame << tapring(
        pdk,
        enclosed_rectangle=(2 * (sep + xmax), 2 * (sep + ymax)),
        sdlayer="p+s/d",
        horizontal_glayer="met2",
        vertical_glayer="met1",
    )
    frame.add_ports(ring.get_ports_list(), prefix="guardring_")
    return rename_ports_by_orientation(frame).flatten()


def can_share_island(devices: Sequence[object]) -> Optional[str]:
    """Why these devices cannot share one island, or None if they can."""
    if len(devices) < 2:
        return "an island needs at least two devices"
    if any(getattr(d, "kind", None) != "nmos" for d in devices):
        return "only NMOS devices are isolated by a deep n-well"
    bodies = {d.terminals.get("body") for d in devices}
    if len(bodies) != 1 or None in bodies:
        return (
            "the devices are on different bulk nets "
            f"({', '.join(sorted(str(b) for b in bodies))}); one p-well is one node"
        )
    return None
