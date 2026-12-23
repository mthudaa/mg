"""Native GF180MCU passive devices built directly from PDK layers.

Why this module exists
----------------------
gLayout cannot build either passive that this PDK actually recognises:

* ``glayout.resistor()`` is, in its own docstring, "a diode connected pfet
  which acts as a programmable resistor". Magic extracts it as ``pfet_03v3``,
  so a netlist declaring ``ppolyf_u`` can never LVS-match it.
* ``glayout.mimcap()`` builds the MIM between met2 and met3. gf180mcuD's Magic
  tech defines the device as ``mimcc mimcap metal5`` over metal4, so Magic
  recognises nothing at all and the capacitor silently vanishes from the
  extracted netlist.

Both devices here are drawn from raw PDK layers and verified to extract as the
real primitives (``ppolyf_u`` / ``cap_mim_2f0_m4m5_noshield``) with correct
width and length properties, DRC clean.

Layer numbers come from the ``calma`` statements in
``libs.tech/magic/gf180mcuD.tech``; each is cited at the constant.
"""

import re
from typing import Optional, Tuple

import gdsfactory as gf

# ── GDS layers (gf180mcuD.tech `calma` statements) ─────────────────────
POLY = (30, 0)  # layer POLY   calma 30 0
PPLUS = (31, 0)  # layer PPLUS  calma 31 0
CONT = (33, 0)  # layer CONT   calma 33 0
MET1 = (34, 0)  # layer MET1   calma 34 0
SBLK = (49, 0)  # layer SBLK   calma 49 0   (salicide block)
HRES = (62, 0)  # layer HRES   calma 62 0   (high-resistance implant)
RESDEF = (110, 5)  # layer RESDEF calma 110 5  (RES_MK marker)
VIA3 = (40, 0)  # layer VIA3   calma 40 0
VIA4 = (41, 0)  # layer VIA4   calma 41 0
MET2 = (36, 0)  # layer MET2   calma 36 0
VIA2 = (38, 0)  # layer VIA2   calma 38 0
MET3 = (42, 0)  # layer MET3   calma 42 0
MET4 = (46, 0)  # layer MET4   calma 46 0
CAPM = (75, 0)  # layer CAPM   calma 75 0   (MIM top plate)
CAPDEF = (117, 5)  # layer CAPDEF calma 117 5  (MIM device marker)
MET5 = (81, 0)  # layer MET5   calma 81 0

_DIRS = ("N", "E", "S", "W")


# ── poly resistor ──────────────────────────────────────────────────────

RES_MIN_WIDTH = 0.80  # width rpp 800  (PRES.1)
RES_MIN_SPACE = 0.40  # spacing rpp rpp 400 (PRES.2)

_CONT_SIZE = 0.22  # CO.1
_CONT_GAP = 0.22  # PRES.7 lower bound
_CONT_WINDOW = 0.44  # PRES.7 upper bound (res_no_cont)
_POLY_ENC = 0.07  # CO.3, poly overlap of contact >= 0.065
_M1_ENC = 0.10  # M1.3 minimum metal1 area
_PPLUS_SUR = 0.30  # PPLUS surround of rpp (tech comment, line ~749)
# PRES.6: minimum salicide-block overlap of the Poly2 resistor in the width
# direction is 0.28 um. This was 0.20; Magic's techfile does not implement
# the rule, so only the KLayout foundry deck caught it.
_SAB_OVER = 0.28


# ── high-resistance poly (ppolyf_u_1k) ──────────────────────────────────
# Magic: hires = POLY & SBLK & HRES & RESDEF & !DUALGATE (rpp requires NOT
# HRES, so the two never alias). KLayout deck, rule_decks/hres.rb:
HRES_MIN_WIDTH = 1.00  # HRES.2
_HRES_SUR = 0.40  # HRES.4: HRES encloses the poly by 0.4 um
_HRES_SAB_EXT = 0.10  # SBLK extends 0.1 um past the resistor (Magic cifoutput)
_HRES_PP_SAB = 0.10  # HRES.10: PPLUS overlaps SAB by exactly 0.1 um
_HRES_CONT_GAP = 0.32  # contact >= 0.22 um from SAB (HRES.8) = 0.1 + 0.22
_HRES_CONT_WINDOW = 0.54  # Magic res_cont_space_max: contact within 0.54 um
_HRES_PP_CONT = 0.20  # HRES.7: PPLUS encloses the contact by 0.2 um


def poly_resistor(width: float = 1.0, length: float = 4.0, model: str = "ppolyf_u") -> gf.Component:
    """An unsalicided P+ poly resistor that extracts as ``model``.

    ``model`` is ``ppolyf_u`` (~7 ohm/sq) or ``ppolyf_u_1k`` (~1 kohm/sq, the
    one a bandgap wants: R2 of ~100 kohm is 100 squares instead of 14 000).
    The two are drawn differently — see :func:`_hres_resistor`.

    ``width`` and ``length`` are the resistive segment (what Magic reports as
    ``r_width`` / ``r_length``), not the cell outline.

    The contact placement is the subtle part. gf180 checks it from *both*
    sides: ``res_cont_space_min`` fails if a contact is nearer than 0.22 um to
    the salicide block, and ``res_no_cont`` fails if any part of it is beyond
    0.44 um. Both report as "PRES.7", so moving a too-far contact further away
    looks like it should help and never does. The contact is therefore pinned
    to exactly that window rather than derived from a head length.
    """
    if model == "ppolyf_u_1k":
        return _hres_resistor(width, length)
    if model != "ppolyf_u":
        raise ValueError(f"no native drawing for resistor model {model!r}")
    if width < RES_MIN_WIDTH:
        raise ValueError(f"poly resistor width {width} um < PRES.1 minimum {RES_MIN_WIDTH} um")
    if length <= 0:
        raise ValueError(f"poly resistor length must be positive, got {length}")

    c = gf.Component()
    half_l = length / 2.0
    cont_lo = half_l + _CONT_GAP
    cont_hi = half_l + _CONT_WINDOW  # == cont_lo + _CONT_SIZE
    head_end = cont_hi + _POLY_ENC

    def _box(layer, hx, ylo, yhi):
        c.add_polygon([(-hx, ylo), (hx, ylo), (hx, yhi), (-hx, yhi)], layer=layer)

    _box(POLY, width / 2.0, -head_end, head_end)
    for lay in (SBLK, RESDEF):
        _box(lay, width / 2.0 + _SAB_OVER, -half_l, half_l)
    _box(PPLUS, width / 2.0 + _PPLUS_SUR, -head_end - _PPLUS_SUR, head_end + _PPLUS_SUR)

    cs = _CONT_SIZE
    m1_half = cs / 2.0 + _M1_ENC
    for sgn, term in ((1, "p"), (-1, "n")):
        ylo, yhi = sorted((sgn * cont_lo, sgn * cont_hi))
        c.add_polygon([(-cs / 2, ylo), (cs / 2, ylo), (cs / 2, yhi), (-cs / 2, yhi)], layer=CONT)
        c.add_polygon(
            [
                (-m1_half, ylo - _M1_ENC),
                (m1_half, ylo - _M1_ENC),
                (m1_half, yhi + _M1_ENC),
                (-m1_half, yhi + _M1_ENC),
            ],
            layer=MET1,
        )
        _add_ports(c, term, (0.0, (ylo + yhi) / 2.0), 2 * m1_half, MET1)

    c.name = f"mg_ppolyf_u_w{width:g}_l{length:g}".replace(".", "p")
    return c


def _hres_resistor(width: float, length: float) -> gf.Component:
    """``ppolyf_u_1k``: P+ only on the heads, HRES over everything.

    Unlike ``ppolyf_u``, the high-resistance device must NOT have P+ over its
    body: the foundry deck requires the P+ head implants to overlap the
    salicide block by exactly 0.1 um (HRES.10), and the resistor length is
    defined by the space between the two P+ heads (HRES.12a), which is where
    RES_MK must end. The contact window moves out by the 0.1 um SAB extension.
    """
    if width < HRES_MIN_WIDTH:
        raise ValueError(f"ppolyf_u_1k width {width} um < HRES.2 minimum {HRES_MIN_WIDTH} um")
    if length <= 0:
        raise ValueError(f"poly resistor length must be positive, got {length}")
    c = gf.Component()
    half_l = length / 2.0
    cont_lo = half_l + _HRES_CONT_GAP
    cont_hi = half_l + _HRES_CONT_WINDOW  # == cont_lo + _CONT_SIZE
    head_end = cont_hi + _POLY_ENC

    def _rect(layer, hx, ylo, yhi):
        c.add_polygon([(-hx, ylo), (hx, ylo), (hx, yhi), (-hx, yhi)], layer=layer)

    _rect(POLY, width / 2.0, -head_end, head_end)
    _rect(SBLK, width / 2.0 + _SAB_OVER, -half_l - _HRES_SAB_EXT, half_l + _HRES_SAB_EXT)
    _rect(RESDEF, width / 2.0 + _SAB_OVER, -half_l, half_l)
    _rect(HRES, width / 2.0 + _HRES_SUR, -head_end - _HRES_SUR, head_end + _HRES_SUR)
    pp_hx = max(width / 2.0 + _PPLUS_SUR, _CONT_SIZE / 2.0 + _HRES_PP_CONT)
    pp_out = max(head_end + _PPLUS_SUR, cont_hi + _HRES_PP_CONT)
    for sgn in (1, -1):
        lo, hi = sorted((sgn * (half_l + _HRES_SAB_EXT - _HRES_PP_SAB), sgn * pp_out))
        _rect(PPLUS, pp_hx, lo, hi)

    cs = _CONT_SIZE
    m1_half = cs / 2.0 + _M1_ENC
    for sgn, term in ((1, "p"), (-1, "n")):
        ylo, yhi = sorted((sgn * cont_lo, sgn * cont_hi))
        _rect(CONT, cs / 2.0, ylo, yhi)
        _rect(MET1, m1_half, ylo - _M1_ENC, yhi + _M1_ENC)
        _add_ports(c, term, (0.0, (ylo + yhi) / 2.0), 2 * m1_half, MET1)

    c.name = f"mg_ppolyf_u_1k_w{width:g}_l{length:g}".replace(".", "p")
    return c


# ── MIM capacitor ──────────────────────────────────────────────────────

CAP_MIN_SIZE = 5.00  # width *mimcap 5000 (MIMTM.8a)

_M4_SUR = 0.60  # surround *mimcap m4 600  (MIMTM.3)
_MIM_KEEPOUT = 1.20  # mim_bottom_plate_space: unrelated m4 must clear 1.2
# MIMTM.4 requires 390 nm after both plate and via edges are snapped.
# Reserve one 10 nm step for odd plate dimensions and placement rounding.
_VIA_SUR = 0.40
# V4.1: via4 is a fixed 0.26 um cut. The 0.28 used before came from
# `width mimcapc/m5 280` in the Magic techfile, which is the *metal* width,
# not the cut size — a misreading worth 200 violations per capacitor.
_VIA_SIZE = 0.26
# MIMTM.9: via spacing for the sea-of-vias on a MIM top plate is 0.5 um,
# not the 0.36 um general via spacing.
_VIA_SPACE = 0.50
_VIA3_SIZE = 0.26  # VIA3 squares-grid 10 260 260
_CAPDEF_G = 0.20  # cifoutput grows CAPDEF 200 beyond the plate
_M5_MIN_W = 0.44  # width *m5 440 (MT.1)
_PAD = 0.60  # landing pad for the via stack down to met3


def mim_cap(
    size: float = 5.0, stack: str = "m4m5", *, length=None, antenna_relief=False, via_pitch=None
) -> gf.Component:
    """A MIM capacitor of the requested stack.

    ``stack="m4m5"`` (default, unchanged) is described below;
    ``stack="m2m3"`` is the foundry MIM option A, see :func:`mim_cap_m2m3`.

    A metal4/metal5 MIM that extracts as ``cap_mim_2f0_m4m5_noshield``.

    ``size`` is the width in um. Length defaults to width and the PDK enforces a 5 um
    minimum (MIMTM.8a), which is unusually large and a common surprise.

    Both terminals are brought out on **met3**, and the cell owns every piece
    of met4/met5 geometry near the device. That is deliberate: Magic derives
    the bottom plate as ``bloat-all *mim *m4`` — the whole *connected* metal4
    shape — and then requires any unrelated metal4 to stand 1.2 um clear of
    it. A router that reaches the plates directly on met4/met5 therefore
    trips MIMTM.1/MIMTM.3 no matter how careful it is, so it is given met3
    pads placed outside the keep-out instead.
    """
    if via_pitch is not None:
        import math

        if (
            stack != "m4m5"
            or not antenna_relief
            or type(via_pitch) not in (int, float)
            or not math.isfinite(via_pitch)
            or via_pitch < _VIA_SIZE + _VIA_SPACE
            or abs(via_pitch * 100 - round(via_pitch * 100)) > 1e-7
        ):
            raise ValueError("Via4 relief pitch requires M4/M5, at least 0.76 um and a 10 nm pitch grid")
    if stack == "m2m3":
        if length is not None and length != size:
            raise ValueError("rectangular M2/M3 MIM is unsupported")
        return mim_cap_m2m3(size)
    if stack != "m4m5":
        raise ValueError(f"no native MIM drawing for stack {stack!r}")
    length = size if length is None else length
    if min(size, length) < CAP_MIN_SIZE:
        raise ValueError(f"MIM top plate {size}x{length} um < MIMTM.8a minimum {CAP_MIN_SIZE} um")

    c = gf.Component()
    h, hy = size / 2.0, length / 2.0
    bot_h = h + _M4_SUR  # bottom-plate half-extent

    def _rect(layer, x0, y0, x1, y1):
        c.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=layer)

    def plate(layer, margin=0):
        _rect(layer, -h - margin, -hy - margin, h + margin, hy + margin)

    plate(CAPM)  # top plate
    plate(CAPDEF, _CAPDEF_G)  # device marker

    # ── VIA4 array on the top plate, kept _VIA_SUR inside its edge ──
    # GF180 ANT.16_i_ANT.12 limits connected Via4 area. A coarser,
    # centred cut array reduces that area without changing the plates.
    # This is an explicit trade-off against series resistance.
    space = via_pitch - _VIA_SIZE if via_pitch is not None else (0.62 if antenna_relief else _VIA_SPACE)
    pitch = _VIA_SIZE + space

    def centers(edge):
        count = max(1, int((edge - 2 * _VIA_SUR + space) // pitch))
        return [(i - (count - 1) / 2) * pitch for i in range(count)]

    for x in centers(size):
        for y in centers(length):
            _rect(VIA4, x - _VIA_SIZE / 2, y - _VIA_SIZE / 2, x + _VIA_SIZE / 2, y + _VIA_SIZE / 2)

    # ── bottom plate ("n"): met4 rectangle + tab to the RIGHT ──
    tab_x1 = bot_h + _MIM_KEEPOUT
    # Keep the bottom plate rectangular through the contact tab. A narrow
    # protruding tab makes concave edges within the KLayout virtual bottom
    # plate (fusetop.sized(1.06)), triggering MIMTM.1 against itself even
    # without any external routing. The top-plate area/model is unchanged.
    _rect(MET4, -bot_h, -hy - _M4_SUR, tab_x1, hy + _M4_SUR)
    n_pad = (tab_x1 - _PAD / 2, 0.0)
    _via_stack(c, n_pad, VIA3, MET4, MET3)

    # ── top plate ("p"): met5 over the plate + strap to the LEFT ──
    # The strap's met4 landing must clear the bottom plate by _MIM_KEEPOUT,
    # because that pad is "unrelated metal4" as far as MIMTM.1 is concerned.
    strap_w = max(_M5_MIN_W, _PAD)
    pad_x1 = -(bot_h + _MIM_KEEPOUT)
    pad_x0 = pad_x1 - _PAD
    plate(MET5)
    _rect(MET5, pad_x0, -strap_w / 2, -h, strap_w / 2)
    p_pad = (pad_x0 + _PAD / 2, 0.0)
    _rect(MET4, p_pad[0] - _PAD / 2, -_PAD / 2, p_pad[0] + _PAD / 2, _PAD / 2)
    _via_stack(c, p_pad, VIA4, MET5, MET4)
    _via_stack(c, p_pad, VIA3, MET4, MET3)

    _add_ports(c, "p", p_pad, _PAD, MET3)
    _add_ports(c, "n", n_pad, _PAD, MET3)

    suffix = "" if length == size else f"x{length:g}"
    if antenna_relief:
        suffix += "_ar"
        if via_pitch is not None:
            suffix += str(round(via_pitch * 100))
    c.name = f"mg_cap_mim_{size:g}{suffix}".replace(".", "p")
    return c


# ── Metal2/Metal3 MIM (foundry MIM option A) ───────────────────────────
#
# Every value below is a number in the installed foundry KLayout rule deck
# libs.tech/klayout/tech/drc/rule_decks/mim_a.drc (line numbers refer to the
# deck of PDK version c6d73a35f524070e85faff4a6a9eef49553ebc2b). The test
# tests/test_mim_m2m3_geometry.py re-reads that file and fails if a constant
# here no longer matches it.
#
# Stack, bottom to top: Metal2 bottom plate, dielectric, FuseTop (the top
# plate, GDS 75/0, shared with the M4/M5 MIM), Via2 sea inside FuseTop, Metal3
# strap. The bottom plate is contacted by a column of Via2 in the Metal2 ring
# outside FuseTop. Both terminals leave on Metal3.

MIM_STACKS = ("m4m5", "m2m3")

#: mim_a.drc:26  mim_virtual = fusetop.sized(1.06).and(metal2.interacting(fusetop))
A_VIRTUAL_PLATE = 1.06
#: mim_a.drc:31  MIM.1  unrelated Metal2 must stay 1.2 um from the virtual plate
A_MIM1_SPACE = 1.2
#: mim_a.drc:41  MIM.2  Metal2 encloses a bottom-plate Via2 by 0.4 um
A_MIM2_VIA_ENC = 0.4
#: mim_a.drc:54  MIM.3  the (virtual) bottom plate encloses FuseTop by 0.6 um
A_MIM3_PLATE_ENC = 0.6
#: mim_a.drc:64  MIM.4  FuseTop encloses a top-plate Via2 by 0.4 um
A_MIM4_TOP_VIA_ENC = 0.4
#: mim_a.drc:75  MIM.5  FuseTop is >= 0.4 um from the bottom-plate Via2
A_MIM5_BOT_VIA_SPACE = 0.4
#: mim_a.drc:82  MIM.6  unrelated top plates are >= 0.6 um apart
A_MIM6_PLATE_SPACE = 0.6
#: mim_a.drc:94,101  MIM.8a / MIM.8b  FuseTop area 25 .. 10000 um^2
A_MIM8A_MIN_AREA = 25.0
A_MIM8B_MAX_AREA = 10000.0
#: mim_a.drc:108  MIM.9  Via2 spacing inside the top plate is 0.5 um
A_MIM9_VIA_SPACE = 0.5

# The deck's own metal/via numbers (metal3.drc, via2.drc)
_V2_SIZE = 0.26  # V2.1, via2.drc:25
_M3_MIN_W = 0.28  # M3.1, metal3.drc:25
_M3_VIA_ENC = 0.10  # Metal3 past the bottom-plate via column
_A_PLATE_EXT = 1.10  # Metal2 beyond FuseTop; the rules need >= 0.4+0.26+0.4 = 1.06
_A_TOP_VIA_PITCH = _V2_SIZE + A_MIM9_VIA_SPACE
_A_BOT_VIA_PITCH = 0.60
_A_VIA_NEAR = 0.41  # bottom-plate via inner edge from FuseTop (>= MIM.5)
_A_M3_TOP_INSET = 0.25  # Metal3 strap inset from FuseTop (via sits 0.4 inside it)
_A_PORT_GAP = 0.30  # pad edge to the Metal2 plate edge
# Terminal pad edge. The router lands a via on a 1.02 um grid, so a pad that
# always contains one grid point with a 0.25 um margin on every side (1.02 + 0.5
# = 1.52 um) lets it land on the pad itself instead of running legs along the
# Metal3 strap, which is where same-net slits under 0.28 um come from.
_A_PAD = 1.60
_SNAP = 0.005


def _snap(v: float) -> float:
    return round(v / _SNAP) * _SNAP


def mim_cap_m2m3(size: float = 5.0) -> gf.Component:
    """A Metal2/Metal3 MIM for ``cap_mim_{1f0,1f5,2f0}_m2m3_noshield``.

    ``size`` is the square FuseTop edge in um, 5 um minimum (MIM.8a: 25 um^2)
    and 100 um maximum (MIM.8b: 10000 um^2; use several capacitors in parallel
    for more). The cell is symmetric about the plate centre so the placer's
    bounding box reaches equally far on every side of the Metal2 plate.

    The three models share one drawing: the layout carries no density marker
    (the foundry LVS deck picks the density per run with its ``MIM_CAP``
    switch, klayout/tech/lvs/rule_decks/mimcap_extraction.lvs:20-40).
    """
    if size * size < A_MIM8A_MIN_AREA - 1e-9 or size < CAP_MIN_SIZE - 1e-9:
        raise ValueError(
            f"MIM top plate {size} um < MIM.8a minimum {A_MIM8A_MIN_AREA} um^2 (edge {CAP_MIN_SIZE} um)"
        )
    if size * size > A_MIM8B_MAX_AREA + 1e-9:
        raise ValueError(
            f"MIM top plate {size}x{size} um^2 > MIM.8b maximum "
            f"{A_MIM8B_MAX_AREA:g} um^2; use several capacitors in parallel"
        )

    c = gf.Component()
    h = size / 2.0

    def rect(layer, x0, y0, x1, y1):
        c.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=layer)

    rect(CAPM, -h, -h, h, h)
    rect(CAPDEF, -h - _CAPDEF_G, -h - _CAPDEF_G, h + _CAPDEF_G, h + _CAPDEF_G)
    b = h + _A_PLATE_EXT
    rect(MET2, -b, -b, b, b)

    # top-plate vias: a sea inside FuseTop, MIM.4 from its edge, MIM.9 apart
    usable = size - 2 * A_MIM4_TOP_VIA_ENC
    n = max(1, int((usable - _V2_SIZE) // _A_TOP_VIA_PITCH) + 1)
    span = (n - 1) * _A_TOP_VIA_PITCH
    for i in range(n):
        for j in range(n):
            x = -span / 2 + i * _A_TOP_VIA_PITCH
            y = -span / 2 + j * _A_TOP_VIA_PITCH
            rect(
                VIA2,
                _snap(x - _V2_SIZE / 2),
                _snap(y - _V2_SIZE / 2),
                _snap(x + _V2_SIZE / 2),
                _snap(y + _V2_SIZE / 2),
            )
    rect(MET3, -h + _A_M3_TOP_INSET, -h + _A_M3_TOP_INSET, h - _A_M3_TOP_INSET, h - _A_M3_TOP_INSET)

    # top terminal "p": strap to the left, pad outside the Metal2 plate
    p_cx = -(b + _A_PORT_GAP + _A_PAD / 2)
    rect(MET3, p_cx - _A_PAD / 2, -_A_PAD / 2, p_cx + _A_PAD / 2, _A_PAD / 2)
    rect(MET3, p_cx, -_PAD / 2, -h + _A_M3_TOP_INSET + 0.05, _PAD / 2)

    # bottom terminal "n": Via2 column in the right-hand Metal2 ring
    nv = max(1, min(8, int((size * 0.5 - _V2_SIZE) // _A_BOT_VIA_PITCH) + 1))
    vspan = (nv - 1) * _A_BOT_VIA_PITCH
    vx0 = h + _A_VIA_NEAR
    for k in range(nv):
        y = -vspan / 2 + k * _A_BOT_VIA_PITCH
        rect(VIA2, _snap(vx0), _snap(y - _V2_SIZE / 2), _snap(vx0 + _V2_SIZE), _snap(y + _V2_SIZE / 2))
    n_cx = b + _A_PORT_GAP + _A_PAD / 2
    strip_h = max(_PAD, vspan + _V2_SIZE + 0.2)
    rect(MET3, _snap(vx0 - _M3_VIA_ENC), -strip_h / 2, n_cx, strip_h / 2)
    rect(MET3, n_cx - _A_PAD / 2, -_A_PAD / 2, n_cx + _A_PAD / 2, _A_PAD / 2)

    _add_ports(c, "p", (p_cx, 0.0), _A_PAD, MET3)
    _add_ports(c, "n", (n_cx, 0.0), _A_PAD, MET3)

    c.name = f"mg_cap_mim_m2m3_{size:g}".replace(".", "p")
    return c


_MIM_MODEL = re.compile(r"^cap_mim_(\d)f(\d)_(m\dm\d)_(?:no)?shield$", re.I)


def mim_model_stack(model: str) -> Optional[str]:
    """``"m4m5"``, ``"m2m3"`` or another pair such as ``"m3m4"`` for a named
    foundry MIM model; ``None`` for anything that does not name a pair
    (the unqualified legacy spellings, which are drawn as M4/M5)."""
    m = _MIM_MODEL.match((model or "").strip())
    return m.group(3).lower() if m else None


def mim_density_ff_um2(model: str) -> Optional[float]:
    """Nominal fF/um^2 in the model name (``2f0`` -> 2.0, ``1f5`` -> 1.5)."""
    m = _MIM_MODEL.match((model or "").strip())
    return float(f"{m.group(1)}.{m.group(2)}") if m else None


def mim_keepout(stack: str, bbox, size: float):
    """The region around a placed MIM that other metal must stay out of.

    ``bbox`` is ``(xmin, ymin, xmax, ymax)`` of the placed cell. Returns
    ``(layers, (xmin, ymin, xmax, ymax))``, in the same coordinates.

    * ``m4m5``: unchanged. MIMTM.1 measures from the whole connected Metal4
      shape, so the cell bbox plus 1.2 um is kept free of Metal4.
    * ``m2m3``: MIM.1 measures from the *virtual* bottom plate, the Metal2
      plate clipped to FuseTop + 1.06 um. The plate overshoots the virtual one
      by ``_A_PLATE_EXT - 1.06``, so Metal2 of other nets and the Metal2
      landing pads of their vias stay ``1.2 - overshoot`` from the plate. The
      keep-out is centred on the plate (the cell is symmetric), not on the
      bbox, which also holds the Metal3 pads. It also covers Metal4 (and so
      every Via3 landing): see the comment at the return.
    """
    x0, y0, x1, y1 = bbox
    if stack == "m2m3":
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        half = size / 2.0 + _A_PLATE_EXT + (A_MIM1_SPACE - (_A_PLATE_EXT - A_VIRTUAL_PLATE))
        # Metal4 too: variant D (option B, what Tiny Tapeout's precheck runs)
        # treats Metal4 touching FuseTop as a bottom plate and adds MIMTM.1 and
        # MIMTM.10 (Via3 on it) to the expected MIMTM.3. Blocking met4 also
        # blocks the Via3 landing pads, so the top plate leaves on Metal3.
        return ["met2", "met4"], (cx - half, cy - half, cx + half, cy + half)
    k = _MIM_KEEPOUT
    return ["met4"], (x0 - k, y0 - k, x1 + k, y1 + k)


def _via_stack(c, center, via_layer, upper, lower) -> None:
    """One via plus its two landing pads, centred on `center`."""
    x, y = center
    vs = _VIA_SIZE if via_layer == VIA4 else _VIA3_SIZE
    for lay in (upper, lower):
        c.add_polygon(
            [
                (x - _PAD / 2, y - _PAD / 2),
                (x + _PAD / 2, y - _PAD / 2),
                (x + _PAD / 2, y + _PAD / 2),
                (x - _PAD / 2, y + _PAD / 2),
            ],
            layer=lay,
        )
    c.add_polygon(
        [
            (x - vs / 2, y - vs / 2),
            (x + vs / 2, y - vs / 2),
            (x + vs / 2, y + vs / 2),
            (x - vs / 2, y + vs / 2),
        ],
        layer=via_layer,
    )


# ── shared port helper ─────────────────────────────────────────────────


def _add_ports(c: gf.Component, term: str, center: Tuple[float, float], width: float, layer) -> None:
    """Add one port per compass direction for a terminal.

    The router picks whichever side it can reach, exactly as it does for the
    gLayout MOS ports (`multiplier_0_drain_N` and friends), so the naming
    convention has to match: ``<terminal>_<N|E|S|W>``.
    """
    x, y = center
    orient = {"N": 90.0, "E": 0.0, "S": 270.0, "W": 180.0}
    for d in _DIRS:
        c.add_port(name=f"{term}_{d}", center=(x, y), width=width, orientation=orient[d], layer=layer)


# ══════════════════════════════════════════════════════════════════════
# sky130A passives, drawn from the profile (``profile.data["passives"]``)
# ══════════════════════════════════════════════════════════════════════
#
# Nothing below is shared with the GF180 drawings above: every layer number
# and rule comes from the sky130A profile, so a GF180 run cannot be moved by
# this code and a sky130 run cannot pick up a GF180 literal.


def _sky_rules(profile, section: str) -> dict:
    data = (getattr(profile, "data", None) or {}).get("passives")
    if not data or section not in data:
        raise ValueError(f"profile {getattr(profile, 'name', '?')} has no passives.{section} rules")
    return data[section]


def _sky_layers(profile) -> dict:
    return {k: tuple(v) for k, v in profile.data["passives"]["layers"].items()}


def _rect(c: gf.Component, layer, x0, y0, x1, y1) -> None:
    c.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=layer)


def sky130_poly_resistor(profile, model: str, width: float, length: float, pdk=None) -> gf.Component:
    """A ``sky130_fd_pr__res_xhigh_po_*`` resistor from PDK layers.

    ``width`` must be the model's own width (0.35, 0.69, 1.41, 2.85, 5.73 um:
    the model name carries it, Magic's extractor matches only those). The
    resistive length is the ``poly.res`` marker (66/13), which is what Magic
    reports as ``l``; the ``head_um`` contact heads lie beyond it on both
    ends. Contact scheme and head dimensions follow the Magic generator
    ``sky130::sky130_fd_pr__res_xhigh_po_*`` (licon bar columns on the poly,
    li1 with an mcon grid, met1 head), except urpm, which that generator
    draws 0.75 um wide against the deck's ``urpm.1a`` minimum of 1.27 um.

    Terminals ``p`` (+y head) and ``n`` (-y head) leave on physical met1
    (68/20), a glayer ``met2`` shape, which is a device-connection layer in
    the routing policy.

    With ``pdk`` (the mapped gLayout PDK) the resistor is surrounded by a
    substrate tap ring that carries the ``body`` terminal as ``tie_*`` ports,
    the same names the MOS devices use. Magic extracts the resistor's third
    terminal as the p-substrate, so a netlist tying ``body`` to ground only
    LVS-matches if the layout really connects substrate to that net; without a
    tap nothing does.
    """
    cfg = _sky_rules(profile, "res_xhigh_po")
    w0 = cfg["widths_um"].get(str(model).lower())
    if w0 is None:
        raise ValueError(f"no native drawing for resistor model {model!r}")
    if abs(width - w0) > 1e-6:
        raise ValueError(
            f"{model} is drawn only at W={w0} um (got {width}); Magic extracts the model by its width"
        )
    if length < cfg["l_min_um"]:
        raise ValueError(f"{model}: length {length} um < minimum {cfg['l_min_um']} um")
    L = _sky_layers(profile)
    c = gf.Component()
    hl = length / 2.0
    head = cfg["head_um"]
    pe = cfg["poly_head_ext_um"]
    hw = width / 2.0
    end = hl + head + pe  # outer end of the poly head

    _rect(c, L["poly"], -hw, -end, hw, end)
    _rect(c, L["poly_res"], -hw, -hl, hw, hl)
    uhw = max(hw + cfg["urpm_enc_poly_um"], cfg["urpm_min_w_um"] / 2.0)
    _rect(
        c, L["urpm"], -uhw, -(hl + head + cfg["urpm_head_ext_um"]), uhw, hl + head + cfg["urpm_head_ext_um"]
    )
    _rect(
        c,
        L["npc"],
        -(hw + cfg["npc_side_um"]),
        -(end + cfg["npc_head_ext_um"]),
        hw + cfg["npc_side_um"],
        end + cfg["npc_head_ext_um"],
    )
    _rect(
        c,
        L["psdm"],
        -(hw + cfg["psdm_side_um"]),
        -(end + cfg["psdm_head_ext_um"]),
        hw + cfg["psdm_side_um"],
        end + cfg["psdm_head_ext_um"],
    )

    lw = cfg["licon_w_um"]
    n_lic = max(
        1,
        int(
            (width - 2 * cfg["poly_licon_enc_um"] + cfg["licon_min_pitch_gap_um"])
            / (lw + cfg["licon_min_pitch_gap_um"])
            + 1e-9
        ),
    )
    lic_pitch = lw + cfg["licon_min_pitch_gap_um"]
    mc = cfg["mcon_um"]
    mp = cfg["mcon_pitch_um"]
    n_mc = int((width - 2 * cfg["mcon_li_margin_um"] - mc) / mp + 1e-9) + 1
    n_rows = int((head - cfg["mcon_first_um"] - mc) / mp + 1e-9) + 1
    m1_half = max(hw - 0.05, cfg["met1_head_min_w_um"] / 2.0)

    for sgn, term in ((1, "p"), (-1, "n")):

        def _y(lo, hi, sgn=sgn):
            a, b = sgn * lo, sgn * hi
            return (min(a, b), max(a, b))

        for i in range(n_lic):
            x = (i - (n_lic - 1) / 2.0) * lic_pitch
            y0, y1 = _y(hl, hl + head)
            _rect(c, L["licon"], x - lw / 2, y0, x + lw / 2, y1)
        y0, y1 = _y(hl - cfg["li_overlap_um"], end)
        _rect(c, L["li1"], -hw, y0, hw, y1)
        for k in range(n_rows):
            ylo = hl + cfg["mcon_first_um"] + k * mp
            y0, y1 = _y(ylo, ylo + mc)
            for i in range(n_mc):
                x = (i - (n_mc - 1) / 2.0) * mp
                _rect(c, L["mcon"], x - mc / 2, y0, x + mc / 2, y1)
        y0, y1 = _y(hl + cfg["met1_lo_off_um"], hl + cfg["met1_hi_off_um"] + head)
        _rect(c, L["met1"], -m1_half, y0, m1_half, y1)
        _add_ports(c, term, (0.0, sgn * (hl + head / 2.0)), 2 * m1_half, L["met1"])

    if pdk is not None:
        from glayout.primitives.guardring import tapring

        clear = cfg["tap_clear_um"]
        ring = tapring(
            pdk,
            enclosed_rectangle=(2 * (hw + clear), 2 * (end + clear)),
            sdlayer="p+s/d",
            horizontal_glayer="met2",
            vertical_glayer="met1",
        )
        ref = c << ring
        c.add_ports(ref.get_ports_list(), prefix="tie_")
        c.info["tie_ring"] = True

    c.name = (
        f"mg_{str(model).lower().replace('sky130_fd_pr__', '')}"
        f"_l{length:g}{'_tie' if pdk is not None else ''}"
    ).replace(".", "p")
    return c


def sky130_mim_cap(profile, model: str, width: float, length: float) -> gf.Component:
    """A ``sky130_fd_pr__cap_mim_m3_1`` MIM (met3 / capm / met4) from PDK layers.

    ``capm`` (89/44) is the top plate, ``met3`` (70/20) the bottom plate and
    ``met4`` (71/20) reaches the top plate through a ``via3`` (70/44) array;
    Magic extracts ``sky130_fd_pr__cap_mim_m3_1 w= l=`` from the ``capm`` size.

    Both terminals leave on physical met2 (69/20, glayer ``met3``), one layer
    *below* the plate metals, on pads 1.2 um square:

    * ``n`` (bottom plate): a via2 array in the right margin of a rectangular
      met3 plate (kept rectangular: a tab makes Magic's met3-to-capm spacing
      rule fire against the plate's own edge);
    * ``p`` (top plate): met4 strap to the left, down by via3 onto a met3 pad
      that stands ``keepout_um`` clear of capm (Magic: met3 to mimcap 1.34 um,
      KLayout capm.2b_a: 1.2 um from the plate grown by 0.14), then by via2.
    """
    cfg = _sky_rules(profile, "mim_m3_1")
    if str(model).lower() != "sky130_fd_pr__cap_mim_m3_1":
        raise ValueError(f"no native drawing for capacitor model {model!r}")
    for name, v in (("width", width), ("length", length)):
        if not cfg["size_min_um"] <= v <= cfg["size_max_um"]:
            raise ValueError(
                f"{model}: {name} {v} um outside [{cfg['size_min_um']}, {cfg['size_max_um']}] um"
            )
    L = _sky_layers(profile)
    c = gf.Component()
    hw, hl = width / 2.0, length / 2.0
    pad = cfg["pad_um"]

    # capm + bottom plate: rectangular, wider on the right for the n pad
    bot_l = -(hw + cfg["capm_bot_enc_um"])
    bot_r = hw + cfg["capm_bot_enc_um"] + cfg["pad_gap_um"] + pad + cfg["bot_margin_um"]
    bot_t = hl + cfg["capm_bot_enc_um"]
    _rect(c, L["capm"], -hw, -hl, hw, hl)
    _rect(c, L["met3"], bot_l, -bot_t, bot_r, bot_t)

    # top plate: via3 array inside capm, met4 plate over it
    v3, vp, vm = cfg["via3_um"], cfg["via3_pitch_um"], cfg["via3_margin_um"]
    nx = int((width - 2 * vm - v3) / vp + 1e-9) + 1
    ny = int((length - 2 * vm - v3) / vp + 1e-9) + 1
    for i in range(nx):
        for j in range(ny):
            x = -((nx - 1) * vp) / 2.0 + i * vp
            y = -((ny - 1) * vp) / 2.0 + j * vp
            _rect(c, L["via3"], x - v3 / 2, y - v3 / 2, x + v3 / 2, y + v3 / 2)
    inset = cfg["top_met4_inset_um"]
    top_l = -(hw - inset)

    # p pad: met3 pad clear of capm, joined to the met4 plate by a strap + via3
    p_cx = -(hw + cfg["keepout_um"] + pad / 2.0)
    _rect(c, L["met4"], top_l, -(hl - inset), hw - inset, hl - inset)
    _rect(c, L["met4"], p_cx - pad / 2.0, -pad / 2.0, top_l, pad / 2.0)
    _rect(c, L["met3"], p_cx - pad / 2.0, -pad / 2.0, p_cx + pad / 2.0, pad / 2.0)
    n_cx = hw + cfg["capm_bot_enc_um"] + cfg["pad_gap_um"] + pad / 2.0
    na = cfg["via2_array"]
    v2, v2p = cfg["via2_um"], cfg["via2_pitch_um"]
    for cx, term in ((p_cx, "p"), (n_cx, "n")):
        _rect(c, L["met2"], cx - pad / 2.0, -pad / 2.0, cx + pad / 2.0, pad / 2.0)
        for i in range(na):
            for j in range(na):
                x = cx - ((na - 1) * v2p) / 2.0 + i * v2p
                y = -((na - 1) * v2p) / 2.0 + j * v2p
                _rect(c, L["via2"], x - v2 / 2, y - v2 / 2, x + v2 / 2, y + v2 / 2)
        _add_ports(c, term, (cx, 0.0), pad, L["met2"])
    # via3 landing the strap on the p met3 pad
    for i in range(na):
        for j in range(na):
            x = p_cx - ((na - 1) * v2p) / 2.0 + i * v2p
            y = -((na - 1) * v2p) / 2.0 + j * v2p
            _rect(c, L["via3"], x - v3 / 2, y - v3 / 2, x + v3 / 2, y + v3 / 2)

    c.name = f"mg_cap_mim_m3_1_{width:g}x{length:g}".replace(".", "p")
    return c
