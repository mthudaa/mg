"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Analog-aware placement that produces a *routable* floorplan.

Replaces the "stack devices in rows and hope" behaviour with a placer that
knows what the router will need:

  * correct device geometry      — SPICE W is a TOTAL width; gLayout wants
                                   per-finger width (see Device.finger_width)
  * matching / symmetry          — diff pairs straddle the axis, mirrors sit
                                   adjacent, matched devices share orientation
  * routing channels             — explicit gaps are reserved between rows and
                                   between clusters, not left to chance
  * pin accessibility            — access points are read back from the
                                   *transformed* reference, never cached from
                                   before the move (§17)
  * real obstacles               — device geometry is exported per layer from
                                   the actual gdsfactory polygons (§58)
  * routability feedback         — trial routing can widen channels and rerun

The legacy ``mg.placement.placement()`` entry point is untouched apart from
its device-width bug fix, so existing scripts keep working.
"""

import math
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from gdsfactory import Component
from glayout import resistor
from mg.passives import (
    HRES_MIN_WIDTH,
    poly_resistor,
    mim_cap,
    RES_MIN_WIDTH,
    CAP_MIN_SIZE,
    A_MIM8B_MAX_AREA,
    mim_model_stack,
    mim_keepout,
)

from mg.design_context import (
    BoundingBox,
    Device,
    Obstacle,
    PinAccessPoint,
    Placement,
    Zone,
)
from mg.pdk_rules import pdk_constant


class HintError(ValueError):
    """A placement hint the placer cannot honour.

    Still a ``ValueError`` for callers that catch that. ``code`` is the token
    the message starts with (``HINT_PATTERN_INVALID`` ...); ``ref`` is a
    JSON-pointer-like path into the hints file (``row_pattern[0].pattern``)
    that the agent tools put on the issue, so the agent can find the line.
    """

    def __init__(self, code: str, message: str, ref: Optional[str] = None):
        super().__init__(f"{code}: {message}")
        self.code, self.ref = code, ref


def default_device_length(pdk) -> float:
    """Drawn L (um) for a device that carries none, per PDK.

    GF180 keeps 0.5. sky130 is 0.15 (nfet/pfet_01v8 lmin). An unrecognised PDK
    keeps the longer, conservative 0.5 -- legal in both processes.
    """
    return float(pdk_constant(pdk, "default_length"))


def check_isolation_supported(cfg, pdk) -> None:
    """Refuse a deep n-well request on a PDK that has no isolation generator.

    The silent alternative -- ignoring the request, or building the device on
    the wrong well -- yields a layout whose bulk bias differs from the netlist.
    """
    if pdk_constant(pdk, "deep_nwell_isolation"):
        return
    asked = bool(getattr(cfg, "with_dnwell", False)) or bool(getattr(cfg, "dnwell_devices", None))
    if asked:
        raise ValueError(
            f"deep n-well isolation was requested "
            f"(with_dnwell={bool(cfg.with_dnwell)}, dnwell_devices="
            f"{sorted(cfg.dnwell_devices)}) but PDK "
            f"{getattr(pdk, 'name', pdk)!r} has no deep n-well NMOS in MG; "
            f"drop the request or use a GF180 PDK"
        )


class PlacementConfig:
    """Every placement weight and spacing, in one place (§20)."""

    def _row_options(self, kw) -> None:
        """Rows of the symmetric floorplan (:mod:`mg.row_packing`)."""
        # False: one row per critical pair and per group of shared devices,
        # whatever the shape of the result.
        self.row_packing: bool = kw.get("row_packing", True)
        # A shape preference applies only when the designer requests it.
        window = kw.get("row_aspect")
        if window is not None and not isinstance(window, (list, tuple)):
            raise ValueError("row_aspect expects [low, high]")
        self.row_aspect = None if window is None else tuple(window)
        # An outline already inside row_aspect keeps its rows unless another
        # candidate scores this fraction lower.
        self.row_packing_margin: float = kw.get("row_packing_margin", 0.1)
        self.row_max_candidates: int = kw.get("row_max_candidates", 24)
        # Weights. Wire length and area are relative to the one-axis rows, so
        # 1.0 of either means "as before".
        self.w_row_wirelength: float = kw.get("w_row_wirelength", 1.0)
        self.w_row_area: float = kw.get("w_row_area", 0.5)
        self.w_row_aspect: float = kw.get("w_row_aspect", 2.0)
        self.w_row_axis: float = kw.get("w_row_axis", 0.25)
        # Set by the pipeline: returns the width (um) of the macro frame on each
        # side. A function, because drawing the frame takes over a second and
        # only a floorplan with matched pairs asks for it.
        self.frame_margin: Optional[Callable[[], float]] = None
        numbers = (*(self.row_aspect or ()), self.row_packing_margin, self.w_row_wirelength)
        numbers += (self.w_row_area, self.w_row_aspect, self.w_row_axis)
        if (
            not isinstance(self.row_packing, bool)
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in numbers)
            or not all(math.isfinite(v) for v in numbers)
            or (self.row_aspect is not None and (
                len(self.row_aspect) != 2 or not 0 < self.row_aspect[0] < self.row_aspect[1]
            ))
            or self.row_packing_margin >= 1
            or type(self.row_max_candidates) is not int
            or self.row_max_candidates < 1
        ):
            raise ValueError(
                "row_packing is a boolean, row_aspect is [low, high] with 0 < low < high, "
                "row_packing_margin is in [0, 1), row_max_candidates is a positive integer "
                "and the w_row_* weights are not negative"
            )

    def bind_pdk(self, pdk) -> None:
        """Take the per-PDK n-well floor unless the caller set one. Idempotent."""
        if not self._nwell_spacing_explicit:
            self.nwell_spacing = float(pdk_constant(pdk, "nwell_placement_floor"))

    #: every keyword the constructor reads; anything else is a typo
    ALLOWED_KEYS = frozenset(
        {
            "channel_x",
            "channel_y",
            "trim_gate_bus",
            "intra_cluster_gap",
            "nwell_spacing",
            "profile",
            "max_channel_x",
            "max_channel_y",
            "w_wirelength",
            "w_congestion",
            "w_symmetry",
            "w_matching",
            "refine_passes",
            "trial_route",
            "max_placement_attempts",
            "with_dnwell",
            "dnwell_devices",
            "allow_active_resistor",
            "with_dummy",
            "mim_antenna_relief",
            "mim_via_pitch",
            "with_tie",
            "symmetric_floorplan",
            "row_packing",
            "row_aspect",
            "row_packing_margin",
            "row_max_candidates",
            "w_row_wirelength",
            "w_row_area",
            "w_row_aspect",
            "w_row_axis",
            "stage_tiling",
            "stage_tiles_per_row",
            "matched_dummies",
            "matched_arrays",
            "max_array_units",
            "array_rows",
            "shared_islands",
            "hints",
            "routing_pitch_um",
            "verbosity",
            # removed flag, still accepted and ignored: the n-well floor holds
            # whatever a legacy caller passes (tests/test_nwell_spacing.py)
            "shared_pfet_nwell",
        }
    )

    def __init__(self, **kw):
        unknown = sorted(set(kw) - self.ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"unknown placement option(s) {unknown}; allowed: {sorted(self.ALLOWED_KEYS)}")
        # channels
        self.channel_x: float = kw.get("channel_x", 3.0)  # gap between clusters in a row
        self.channel_y: float = kw.get("channel_y", 6.0)  # gap between rows
        self.trim_gate_bus = kw.get("trim_gate_bus", "none")
        if self.trim_gate_bus not in ("none", "west", "east", "both"):
            raise ValueError("trim_gate_bus must be none, west, east or both")
        self.intra_cluster_gap: float = kw.get("intra_cluster_gap", 1.0)

        # ── n-well separation between PFETs ───────────────────────────
        # Every gLayout PMOS carries its own n-well, so two adjacent PFETs
        # are two wells. The GF180 deck checks well spacing by EXTRACTED
        # CONNECTIVITY (rule_decks/nwell.rb, conn_space(nwell, 0.6, 1.4)):
        # wells that are electrically joined get 0.6um (NW.2a_LV), wells
        # that are not get 1.4um (NW.2b_LV). Placement cannot know whether
        # the supply will actually reach a well tap, so it assumes the
        # conservative case.
        #
        # intra_cluster_gap alone is 1.0um -- BELOW the 1.4um the deck
        # requires -- which is precisely how a matched PFET pair lands in
        # NW.2b_LV. This gap is applied between horizontally adjacent PMOS
        # devices, on top of the ordinary cluster/channel gap.
        #
        # 1.5um rather than the deck's 1.4um is a deliberate 0.1um guard
        # band: the device bounding box and its n-well edge are not the
        # same line, and grid snapping moves both.
        # This is a HARD FLOOR between any two n-well islands, not a target.
        # There is deliberately no "they share a well" exemption: nothing in
        # this flow merges n-wells, so every PFET is its own island and an
        # exemption could only ever promise a merge that does not happen —
        # which produced two islands at the bare 1.0um cluster gap and a
        # guaranteed NW.2b_LV. If a device generator that genuinely merges
        # wells is added later, the post-placement measurement below will
        # report a single island and this spacing simply stops applying.
        # 1.5 is the GF180 floor; a PDK profile (or bind_pdk) supplies its own.
        self._nwell_spacing_explicit = "nwell_spacing" in kw
        self.nwell_spacing: float = kw.get(
            "nwell_spacing", pdk_constant(kw.get("profile"), "nwell_placement_floor")
        )
        self.max_channel_x: float = kw.get("max_channel_x", 14.0)
        self.max_channel_y: float = kw.get("max_channel_y", 24.0)

        # cost weights (§20)
        self.w_wirelength: float = kw.get("w_wirelength", 1.0)
        self.w_congestion: float = kw.get("w_congestion", 2.0)
        self.w_symmetry: float = kw.get("w_symmetry", 25.0)
        self.w_matching: float = kw.get("w_matching", 10.0)

        # refinement
        self.refine_passes: int = kw.get("refine_passes", 40)
        self.trial_route: bool = kw.get("trial_route", True)
        self.max_placement_attempts: int = kw.get("max_placement_attempts", 3)

        # device generation
        # with_dnwell puts EVERY nmos in a deep n-well; dnwell_devices names
        # individual instances. Per-device is the normal case — a blanket DNW
        # roughly triples each device's area.
        self.with_dnwell: bool = kw.get("with_dnwell", False)
        self._explicit_isolation_options = set(kw) & {"with_dnwell", "dnwell_devices"}
        self.isolation_mode = None
        self.resolved_dnwell_devices = None
        self.isolation_reasons = {}
        self.dnwell_devices: set = set(kw.get("dnwell_devices", ()) or ())
        # Accept glayout's pfet-based resistor for a netlist that asked for a
        # passive one. The layout will not LVS-match; off by default.
        self.allow_active_resistor: bool = kw.get("allow_active_resistor", False)
        self.with_dummy: bool = kw.get("with_dummy", False)
        self.mim_antenna_relief = kw.get("mim_antenna_relief", False)
        if not isinstance(self.mim_antenna_relief, bool):
            raise ValueError("mim_antenna_relief must be boolean")
        self.mim_via_pitch = kw.get("mim_via_pitch")
        if self.mim_via_pitch is not None and not self.mim_antenna_relief:
            raise ValueError("mim_via_pitch requires mim_antenna_relief")
        self.with_tie: bool = kw.get("with_tie", True)

        # ── analog symmetry (mg.matching) ────────────────────────────
        # symmetric_floorplan: when the netlist has a differential or
        # cross-coupled pair, lay the circuit out about one vertical axis —
        # each matched pair adjacent across it, the devices both halves
        # share centred on it, everything else mirrored on the flanks.
        # A netlist with no such pair, or a run with placement hints, takes
        # the row floorplan exactly as before.
        self.symmetric_floorplan: bool = kw.get("symmetric_floorplan", True)
        self._row_options(kw)
        # stage_tiling: identical repeated stages (ring-oscillator cells,
        # delay lines, buffer chains) are placed as identical tiles at one
        # uniform pitch, in signal order. Row floorplan only; hints and the
        # symmetric floorplan are left as they are.
        self.stage_tiling: bool = kw.get("stage_tiling", True)
        # stage_tiles_per_row: fold a long repetition group into several
        # serpentine bands of at most this many tiles (0 = one unlimited row).
        self.stage_tiles_per_row: int = kw.get("stage_tiles_per_row", 0)
        # matched_dummies: give every matched MOS device a dummy gate at each
        # end, so its outer fingers etch like inner ones. The dummies are
        # drawn with all four terminals on the bulk; LVS filters exactly
        # those and reports how many (mg.checks.filter_unused_mos).
        self.matched_dummies: bool = kw.get("matched_dummies", True)
        # matched_arrays: draw a two-device matched group as ONE array of
        # single-finger unit cells, interleaved in the pattern that leaves
        # the least gradient mismatch (mg.matching), inside one well and one
        # tie ring. Only when that pattern is common-centroid; a pair of
        # single-finger devices has no such pattern and stays two devices.
        self.matched_arrays: bool = kw.get("matched_arrays", True)
        self.array_rows = kw.get("array_rows", 1)
        if type(self.array_rows) is not int or self.array_rows not in (1, 2):
            raise ValueError("array_rows must be 1 or 2")
        self.max_array_units: int = int(kw.get("max_array_units", 48))
        #: devices that get dummies this run; filled in by place()
        self.dummy_devices: set = set()
        # shared_islands: a matching-critical NMOS pair that is isolated by a
        # deep n-well shares ONE island (one p-well, one deep n-well, one
        # substrate ring) instead of getting an island per device. Only for
        # devices on the same bulk net; see mg.isolation.
        self.shared_islands: bool = kw.get("shared_islands", True)
        #: device -> the device it shares an island with; filled in by place()
        self.island_mates: dict = {}

        # Placement hints — how an agent moves devices without a mouse. All
        # optional; with none given the floorplan is exactly the automatic one.
        #   rows   {dev: row}            row 0 is the top row
        #   order  {row: [dev, ...]}     left-to-right order; that row is not
        #                                reshuffled by the HPWL refinement
        #   groups [{kind, devices}]     keep these together as a matched set
        #   array  [{devices, cols, gap}] grid in row-major order (e.g. a 3x3
        #                                common-centroid PNP block)
        #   fixed  {dev: {x, y}}         lower-left corner of the device slot
        self.hints: dict = dict(kw.get("hints") or {})
        # Internal checked optimizer replay. Independent of hints: arrays,
        # automatic symmetry, and shared islands must still be constructed.
        self.optimization_capture = False
        self.optimization_plan = None
        self.optimization_model = None
        #: Router track pitch (um) from the router configuration, set by the
        #: pipeline; bounds the optimizer's packing clearance from below.
        self.routing_pitch_um = kw.get("routing_pitch_um")
        #: PDK profile; set from the DesignContext by place()
        self.profile = kw.get("profile")

        self.verbosity: int = kw.get("verbosity", 1)

    def log(self, level, msg):
        if self.verbosity >= level:
            print(msg)


# ── device generation ──────────────────────────────────────────────────

_DEV_CACHE: Dict[tuple, object] = {}


def _passive_family(profile) -> str:
    """The process family that selects the passive drawings (``gf180``/``sky130``).

    GF180 is the default, including when no profile is bound, so a GF180
    run takes exactly the code path it always did.
    """
    return getattr(profile, "family", None) or "gf180"


def _cap_stack(dev, cfg) -> str:
    """Which MIM a capacitor model asks for: ``m4m5`` or ``m2m3``.

    Unqualified legacy spellings (``cap``, ``cap_mim_2f0fF``) keep drawing the
    M4/M5 MIM. A model naming any other metal pair is refused: building it as
    something else would put a different device in the layout. An M2/M3 model
    is drawn only where the profile marks it layout-capable.
    """
    model = (dev.model or "").lower()
    stack = mim_model_stack(model)
    if stack is None and any(t in model for t in ("_m2m3_", "_m3m4_")):
        stack = "m3m4" if "_m3m4_" in model else "m2m3"
    if stack in (None, "m4m5"):
        return "m4m5"
    spec = cfg.profile.device(dev.model) if getattr(cfg, "profile", None) else None
    if stack == "m2m3" and (spec is None or spec.layout):
        return "m2m3"
    raise UnsupportedDeviceError(
        f"{dev.name}: capacitor model '{dev.model}' names the metal pair "
        f"{stack}, which has no layout generator. Drawn: Metal4/Metal5 "
        f"(cap_mim_*_m4m5_*) and Metal2/Metal3 (cap_mim_*_m2m3_*)."
    )


#: Most fingers one drawn row may carry when SPICE ``m`` is folded into
#: fingers (see :func:`drawn_geometry`).
MAX_FOLDED_FINGERS = 32


def drawn_geometry(dev: Device) -> Tuple[float, int, int]:
    """``(width_per_finger, fingers, multipliers)`` handed to gLayout.

    SPICE semantics: ``W`` is the width of ONE instance, split over its ``nf``
    fingers; ``m`` is the number of identical instances in parallel, each of
    full ``W``.  ``W=10u nf=1 m=24`` is therefore 24 fingers of 10 um (240 um
    in total), which is what netgen sees on the schematic side.  The parser's
    ``Device.finger_width`` divides W by ``nf * m`` instead; for ``m > 1`` that
    drew 24 fingers of 0.42 um, narrower than the active-to-met1 contact
    (0.46 um), and gLayout's ``via_array`` raised.  ``finger_width`` is kept
    for non-MOS devices and as a fallback when W is unknown.

    ``m`` is folded into the finger row, as AGENTS.md prefers ``nf`` over
    ``m``: a single row keeps one drain/gate/source ladder (the ports the
    router uses exist on multiplier row 0 only) and an aspect ratio near 1.
    Folding stops at :data:`MAX_FOLDED_FINGERS` fingers per row; the remaining
    copies become gLayout multiplier rows.  The unit count
    ``fingers * multipliers`` always equals ``nf * m``.
    """
    nf = max(1, int(dev.fingers))
    m = max(1, int(dev.multipliers))
    if not dev.is_mos:
        return (dev.finger_width if dev.finger_width else (dev.width or 3.0)), nf, m
    if dev.width:
        w = float(dev.width) / nf
    else:
        w = dev.finger_width if dev.finger_width else 3.0
    k = max((d for d in range(1, min(m, MAX_FOLDED_FINGERS // nf) + 1) if m % d == 0), default=1)
    return w, nf * k, m // k


def _bare(name: str) -> str:
    """Instance name without its leading X, for building XDUMMY_ names."""
    return name[1:] if name[:1] in "Xx" and len(name) > 1 else name


def _dummy_records(pdk, dev: Device, prefix: str, parent: str, n: int) -> list:
    """Schematic records for ``n`` layout dummy gates (D=G=S=B on the bulk net)."""
    net = (dev.terminals or {}).get("body") or ""
    w = drawn_geometry(dev)[0]
    length_um = dev.length or default_device_length(pdk)
    return [
        {
            "name": f"{prefix}_{k}",
            "for": parent,
            "model": dev.model,
            "w": float(w),
            "l": float(length_um),
            "net": net,
        }
        for k in range(int(n))
    ]


def unit_width(dev: Device) -> float:
    """Width of one drawn finger / unit transistor, in um."""
    return drawn_geometry(dev)[0]


def _gf180_contacted_channel(pdk, master, width, length, gates):
    """Compatibility entry for the original GF180 contacted-channel helper."""
    from mg.glayout_devices import contacted_channel

    try:
        return contacted_channel(pdk, master, width, length, gates)
    except ValueError as exc:
        raise UnsupportedDeviceError(str(exc)) from exc


def build_device(pdk, dev: Device, cfg: PlacementConfig, dnwell: Optional[bool] = None):
    """Create the gLayout primitive for one logical device.

    ``dnwell=False`` builds an NMOS without its own deep n-well and substrate
    ring, for a device that is isolated by a shared island instead.

    THE WIDTH FIX: SPICE ``W=8u nf=2`` means a device 8um wide built from two
    4um fingers.  gLayout's ``width`` argument is *per finger*
    ("fingers: introduces additional fingers ... of width=width"), so passing
    the SPICE W straight through made every multi-finger device nf x m times
    too wide.  Device.finger_width carries the corrected value.
    """
    w, nfing, nmult = drawn_geometry(dev)
    length_um = dev.length or default_device_length(pdk)
    dnw = _wants_dnwell(dev, cfg) if dnwell is None else bool(dnwell)
    dummy = bool(cfg.with_dummy or dev.name in (cfg.dummy_devices or ()))
    if hasattr(pdk, "mapped"):
        if dnw:
            raise UnsupportedDeviceError("No deep well available on this adapter")
        if not dev.is_mos:
            return pdk.passive(dev)
        if "_hv_" in dev.model.lower():
            if dummy or nfing != 1 or nmult != 1:
                raise UnsupportedDeviceError("Use native SG13 routing for high-voltage arrays")
            return pdk.passive(dev)
        if dev.model.lower() != pdk.mapped.models[dev.kind[0] + "fet"]:
            raise UnsupportedDeviceError(f"Unsupported SG13 MOS model {dev.model}")
        if nmult > 1 and not dummy:
            total = nfing * nmult
            nfing = pdk.fold_columns(total, length_um)
            nmult = total // nfing
        pdk = pdk.mapped
    if dev.kind == "res" and _passive_family(cfg.profile) == "sky130":
        # Checked before the cache: the key has no body net, so a cached
        # ground-body drawing must not satisfy a resistor on another net.
        body = str((dev.terminals or {}).get("body") or "")
        grounds = {g.lower() for g in cfg.profile.conventions.get("ground_names", [])}
        if body and body.lower() not in grounds:
            raise UnsupportedDeviceError(
                f"{dev.name}: body net '{body}' is not a ground net "
                f"{sorted(grounds)}; the sky130 resistor sits in the p-substrate "
                f"and its tap ring is tied to ground only."
            )
    # The model and PDK are part of the identity: a ppolyf_u and a
    # ppolyf_u_1k of the same size are different drawings, and a process
    # switch must never reuse the other PDK's cell.
    key = (
        getattr(pdk, "name", str(id(pdk))),
        (dev.model or "").lower(),
        dev.kind,
        round(w, 6),
        round(length_um, 6),
        nfing,
        nmult,
        dnw,
        dummy,
        cfg.with_tie,
        cfg.mim_antenna_relief,
        cfg.mim_via_pitch,
    )
    if key in _DEV_CACHE:
        return _DEV_CACHE[key]

    if dev.is_mos:
        from mg.glayout_devices import mos

        c = mos(
            pdk,
            dev.kind,
            width=w,
            length=length_um,
            fingers=nfing,
            multipliers=nmult,
            with_tie=cfg.with_tie,
            with_dummy=dummy,
            dnwell=dnw and dev.kind == "nmos",
        )
    elif dev.kind == "res":
        # A netlist asking for a real passive resistor (ppolyf_u, npolyf_u,
        # ...) gets one built from PDK layers by mg.passives, which Magic
        # extracts as that primitive with the right r_width/r_length.
        # glayout's resistor() is, in its own words, "a diode connected pfet
        # which acts as a programmable resistor" — it extracts as pfet_03v3
        # and can never LVS-match a passive model, so it is used only when the
        # netlist actually asked for a pfet-based resistor.
        model = (dev.model or "").lower()
        if _passive_family(cfg.profile) == "sky130":
            # sky130A: drawn from the profile's own layers (passives.res_*).
            # Anything the profile does not list must not fall through to
            # gLayout's diode-connected pfet "resistor", which would LVS as
            # the wrong device.
            from mg.passives import sky130_poly_resistor

            spec = cfg.profile.device(dev.model)
            if spec is None or not spec.layout:
                raise UnsupportedDeviceError(
                    f"{dev.name}: no layout for resistor model '{dev.model}' in {cfg.profile.name}"
                )
            c = sky130_poly_resistor(cfg.profile, spec.model, width=w, length=length_um, pdk=pdk)
        elif model in _PASSIVE_RESISTOR_MODELS:
            if model not in _NATIVE_RESISTOR_MODELS:
                raise UnsupportedDeviceError(
                    f"{dev.name}: model '{dev.model}' is a passive resistor, but "
                    f"only {sorted(_NATIVE_RESISTOR_MODELS)} have a native "
                    f"generator. Building it from another primitive would put a "
                    f"different device in the layout and fail LVS."
                )
            min_w = HRES_MIN_WIDTH if model == "ppolyf_u_1k" else RES_MIN_WIDTH
            if w < min_w:
                raise UnsupportedDeviceError(
                    f"{dev.name}: W={w} um is below the minimum {min_w} um for a {model} resistor."
                )
            c = poly_resistor(width=w, length=length_um, model=model)
        else:
            # with_tie=True is required, not optional: without the well tie the
            # generated resistor violates DF.7 (N-well overlap of P-Diffusion)
            # on its own, before any routing touches it.
            c = resistor(
                pdk,
                width=w,
                length=length_um,
                multipliers=dev.multipliers,
                with_substrate_tap=False,
                with_tie=True,
                with_dnwell=cfg.with_dnwell,
            )
    elif dev.kind == "cap":
        # gf180mcuD's Magic tech defines the MIM as "mimcc mimcap metal5" over
        # metal4. glayout builds its MIM on met2/met3, so Magic recognises
        # nothing and the capacitor silently disappears from the extracted
        # netlist. mg.passives builds the stacks the foundry rule decks
        # define: metal4/metal5 (MIM option B) and metal2/metal3 (option A).
        if _passive_family(cfg.profile) == "sky130":
            # sky130A: met3/capm/met4 MIM drawn from the profile's layers.
            from mg.passives import sky130_mim_cap

            spec = cfg.profile.device(dev.model)
            if spec is None or not spec.layout:
                raise UnsupportedDeviceError(
                    f"{dev.name}: no layout for capacitor model '{dev.model}' in {cfg.profile.name}"
                )
            cw = float(dev.width) if dev.width else w
            cl = float(dev.length) if dev.length else cw
            c = sky130_mim_cap(cfg.profile, spec.model, width=cw, length=cl)
            _DEV_CACHE[key] = c
            return c
        stack = _cap_stack(dev, cfg)
        size = min(w, length_um)
        if stack == "m2m3" and w != length_um:
            raise UnsupportedDeviceError(f"{dev.name}: rectangular M2/M3 MIM is unsupported")
        if size < CAP_MIN_SIZE:
            raise UnsupportedDeviceError(
                f"{dev.name}: MIM top plate {size} um is below the MIMTM.8a "
                f"minimum {CAP_MIN_SIZE} um. gf180 has no smaller MIM."
            )
        if stack == "m2m3" and size * size > A_MIM8B_MAX_AREA:
            raise UnsupportedDeviceError(
                f"{dev.name}: MIM top plate {size}x{size} um^2 exceeds the "
                f"MIM.8b maximum {A_MIM8B_MAX_AREA:g} um^2; use several "
                f"capacitors in parallel."
            )
        c = mim_cap(
            size=w,
            stack=stack,
            length=length_um,
            antenna_relief=cfg.mim_antenna_relief,
            via_pitch=cfg.mim_via_pitch,
        )
    elif dev.kind == "bjt":
        # Vertical BJTs are fixed foundry cells; see mg.fixed_cells.
        profile = cfg.profile
        spec = profile.device(dev.model) if profile is not None else None
        if spec is None or not spec.layout:
            raise UnsupportedDeviceError(
                f"{dev.name}: no layout for BJT model '{dev.model}' in {getattr(profile, 'name', 'this PDK')}"
            )
        from mg.fixed_cells import build_fixed_device

        c = build_fixed_device(profile, spec.model)
    else:
        raise ValueError(f"no generator for device kind {dev.kind!r} ({dev.name})")

    _DEV_CACHE[key] = c
    return c


# ── terminal → port mapping (§15) ──────────────────────────────────────

_MOS_PORT_TEMPLATES = {
    "drain": "multiplier_0_drain_{d}",
    "gate": "multiplier_0_gate_{d}",
    "source": "multiplier_0_source_{d}",
}
# Native passives (mg.passives) expose "<terminal>_<N|E|S|W>" on met1 for the
# resistor and met5/met4 for the two capacitor plates. The glayout fallbacks
# name their terminals differently, so both sets are tried; the earlier
# templates ("multiplier_0_1_{d}") matched nothing at all, which is why
# passives used to harvest zero access points and could not be routed.
_RES_PORT_TEMPLATES = {"p": "p_{d}", "n": "n_{d}"}
_RES_PORT_FALLBACK = {"p": "pfet_drain_{d}", "n": "pfet_source_{d}"}

_CAP_PORT_TEMPLATES = {"p": "p_{d}", "n": "n_{d}"}
_CAP_PORT_FALLBACK = {"p": "top_met_{d}", "n": "bottom_met_{d}"}

_DIRECTIONS = ("N", "E", "S", "W")

# Real passive resistors in the GF180MCU model set. glayout has no generator
# for these; see build_device() for why that matters.
_PASSIVE_RESISTOR_MODELS = {
    "ppolyf_u",
    "npolyf_u",
    "ppolyf_u_1k",
    "nplus_u",
    "pplus_u",
    "rm1",
    "rm2",
    "rm3",
    "tm6k",
    "tm9k",
    "tm11k",
    "tm30k",
    "nwell",
}

# Of those, the ones mg.passives can actually build and that Magic extracts
# with the correct r_width/r_length. The rest have no generator; building them
# from a different primitive would silently put the wrong device in the layout.
_NATIVE_RESISTOR_MODELS = {"ppolyf_u", "ppolyf_u_1k"}


class UnsupportedDeviceError(NotImplementedError):
    """A netlist device the available primitives cannot build faithfully."""


def _wants_dnwell(dev, cfg) -> bool:
    """Whether this device gets a deep n-well.

    Three ways to ask, in order of precedence: the device was named in
    ``PlacementConfig.dnwell_devices``; the config turned it on for every
    NMOS; or the netlist implies it, because the device's bulk is not on the
    global ground and therefore cannot share the substrate.
    """
    if dev.kind != "nmos":
        return False
    if cfg.resolved_dnwell_devices is not None:
        return dev.name in cfg.resolved_dnwell_devices
    if dev.name in (cfg.dnwell_devices or ()):
        return True
    if cfg.with_dnwell:
        return True
    return bool(getattr(dev, "needs_dnwell", False))


def terminal_port_names(dev: Device) -> Dict[str, List[str]]:
    """Explicit, generator-aware mapping from a SPICE terminal to the
    physical port names gLayout emits.  Nothing is guessed later (§15)."""
    out: Dict[str, List[str]] = {}
    if dev.is_mos:
        for term, tmpl in _MOS_PORT_TEMPLATES.items():
            out[term] = [tmpl.format(d=d) for d in _DIRECTIONS]
        out["body"] = [f"tie_{d}_top_met_{d}" for d in _DIRECTIONS]
    elif dev.kind in ("res", "cap"):
        native, fallback = (
            (_RES_PORT_TEMPLATES, _RES_PORT_FALLBACK)
            if dev.kind == "res"
            else (_CAP_PORT_TEMPLATES, _CAP_PORT_FALLBACK)
        )
        for term, tmpl in native.items():
            out[term] = [tmpl.format(d=d) for d in _DIRECTIONS] + [
                fallback[term].format(d=d) for d in _DIRECTIONS
            ]
        if dev.kind == "res" and (
            "body" in dev.terminals or str(dev.model or "").lower().startswith("sky130_fd_pr__")
        ):
            # sky130 resistors carry a substrate tap ring (tie_*), the body
            # terminal; a drawing without one simply exposes none of these.
            out["body"] = [f"tie_{d}_top_met_{d}" for d in _DIRECTIONS]
    else:
        # fixed foundry cells (mg.fixed_cells) name ports <terminal>_<dir>
        for term in dev.terminals:
            out[term] = [f"{term}_{d}" for d in _DIRECTIONS]
    return out


def _layer_name(rules, layer_spec) -> Optional[str]:
    try:
        if isinstance(layer_spec, (tuple, list)):
            dt = int(layer_spec[1]) if len(layer_spec) > 1 else None
            return rules.name_of_gds(int(layer_spec[0]), dt)
        return rules.name_of_gds(int(layer_spec))
    except Exception:
        return None


def harvest_access_points(
    ctx,
    dev: Device,
    ref,
    cfg: PlacementConfig,
    names: Optional[Dict[str, List[str]]] = None,
    *,
    access_group: str = "",
) -> int:
    """Read access points back from the TRANSFORMED reference (§17/§26).

    Called strictly after the reference has been moved, and never cached
    across a later move — the placer re-harvests if it moves anything.

    ``names`` overrides the terminal -> port-name mapping, for a device that
    is one of several drawn in the same cell (a matched array).
    """
    rules = ctx.rules
    n = 0
    names = names if names is not None else terminal_port_names(dev)
    available = set(ref.ports)
    for term, candidates in names.items():
        net = dev.terminals.get(term)
        if not net:
            continue
        found = [p for p in candidates if p in available]
        if not found and term == "body":
            # some generators expose the tie only on one side
            found = [p for p in available if p.startswith("tie_") and "top_met" in p]
        for pname in found:
            port = ref.ports[pname]
            lname = _layer_name(rules, port.layer)
            if lname is None:
                continue
            ap = PinAccessPoint(
                instance=dev.name,
                terminal=term,
                net=net,
                layer=lname,
                x=float(port.center[0]),
                y=float(port.center[1]),
                orientation=float(port.orientation),
                port=port,
                direction=pname.rsplit("_", 1)[-1],
                access_group=access_group,
                width=float(getattr(port, "width", 0.0) or 0.0),
            )
            ctx.add_access_point(ap)
            n += 1
    return n


def harvest_obstacles(
    ctx, dev_name: str, ref, cfg: PlacementConfig, instances: Optional[List[str]] = None
) -> int:
    """Export real transformed device geometry as routing obstacles, and
    attribute each shape to a net (§58 + §40).

    Net attribution matters: a wire that merges with the drain's own metal is
    fine, the identical wire merging with the neighbouring source is a short,
    and a wire that neither merges nor clears either of them is a notch
    violation.  The router cannot tell those apart without ownership.

    Attribution works per (device, layer) by connected components: polygons
    that touch each other are one piece of metal, so a net discovered at any
    port in the component labels the whole component.  Testing only the
    polygon directly under a port attributed ~13% of the shapes; component
    propagation attributes essentially all of the connected metal.
    """
    rules = ctx.rules
    try:
        polys = ref.get_polygons(by_spec=True)
    except Exception:
        return 0

    # a matched array is one piece of geometry owned by several devices
    owners = set(instances or [dev_name])
    dev_aps = [ap for aps in ctx.net_to_access.values() for ap in aps if ap.instance in owners]

    n = 0
    for spec, plist in polys.items():
        lname = _layer_name(rules, spec)
        if lname is None:
            continue
        try:
            tol = rules.manufacturing_grid()
        except Exception:
            tol = 0.005

        boxes = []
        for pts in plist:
            xs = [float(p[0]) for p in pts]
            ys = [float(p[1]) for p in pts]
            bb = BoundingBox(min(xs), min(ys), max(xs), max(ys))
            # A ring or L-shape modelled by its bounding box claims everything
            # it encloses — a tie ring would then "contain" the drain metal
            # inside it and read as a short. Such polygons (sky130 gLayout tie
            # rings, foundry BJT cells) are split into rectangles; plain
            # rectangles, all gf180 gLayout geometry, take the old path.
            if len(pts) > 4 and _poly_area(xs, ys) < 0.9 * bb.area:
                from mg.fixed_cells import rect_decompose

                for rx0, ry0, rx1, ry1 in rect_decompose(list(zip(xs, ys))):
                    boxes.append(BoundingBox(rx0, ry0, rx1, ry1))
            else:
                boxes.append(bb)
        if not boxes:
            continue

        # connected components over touching polygons
        parent = list(range(len(boxes)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(i, j):
            ri, rj = find(i), find(j)
            if ri != rj:
                parent[rj] = ri

        for i in range(len(boxes)):
            gi = boxes[i].inflate(tol)
            for j in range(i + 1, len(boxes)):
                if gi.overlaps(boxes[j]):
                    union(i, j)

        comp_net = {}
        ambiguous = set()
        aps_here = [ap for ap in dev_aps if ap.layer == lname]
        for i, bb in enumerate(boxes):
            grown = bb.inflate(tol)
            for ap in aps_here:
                if grown.contains_point(ap.x, ap.y):
                    r = find(i)
                    if r in comp_net and comp_net[r] != ap.net:
                        ambiguous.add(r)  # two nets on one piece of metal
                    comp_net.setdefault(r, ap.net)

        for i, bb in enumerate(boxes):
            r = find(i)
            net = None if r in ambiguous else comp_net.get(r)
            ctx.add_obstacle(Obstacle(layer=lname, bbox=bb, owner=dev_name, kind="device_geometry", net=net))
            n += 1
    return n


def _poly_area(xs, ys) -> float:
    n = len(xs)
    return abs(sum(xs[i] * ys[(i + 1) % n] - xs[(i + 1) % n] * ys[i] for i in range(n))) / 2.0


# ── floorplan ──────────────────────────────────────────────────────────


def _needs_nwell_gap(ctx, a: str, b: str, cfg) -> bool:
    """Do these two horizontally adjacent devices sit in DIFFERENT n-wells?

    Every gLayout PMOS brings its own n-well, so two PFETs side by side are
    two wells and the deck's NW.2 spacing applies between them. NMOS sit in
    the shared p-substrate and have no n-well to space.

    There is no exemption. Nothing in this flow merges n-wells, so two PFETs
    are always two islands and the gap always applies.
    """
    da, db = ctx.devices.get(a), ctx.devices.get(b)
    return bool(da and db and _has_nwell(da) and _has_nwell(db))


def _has_nwell(dev: Device) -> bool:
    """PFETs and vertical PNPs (whose base is an n-well) each bring a well."""
    return dev.kind == "pmos" or (dev.kind == "bjt" and (dev.model or "").lower().startswith("pnp"))


def _gap_between(ctx, a: str, b: str, cfg, base: float) -> float:
    """Edge-to-edge gap to leave between two adjacent devices."""
    if (getattr(cfg, "island_mates", None) or {}).get(a) == b:
        return 0.0  # their slots are the two halves of one island
    if _needs_nwell_gap(ctx, a, b, cfg):
        return max(base, cfg.nwell_spacing)
    return base


def _row_of(dev: Device) -> int:
    """PMOS on top, NMOS with a floating source in the middle, NMOS sitting
    on the rail at the bottom, passives below that."""
    if dev.kind == "pmos":
        return 0
    if dev.kind == "nmos":
        src = (dev.terminals.get("source") or "").lower()
        return 2 if src in ("vss", "gnd", "vgnd", "0") else 1
    if dev.kind == "bjt":
        return 4
    return 3


def _cluster_devices(ctx) -> List[List[str]]:
    """Matching groups stay together; everything else is a singleton (§57)."""
    clustered = set()
    clusters: List[List[str]] = []
    for g in ctx.matching_groups.values():
        members = [d for d in g.devices if d in ctx.devices and d not in clustered]
        if len(members) >= 2:
            clusters.append(members)
            clustered.update(members)
    for name in ctx.devices:
        if name not in clustered:
            clusters.append([name])
    return clusters


def _cluster_row(ctx, cluster: List[str]) -> int:
    return min(_row_of(ctx.devices[d]) for d in cluster)


def _symmetric_order(ctx, cluster: List[str]) -> List[str]:
    """Order a matched cluster so the axis falls in its middle (§21)."""
    if len(cluster) != 2:
        return sorted(cluster)
    return sorted(cluster)


def _hpwl_of_order(ctx, positions: Dict[str, Tuple[float, float]]) -> float:
    """Weighted HPWL over device centres — the wirelength term of the
    placement cost (§19/§20)."""
    total = 0.0
    for net_name, net in ctx.nets.items():
        pts = [positions[d] for d, _t in net.terminals if d in positions]
        if len(pts) < 2:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        total += ctx.net_weight(net_name) * ((max(xs) - min(xs)) + (max(ys) - min(ys)))
    return total


def plan_floorplan(
    ctx, sizes: Dict[str, Tuple[float, float]], cfg: PlacementConfig, symmetry=None
) -> Dict[str, Placement]:
    """Decide (x, y, orientation) for every device.

    ``orient`` hints are applied to whichever floorplan results.
    """
    return _apply_orient(cfg, _plan_floorplan(ctx, sizes, cfg, symmetry))


def _plan_floorplan(
    ctx, sizes: Dict[str, Tuple[float, float]], cfg: PlacementConfig, symmetry=None
) -> Dict[str, Placement]:
    """The floorplan itself (see :func:`plan_floorplan`).

    Rows are assigned by device role, clusters are kept intact, and cluster
    order inside a row is improved by swap moves against weighted HPWL so the
    placement is connectivity-aware rather than arbitrary.

    With a ``symmetry`` plan (see :mod:`mg.matching.symmetry`) and no hints,
    the circuit is laid out about a vertical axis instead; see
    :func:`_plan_symmetric`.
    """
    if (cfg.hints or {}).get("placement_style") == "compact":
        from mg.compact_placement import pack_cells

        return pack_cells(ctx, sizes, cfg)
    if symmetry and cfg.symmetric_floorplan and not _hints_take_floorplan(cfg.hints):
        return _plan_symmetric(ctx, sizes, cfg, symmetry)
    clusters = _cluster_devices(ctx)
    rows: Dict[int, List[List[str]]] = {}
    for cl in clusters:
        rows.setdefault(_cluster_row(ctx, cl), []).append(cl)

    def cluster_width(cl):
        members = _symmetric_order(ctx, cl)
        gaps = sum(
            _gap_between(ctx, members[i], members[i + 1], cfg, cfg.intra_cluster_gap)
            for i in range(len(members) - 1)
        )
        return sum(sizes[d][0] for d in cl) + gaps

    def layout(rows_map) -> Dict[str, Placement]:
        placements: Dict[str, Placement] = {}
        row_heights = {r: max(sizes[d][1] for cl in cls for d in cl) for r, cls in rows_map.items()}

        def row_width(cls):
            total = sum(cluster_width(cl) for cl in cls)
            for i in range(len(cls) - 1):
                a = _symmetric_order(ctx, cls[i])[-1]
                b = _symmetric_order(ctx, cls[i + 1])[0]
                total += _gap_between(ctx, a, b, cfg, cfg.channel_x)
            return total

        row_widths = {r: row_width(cls) for r, cls in rows_map.items()}

        y = 0.0
        for r in sorted(rows_map, reverse=True):  # row 0 (PMOS) ends up on top
            x = -row_widths[r] / 2.0
            for cl in rows_map[r]:
                members = _symmetric_order(ctx, cl)
                for i, d in enumerate(members):
                    w, h = sizes[d]
                    placements[d] = Placement(instance=d, x=x, y=y, orientation="R0", row=r)
                    x += w
                    if i + 1 < len(members):
                        x += _gap_between(ctx, d, members[i + 1], cfg, cfg.intra_cluster_gap)
                    else:
                        last_in_cluster = d
                # Between clusters the channel is usually wider than the well
                # rule, but a PMOS ending one cluster and a PMOS starting the
                # next are still two neighbouring wells.
                nxt = (
                    rows_map[r][rows_map[r].index(cl) + 1]
                    if rows_map[r].index(cl) + 1 < len(rows_map[r])
                    else None
                )
                if nxt:
                    first_of_next = _symmetric_order(ctx, nxt)[0]
                    x += _gap_between(ctx, last_in_cluster, first_of_next, cfg, cfg.channel_x)
            y += row_heights[r] + cfg.channel_y
        return placements

    if _hints_take_floorplan(cfg.hints):
        return _plan_with_hints(ctx, sizes, cfg)

    # connectivity-aware ordering: greedy swaps inside each row (§19)
    best = layout(rows)
    best_cost = _hpwl_of_order(
        ctx, {d: (p.x + sizes[d][0] / 2.0, p.y + sizes[d][1] / 2.0) for d, p in best.items()}
    )
    improved = True
    passes = 0
    while improved and passes < cfg.refine_passes:
        improved = False
        passes += 1
        for r, cls in rows.items():
            for i in range(len(cls)):
                for j in range(i + 1, len(cls)):
                    cls[i], cls[j] = cls[j], cls[i]
                    cand = layout(rows)
                    cost = _hpwl_of_order(
                        ctx, {d: (p.x + sizes[d][0] / 2.0, p.y + sizes[d][1] / 2.0) for d, p in cand.items()}
                    )
                    if cost < best_cost - 1e-9:
                        best, best_cost = cand, cost
                        improved = True
                    else:
                        cls[i], cls[j] = cls[j], cls[i]
    cfg.log(2, f"  [PLACEMENT] floorplan refined in {passes} passes, weighted HPWL={best_cost:.2f}")
    ctx.metrics["placement_weighted_hpwl"] = round(best_cost, 3)
    ctx.metrics["floorplan"] = "rows"
    if getattr(cfg, "stage_tiling", True):
        best = _tile_stages(ctx, best, sizes, cfg)
    return best


def _tile_stages(ctx, placements: Dict[str, Placement], sizes, cfg) -> Dict[str, Placement]:
    """Give every stage of a repetition group the same tile at one pitch.

    A tile is a column: the stage's devices keep their role rows, each row's
    devices are centred on the column axis in the same order in every stage,
    and columns follow the signal chain at a uniform pitch. Devices outside
    the groups keep their row, order and spacing, to the right of the tiles.
    """
    from dataclasses import replace
    from mg.matching.repetition import from_context

    clustered = {d for g in ctx.matching_groups.values() if len(g.devices) >= 2 for d in g.devices}
    mates = getattr(cfg, "island_mates", None) or {}
    groups = [
        g["stages"]
        for g in from_context(ctx)
        if not any(
            d in clustered or d in mates or d not in placements for stage in g["stages"] for d in stage
        )
    ]
    if not groups:
        return placements

    def snap(v):
        return round(round(v / 0.005) * 0.005, 6)

    out = dict(placements)
    report, cursor = [], None
    for stages in groups:
        rows = sorted({placements[d].row for d in stages[0]})
        members = [{r: [d for d in stage if placements[d].row == r] for r in rows} for stage in stages]
        if any(
            [placements[d].row for d in stage] != [placements[d].row for d in stages[0]] for stage in stages
        ):
            continue  # same cell must use the same rows

        def width(names):
            return sum(sizes[d][0] for d in names) + sum(
                _gap_between(ctx, a, b, cfg, cfg.intra_cluster_gap) for a, b in zip(names, names[1:])
            )

        tile = max(width(m[r]) for m in members for r in rows)
        gap = max(
            _gap_between(ctx, a[r][-1], b[r][0], cfg, cfg.channel_x)
            for a, b in zip(members, members[1:])
            for r in rows
        )
        pitch = tile + gap
        per_row = int(getattr(cfg, "stage_tiles_per_row", 0) or 0)
        cols = min(len(stages), per_row) if per_row > 0 else len(stages)
        folds = -(-len(stages) // cols)
        span = pitch * (cols - 1) + tile
        left = -span / 2.0 if cursor is None else cursor
        band = 0.0
        if folds > 1:
            first = [d for d in stages[0]]
            band = (
                max(placements[d].y + sizes[d][1] for d in first) - min(placements[d].y for d in first)
            ) + cfg.channel_y
        for k, m in enumerate(members):
            fold, col = divmod(k, cols)
            if fold % 2 and folds > 1:
                col = cols - 1 - col  # serpentine: odd folds run right to left
            axis = left + tile / 2.0 + col * pitch
            for r in rows:
                x = axis - width(m[r]) / 2.0
                for a, b in zip(m[r], m[r][1:] + [None]):
                    kw = {"x": snap(x)}
                    if fold:
                        kw["y"] = snap(placements[a].y - fold * band)
                    out[a] = replace(placements[a], **kw)
                    x += sizes[a][0] + (_gap_between(ctx, a, b, cfg, cfg.intra_cluster_gap) if b else 0.0)
        cursor = left + span + max(cfg.channel_x, cfg.nwell_spacing)
        entry = {
            "stages": [list(s) for s in stages],
            "tile_width_um": round(tile, 3),
            "pitch_um": round(pitch, 3),
        }
        if folds > 1:
            entry.update(tiles_per_row=cols, folds=folds)
        report.append(entry)
    if not report:
        return placements
    tiled = {d for g in report for s in g["stages"] for d in s}
    by_row: Dict[int, List[str]] = {}
    for d, p in placements.items():
        if d not in tiled:
            by_row.setdefault(p.row, []).append(d)
    for names in by_row.values():
        shift = cursor - min(placements[d].x for d in names)
        for d in names:
            out[d] = replace(placements[d], x=snap(placements[d].x + shift))
    ctx.metrics["repeated_stages"] = report
    ctx.metrics["floorplan"] = "rows+stage-tiles"
    cfg.log(
        1,
        "  [PLACEMENT] "
        + "; ".join(f"{len(g['stages'])} identical stages tiled at {g['pitch_um']}um pitch" for g in report),
    )
    return out


# ── symmetric floorplan ────────────────────────────────────────────────


class _SubRow:
    """One horizontal band of the symmetric floorplan.

    ``center``  devices both half-circuits share; centred on the axis
    ``pairs``   mirror-image pairs, innermost first: left member at -x,
                right member at +x
    ``left`` / ``right``  clusters with no mirror image, innermost first
    ``plain``   clusters of a band that has nothing symmetric in it; laid
                out as a centred run, exactly as the row floorplan does
    """

    __slots__ = ("type_row", "center", "pairs", "left", "right", "plain")

    def __init__(self, type_row: int):
        self.type_row = type_row
        self.center: List[str] = []
        self.pairs: list = []
        self.left: List[List[str]] = []
        self.right: List[List[str]] = []
        self.plain: List[List[str]] = []

    @property
    def symmetric(self) -> bool:
        return bool(self.center or self.pairs)

    def copy(self) -> "_SubRow":
        """Same devices, separate lists: clusters can move without touching the original."""
        new = _SubRow(self.type_row)
        for name in ("center", "pairs", "left", "right", "plain"):
            setattr(new, name, list(getattr(self, name)))
        return new

    def describe(self) -> str:
        left = [d for cl in reversed(self.left) for d in cl]
        left += [p.left for p in reversed(self.pairs)]
        right = [p.right for p in self.pairs] + [d for cl in self.right for d in cl]
        plain = [d for cl in self.plain for d in cl]
        if not self.symmetric:
            return " ".join(plain)
        mid = f"[{' '.join(self.center)}]" if self.center else "|"
        return " ".join(left + [mid] + right)


def _subrow_x(ctx, sr: "_SubRow", sizes, cfg) -> Dict[str, float]:
    """Slot x (lower-left) of every device in one band; the axis is x = 0."""
    xs: Dict[str, float] = {}

    def gap(a, b, base):
        return _gap_between(ctx, a, b, cfg, base)

    if not sr.symmetric:
        seq = []  # (device, gap before it)
        prev = None
        for cl in sr.plain:
            for i, d in enumerate(_symmetric_order(ctx, cl)):
                base = cfg.intra_cluster_gap if i else cfg.channel_x
                seq.append((d, gap(prev, d, base) if prev else 0.0))
                prev = d
        total = sum(sizes[d][0] + g for d, g in seq)
        x = -total / 2.0
        for d, g in seq:
            x += g
            xs[d] = x
            x += sizes[d][0]
        return xs

    left_dev = right_dev = None
    left_edge = right_edge = 0.0
    if sr.center:
        gaps = [gap(sr.center[i], sr.center[i + 1], cfg.intra_cluster_gap) for i in range(len(sr.center) - 1)]
        total = sum(sizes[d][0] for d in sr.center) + sum(gaps)
        x = -total / 2.0
        for i, d in enumerate(sr.center):
            xs[d] = x
            x += sizes[d][0] + (gaps[i] if i < len(gaps) else 0.0)
        left_edge, right_edge = -total / 2.0, total / 2.0
        left_dev, right_dev = sr.center[0], sr.center[-1]

    for p in sr.pairs:
        wl, wr = sizes[p.left][0], sizes[p.right][0]
        if left_dev is None:
            # the innermost pair straddles the axis, as close as rules allow
            g = gap(p.left, p.right, cfg.intra_cluster_gap) / 2.0
        else:
            # the same gap on both sides, or the pair is not mirror-symmetric
            g = max(gap(p.left, left_dev, cfg.channel_x), gap(right_dev, p.right, cfg.channel_x))
        xs[p.right] = right_edge + g
        xs[p.left] = left_edge - g - wl
        right_edge += g + wr
        left_edge -= g + wl
        left_dev, right_dev = p.left, p.right

    for cl in sr.right:
        for i, d in enumerate(_symmetric_order(ctx, cl)):
            g = gap(right_dev, d, cfg.intra_cluster_gap if i else cfg.channel_x)
            xs[d] = right_edge + g
            right_edge += g + sizes[d][0]
            right_dev = d
    for cl in sr.left:
        for i, d in enumerate(reversed(_symmetric_order(ctx, cl))):
            g = gap(d, left_dev, cfg.intra_cluster_gap if i else cfg.channel_x)
            xs[d] = left_edge - g - sizes[d][0]
            left_edge -= g + sizes[d][0]
            left_dev = d
    return xs


def _row_x(ctx, row: List["_SubRow"], sizes, cfg) -> Tuple[Dict[str, float], List[float]]:
    """Slot x of every device in one row, and the axis of each of its bands.

    A single band keeps its axis at x = 0. Several bands stand side by side,
    each about its own axis, and the row as a whole is centred on x = 0.
    """
    runs = [_subrow_x(ctx, sr, sizes, cfg) for sr in row]
    if len(runs) == 1:
        return runs[0], [0.0]
    grid = ctx.rules.manufacturing_grid() if getattr(ctx, "rules", None) else 0.005

    def up(v):  # whole grid steps, so that a pair stays exactly symmetric
        return math.ceil(v / grid - 1e-6) * grid

    axes, edge, last = [], 0.0, None
    for xs in runs:
        first = min(xs, key=xs.get)
        gap = _gap_between(ctx, last, first, cfg, cfg.channel_x) if last else 0.0
        axes.append(up(edge + gap - xs[first]))
        last = max(xs, key=xs.get)
        edge = axes[-1] + xs[last] + sizes[last][0]
    shift = up(-edge / 2.0)
    axes = [round(axis + shift, 6) for axis in axes]
    return {d: x + axis for xs, axis in zip(runs, axes) for d, x in xs.items()}, axes


def _layout_rows(ctx, sizes, cfg, rows: List[List["_SubRow"]]):
    """Stack the rows (top to bottom); returns the placements and the axis of every pair."""
    placements: Dict[str, Placement] = {}
    axes: Dict[str, float] = {}
    placed = [(row, *_row_x(ctx, row, sizes, cfg)) for row in rows]
    placed = [(row, xs, row_axes) for row, xs, row_axes in placed if xs]
    y = 0.0
    for idx in range(len(placed) - 1, -1, -1):
        row, xs, row_axes = placed[idx]
        for d, x in xs.items():
            placements[d] = Placement(instance=d, x=x, y=y, orientation="R0", row=idx)
        for sr, axis in zip(row, row_axes):
            axes.update({f"{p.left}/{p.right}": axis for p in sr.pairs})
        y += max(sizes[d][1] for d in xs) + cfg.channel_y
    return placements, axes


def _plan_symmetric(
    ctx, sizes: Dict[str, Tuple[float, float]], cfg: PlacementConfig, plan
) -> Dict[str, Placement]:
    """Lay the circuit out about one vertical axis, the way it is drawn.

    * Every matching-critical pair (differential pair, cross-coupled pair,
      1:1 mirror) gets a band of its own with its two devices adjacent
      across the axis. Nesting two critical pairs in one band would put the
      outer pair a whole device apart, which costs exactly the matching the
      pair exists for.
    * A pair that is symmetric but not matching-critical (precharge and
      reset switches) flanks the band it is wired to, mirrored about the
      axis.
    * A device both halves share (a tail source) is centred on the axis, in
      a band of its own next to the supply it sits on.
    * Everything else keeps its cluster and goes to whichever flank costs
      the least wire.

    These rows are the first candidate of :mod:`mg.row_packing`, which may
    merge rows of one device type when the outline would be too tall.

    Device orientation is left alone on purpose: matched devices keep the
    same orientation, so current flows the same way in both — mirroring one
    of them would trade that for nothing.
    """
    import itertools
    from mg import row_packing

    devs = ctx.devices
    rows: Dict[int, List[_SubRow]] = {}

    def trow(names) -> int:
        return min(_row_of(devs[d]) for d in names)

    def flat() -> List[_SubRow]:
        return [sr for r in sorted(rows) for sr in rows[r]]

    def cost() -> float:
        pl, _axes = _layout_rows(ctx, sizes, cfg, [[sr] for sr in flat()])
        return _hpwl_of_order(
            ctx, {d: (p.x + sizes[d][0] / 2.0, p.y + sizes[d][1] / 2.0) for d, p in pl.items()}
        )

    pairs = [p for p in plan.pairs if p.left in sizes and p.right in sizes]

    # 1. critical pairs: one band each, most critical first
    for p in sorted((p for p in pairs if p.priority <= 2), key=lambda p: p.priority):
        sr = _SubRow(trow(p))
        sr.pairs.append(p)
        rows.setdefault(sr.type_row, []).append(sr)

    # 2. symmetric-but-not-critical pairs flank the band they are wired to
    for p in (p for p in pairs if p.priority > 2):
        r = trow(p)
        cands = [sr for sr in rows.get(r, []) if sr.symmetric]
        if not cands:
            sr = _SubRow(r)
            sr.pairs.append(p)
            rows.setdefault(r, []).append(sr)
            continue
        best = None
        for sr in cands:
            sr.pairs.append(p)
            c = cost()
            sr.pairs.pop()
            if best is None or c < best[0] - 1e-9:
                best = (c, sr)
        best[1].pairs.append(p)

    # 3. shared devices on the axis, toward their own supply
    axis = [d for d in plan.on_axis if d in sizes]
    for d in axis:
        r = trow([d])
        band = rows.setdefault(r, [])
        target = next((sr for sr in band if sr.center and not sr.pairs), None)
        if target is None:
            target = _SubRow(r)
            if devs[d].kind == "pmos":
                band.insert(0, target)  # above its pair, next to VDD
            else:
                band.append(target)  # below its pair, next to VSS
        target.center.append(d)

    # 4. everything else, most heavily wired first, on the cheaper flank
    placed = {d for p in pairs for d in p} | set(axis)
    free = []
    for cl in _cluster_devices(ctx):
        rest = [d for d in cl if d not in placed and d in sizes]
        if rest:
            free.append(rest)

    def wiring(cl) -> float:
        nets = {n for d in cl for n in devs[d].terminals.values()}
        return sum(ctx.net_weight(n) for n in nets if not ctx.is_power_or_ground(n))

    for cl in sorted(free, key=lambda cl: (-wiring(cl), cl)):
        r = trow(cl)
        band = rows.setdefault(r, [])
        if not band:
            band.append(_SubRow(r))
        best = None
        for sr in band:
            for side in ("left", "right") if sr.symmetric else ("plain",):
                getattr(sr, side).append(cl)
                c = cost()
                getattr(sr, side).pop()
                if best is None or c < best[0] - 1e-9:
                    best = (c, sr, side)
        getattr(best[1], best[2]).append(cl)

    # 5. vertical order of the bands inside each device-type row
    keys = sorted(rows)
    n_orders = 1
    for r in keys:
        n_orders *= math.factorial(len(rows[r]))
    if 1 < n_orders <= 720:
        original = {r: list(rows[r]) for r in keys}
        best_cost, best_order = cost(), original
        for combo in itertools.product(*(itertools.permutations(original[r]) for r in keys)):
            for r, perm in zip(keys, combo):
                rows[r] = list(perm)
            c = cost()
            if c < best_cost - 1e-9:
                best_cost, best_order = c, {r: list(rows[r]) for r in keys}
        for r in keys:
            rows[r] = best_order[r]

    # 6. order of the clusters that have no mirror image (as the row
    #    floorplan does for a whole row)
    best_cost = cost()
    improved, passes = True, 0
    while improved and passes < cfg.refine_passes:
        improved, passes = False, passes + 1
        for sr in flat():
            for seq in (sr.plain, sr.left, sr.right):
                for i in range(len(seq)):
                    for j in range(i + 1, len(seq)):
                        seq[i], seq[j] = seq[j], seq[i]
                        c = cost()
                        if c < best_cost - 1e-9:
                            best_cost, improved = c, True
                        else:
                            seq[i], seq[j] = seq[j], seq[i]

    order = [[sr] for sr in flat() if _subrow_x(ctx, sr, sizes, cfg)]
    ctx.metrics.pop("row_packing", None)
    ctx.metrics.pop("symmetry_local_axes", None)
    if row_packing.enabled(cfg):
        order = row_packing.choose(ctx, sizes, cfg, plan, order)
    compensation = None
    if getattr(cfg, "local_compensation", False) and not cfg.hints and not row_packing.replaced(ctx):
        compensation = row_packing.local_compensation(ctx, order, plan)
    placements, axes = _layout_rows(ctx, sizes, cfg, order)
    if compensation:
        import dataclasses

        name, orientation = compensation
        placements[name] = dataclasses.replace(placements[name], orientation=orientation)
        ctx.metrics["local_compensation"] = dict(resistor=name, orientation=orientation)
    if row_packing.replaced(ctx):
        axes.update(row_packing.shared_axes(ctx, plan, axes))
        ctx.metrics["symmetry_local_axes"] = axes
        best_cost = _hpwl_of_order(
            ctx, {d: (p.x + sizes[d][0] / 2.0, p.y + sizes[d][1] / 2.0) for d, p in placements.items()}
        )
    bands = [row_packing.describe(row) for row in order]
    for line in bands:
        cfg.log(1, f"  [PLACEMENT] band: {line}")
    cfg.log(2, f"  [PLACEMENT] symmetric floorplan, weighted HPWL={best_cost:.2f}")
    ctx.metrics["placement_weighted_hpwl"] = round(best_cost, 3)
    ctx.metrics["floorplan"] = "symmetric"
    ctx.metrics["floorplan_bands"] = bands
    return placements


# ── placement hints (the agent's hands) ────────────────────────────────

HINT_KEYS = (
    "placement_style",
    "rows",
    "order",
    "groups",
    "array",
    "fixed",
    "wrap",
    "orient",
    "symmetry",
    "guard",
    "align",
    "row_pattern",
    "nets",
    "power",
    "interactive",
)

#: Hint keys that decide where devices go. While any of them is present the
#: agent has taken the floorplan over, so the automatic symmetric floorplan,
#: matched arrays and shared islands stay off — exactly as for every hint
#: file written before the other keys existed.
FLOORPLAN_HINT_KEYS = (
    "rows",
    "order",
    "groups",
    "array",
    "fixed",
    "wrap",
    "align",
    "row_pattern",
    "placement_style",
)

#: Top-level sections reserved for the routing stage; placement accepts them
#: and passes them through untouched.
RESERVED_HINT_KEYS = ("nets", "power")

ORIENTATIONS = ("R0", "R90", "R180", "R270", "MX", "MY")

#: Sizing and connectivity belong to the netlist; a hint may not restate them.
SPEC_OVERRIDE_KEYS = frozenset(
    {"w", "l", "nf", "m", "mult", "model", "nets", "net", "terminals", "width_um", "length_um"}
)

#: hint sections whose own keys are device names (never scanned as spec keys)
_DEVICE_KEYED = ("rows", "fixed", "orient", "order", "wrap")


def _hints_take_floorplan(h) -> bool:
    """Do these hints decide the floorplan (so automatic features stay off)?"""
    return bool(h) and any(k in h for k in FLOORPLAN_HINT_KEYS)


def _scan_spec_override(obj, path: str, device_keyed: bool = False) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            where = f"{path}.{k}" if path else str(k)
            if not device_keyed and str(k).lower() in SPEC_OVERRIDE_KEYS:
                raise HintError(
                    "HINT_SPEC_OVERRIDE",
                    f"sizing and connectivity come from the netlist; remove '{k}' at {where}",
                    where,
                )
            _scan_spec_override(v, where, device_keyed=False)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _scan_spec_override(v, f"{path}[{i}]")


def _need(cond: bool, code: str, msg: str, ref: str) -> None:
    if not cond:
        raise HintError(code, msg, ref)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _str_list(v, code: str, what: str, ref: str, min_len: int = 1) -> List[str]:
    _need(
        isinstance(v, (list, tuple)) and len(v) >= min_len and all(isinstance(x, str) and x for x in v),
        code,
        f"{what} must be a list of at least {min_len} device name(s)",
        ref,
    )
    return list(v)


def _validate_hints(h: dict) -> Dict[int, int]:
    """Check the hint file's structure; return ``wrap`` as {row: n}.

    Structure only — no netlist is needed. Whether the named devices exist,
    are compatible and so on is checked by :func:`_validate_hint_devices`.
    """
    if not isinstance(h, dict):
        raise HintError("HINT_INVALID", "placement hints must be a JSON object", "")
    if "placement_style" in h and (
        h["placement_style"] != "compact" or set(h) - {"placement_style", "nets", "power"}
    ):
        raise HintError(
            "HINT_INVALID", "Compact placement accepts routing and power intent only", "placement_style"
        )
    for k, v in h.items():
        if k in RESERVED_HINT_KEYS:
            continue
        if str(k).lower() in SPEC_OVERRIDE_KEYS:
            raise HintError(
                "HINT_SPEC_OVERRIDE",
                f"sizing and connectivity come from the netlist; remove '{k}' at {k}",
                str(k),
            )
        if k in _DEVICE_KEYED and isinstance(v, dict):
            for dk, dv in v.items():
                _scan_spec_override(dv, f"{k}.{dk}")
        else:
            _scan_spec_override(v, str(k))
    unknown = sorted(str(k) for k in h if k not in HINT_KEYS)
    if unknown:
        raise HintError(
            "HINT_INVALID",
            f"unknown placement hint key(s) {unknown}; allowed keys are {list(HINT_KEYS)}",
            unknown[0],
        )
    wrap = h.get("wrap") or {}
    if not isinstance(wrap, dict):
        raise HintError(
            "HINT_INVALID", "placement hint 'wrap' must be an object {row: sub-row count}", "wrap"
        )
    out: Dict[int, int] = {}
    for r, n in wrap.items():
        try:
            row = int(r)
        except (TypeError, ValueError):
            raise HintError(
                "HINT_INVALID", f"placement hint 'wrap' key {r!r} is not a row number", f"wrap.{r}"
            ) from None
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise HintError(
                "HINT_INVALID",
                f"placement hint 'wrap' value for row {r!r} must be an integer >= 1, got {n!r}",
                f"wrap.{r}",
            )
        out[row] = n
    _validate_new_hint_shapes(h)
    return out


def _validate_new_hint_shapes(h: dict) -> None:
    orient = h.get("orient")
    if orient is not None:
        _need(
            isinstance(orient, dict),
            "HINT_INVALID",
            "'orient' must be an object {device: R0|R90|R180|R270|MX|MY}",
            "orient",
        )
        for d, o in orient.items():
            _need(
                o in ORIENTATIONS,
                "HINT_INVALID",
                f"orientation {o!r} for {d} is not one of {list(ORIENTATIONS)}",
                f"orient.{d}",
            )

    sym = h.get("symmetry")
    if sym is not None:
        _need(
            isinstance(sym, dict),
            "HINT_SYMMETRY_INVALID",
            "'symmetry' must be an object {axis, pairs, self}",
            "symmetry",
        )
        extra = sorted(set(sym) - {"axis", "pairs", "self"})
        _need(
            not extra,
            "HINT_SYMMETRY_INVALID",
            f"unknown symmetry key(s) {extra}; allowed: axis, pairs, self",
            f"symmetry.{extra[0] if extra else ''}",
        )
        axis = sym.get("axis", "y")
        _need(
            axis in ("x", "y"),
            "HINT_SYMMETRY_INVALID",
            f"axis must be 'x' or 'y', got {axis!r}",
            "symmetry.axis",
        )
        _need(
            axis == "y",
            "HINT_SYMMETRY_INVALID",
            "axis 'x' (horizontal mirror axis) is not implemented: the "
            "symmetric floorplan mirrors about a vertical axis; use 'y'",
            "symmetry.axis",
        )
        pairs = sym.get("pairs", [])
        _need(
            isinstance(pairs, list),
            "HINT_SYMMETRY_INVALID",
            "'pairs' must be a list of [A, B] device pairs",
            "symmetry.pairs",
        )
        for i, pr in enumerate(pairs):
            _need(
                isinstance(pr, (list, tuple))
                and len(pr) == 2
                and all(isinstance(x, str) and x for x in pr)
                and pr[0] != pr[1],
                "HINT_SYMMETRY_INVALID",
                f"pair {pr!r} must be two different device names",
                f"symmetry.pairs[{i}]",
            )
        selfs = sym.get("self", [])
        _need(
            isinstance(selfs, list) and all(isinstance(x, str) and x for x in selfs),
            "HINT_SYMMETRY_INVALID",
            "'self' must be a list of device names",
            "symmetry.self",
        )

    guard = h.get("guard")
    if guard is not None:
        _need(
            isinstance(guard, list),
            "HINT_INVALID",
            "'guard' must be a list of {devices, kind, margin?, width?}",
            "guard",
        )
        for i, g in enumerate(guard):
            ref = f"guard[{i}]"
            _need(isinstance(g, dict), "HINT_INVALID", f"{ref} must be an object", ref)
            extra = sorted(set(g) - {"devices", "kind", "margin", "width"})
            _need(
                not extra,
                "HINT_INVALID",
                f"unknown guard key(s) {extra}; allowed: devices, kind, margin, width",
                f"{ref}.{extra[0] if extra else ''}",
            )
            _str_list(g.get("devices"), "HINT_INVALID", f"{ref}.devices", f"{ref}.devices")
            _need(
                g.get("kind") in ("nfet", "pfet"),
                "HINT_INVALID",
                f"{ref}.kind must be 'nfet' or 'pfet', got {g.get('kind')!r}",
                f"{ref}.kind",
            )
            for key in ("margin", "width"):
                if key in g:
                    _need(
                        _is_num(g[key]) and g[key] > 0,
                        "HINT_INVALID",
                        f"{ref}.{key} must be a positive number (um)",
                        f"{ref}.{key}",
                    )

    align = h.get("align")
    if align is not None:
        _need(
            isinstance(align, list),
            "HINT_INVALID",
            "'align' must be a list of {devices|group, ref, side, gap?, align?}",
            "align",
        )
        for i, a in enumerate(align):
            ref = f"align[{i}]"
            _need(isinstance(a, dict), "HINT_INVALID", f"{ref} must be an object", ref)
            extra = sorted(set(a) - {"devices", "group", "ref", "side", "gap", "align"})
            _need(
                not extra,
                "HINT_INVALID",
                f"unknown align key(s) {extra}; allowed: devices, group, ref, side, gap, align",
                f"{ref}.{extra[0] if extra else ''}",
            )
            _need(
                ("devices" in a) != ("group" in a),
                "HINT_INVALID",
                f"{ref} needs exactly one of 'devices' or 'group'",
                ref,
            )
            if "devices" in a:
                _str_list(a["devices"], "HINT_INVALID", f"{ref}.devices", f"{ref}.devices")
            else:
                _need(
                    isinstance(a["group"], str) and a["group"],
                    "HINT_INVALID",
                    f"{ref}.group must be a group name",
                    f"{ref}.group",
                )
            _need(
                isinstance(a.get("ref"), str) and a["ref"],
                "HINT_INVALID",
                f"{ref}.ref must be a device or group name",
                f"{ref}.ref",
            )
            _need(
                a.get("side") in ("left", "right", "above", "below"),
                "HINT_INVALID",
                f"{ref}.side must be left|right|above|below, got {a.get('side')!r}",
                f"{ref}.side",
            )
            _need(
                a.get("align", "min") in ("min", "center", "max"),
                "HINT_INVALID",
                f"{ref}.align must be min|center|max, got {a.get('align')!r}",
                f"{ref}.align",
            )
            if "gap" in a:
                _need(
                    _is_num(a["gap"]) and a["gap"] >= 0,
                    "HINT_INVALID",
                    f"{ref}.gap must be a number >= 0 (um)",
                    f"{ref}.gap",
                )

    rp = h.get("row_pattern")
    if rp is not None:
        _need(
            isinstance(rp, list),
            "HINT_PATTERN_INVALID",
            "'row_pattern' must be a list of {row, pattern, dummies?}",
            "row_pattern",
        )
        for i, e in enumerate(rp):
            ref = f"row_pattern[{i}]"
            _need(isinstance(e, dict), "HINT_PATTERN_INVALID", f"{ref} must be an object", ref)
            extra = sorted(set(e) - {"row", "pattern", "dummies"})
            _need(
                not extra,
                "HINT_PATTERN_INVALID",
                f"unknown row_pattern key(s) {extra}; allowed: row, pattern, dummies",
                f"{ref}.{extra[0] if extra else ''}",
            )
            _need(
                isinstance(e.get("row"), int) and not isinstance(e.get("row"), bool),
                "HINT_PATTERN_INVALID",
                f"{ref}.row must be an integer",
                f"{ref}.row",
            )
            _str_list(e.get("pattern"), "HINT_PATTERN_INVALID", f"{ref}.pattern", f"{ref}.pattern", min_len=2)
            _need(
                isinstance(e.get("dummies", False), bool),
                "HINT_PATTERN_INVALID",
                f"{ref}.dummies must be true or false",
                f"{ref}.dummies",
            )


def _hint_devices(h: dict) -> List[str]:
    """Device names the legacy (floorplan) keys mention."""
    names = list((h.get("rows") or {}).keys()) + list((h.get("fixed") or {}).keys())
    for seq in (h.get("order") or {}).values():
        names += list(seq)
    for g in (h.get("groups") or []) + (h.get("array") or []):
        names += list(g.get("devices", []))
    return names


def _hint_blocks(h: dict) -> Dict[str, List[str]]:
    """Named device sets a hint can refer to: the ``groups`` entries."""
    out: Dict[str, List[str]] = {}
    for i, g in enumerate(h.get("groups") or []):
        out[g.get("name") or f"hint_{i + 1}"] = list(g.get("devices", []))
    return out


def _pattern_pair(e: dict) -> List[str]:
    """The two devices of a row_pattern entry, in the order their slots are
    laid out (the same sorted order the automatic arrays use)."""
    return sorted(set(e["pattern"]))


def _declared_symmetry(h: dict):
    """``(pairs, self_devices)`` of the ``symmetry`` hint, or None."""
    sym = h.get("symmetry")
    if not sym:
        return None
    pairs = [(a, b) for a, b in sym.get("pairs", [])]
    selfs = list(sym.get("self", []))
    return (pairs, selfs) if (pairs or selfs) else None


_KIND_OF_FET = {"nfet": "nmos", "pfet": "pmos"}


def _validate_hint_devices(ctx, h: dict) -> None:
    """Check every hint against the netlist's devices."""
    devs = ctx.devices
    unknown = sorted({d for d in _hint_devices(h) if d not in devs})
    if unknown:
        raise HintError(
            "HINT_UNKNOWN_DEVICE",
            f"placement hints name unknown device(s) {unknown}; devices are {sorted(devs)}",
            "",
        )

    def exist(names, code, ref):
        bad = sorted({d for d in names if d not in devs})
        _need(not bad, code, f"unknown device(s) {bad}; devices are {sorted(devs)}", ref)

    for d in h.get("orient") or {}:
        exist([d], "HINT_INVALID", f"orient.{d}")
        if h["orient"][d] in ("R90", "R270") and devs[d].kind != "res":
            raise HintError("HINT_INVALID", f"{d}: {h['orient'][d]} requires a resistor", f"orient.{d}")

    sym = h.get("symmetry") or {}
    seen: Dict[str, str] = {}
    for i, (a, b) in enumerate(sym.get("pairs", [])):
        ref = f"symmetry.pairs[{i}]"
        exist([a, b], "HINT_SYMMETRY_INVALID", ref)
        for d in (a, b):
            _need(
                d not in seen,
                "HINT_SYMMETRY_INVALID",
                f"{d} is in two symmetry entries ({seen.get(d)} and {ref})",
                ref,
            )
            seen[d] = ref
        da, db = devs[a], devs[b]
        _need(
            da.kind == db.kind and (da.model or "").lower() == (db.model or "").lower(),
            "HINT_SYMMETRY_INVALID",
            f"{a} ({da.kind}, {da.model}) and {b} ({db.kind}, {db.model}) are not the "
            f"same kind of device and cannot be mirror images",
            ref,
        )
    for i, d in enumerate(sym.get("self", [])):
        ref = f"symmetry.self[{i}]"
        exist([d], "HINT_SYMMETRY_INVALID", ref)
        _need(
            d not in seen,
            "HINT_SYMMETRY_INVALID",
            f"{d} is in two symmetry entries ({seen.get(d)} and {ref})",
            ref,
        )
        seen[d] = ref

    guarded: Dict[str, int] = {}
    for i, g in enumerate(h.get("guard") or []):
        ref = f"guard[{i}]"
        exist(g["devices"], "HINT_INVALID", f"{ref}.devices")
        for d in g["devices"]:
            _need(
                d not in guarded,
                "HINT_INVALID",
                f"{d} is already in guard[{guarded.get(d)}]",
                f"{ref}.devices",
            )
            guarded[d] = i
        want = _KIND_OF_FET[g["kind"]]
        wrong = sorted(d for d in g["devices"] if devs[d].kind != want)
        _need(
            not wrong,
            "HINT_GUARD_KIND",
            f"guard kind is {g['kind']} but {wrong} are not {want} devices",
            f"{ref}.kind",
        )
        bulks = {d: devs[d].terminals.get("body") for d in g["devices"]}
        _need(
            len(set(bulks.values())) == 1 and None not in bulks.values(),
            "HINT_GUARD_BULK",
            f"one guard ring is one well tied to one net, but the devices have bulk "
            f"nets {bulks}; guard devices with the same bulk net separately",
            f"{ref}.devices",
        )

    blocks = _hint_blocks(h)
    names = set(devs) | set(blocks)
    for i, a in enumerate(h.get("align") or []):
        ref = f"align[{i}]"
        if "devices" in a:
            exist(a["devices"], "HINT_INVALID", f"{ref}.devices")
        else:
            _need(
                a["group"] in blocks,
                "HINT_INVALID",
                f"unknown group {a['group']!r}; groups are {sorted(blocks)}",
                f"{ref}.group",
            )
        _need(
            a["ref"] in names,
            "HINT_INVALID",
            f"unknown reference {a['ref']!r}; devices or groups only",
            f"{ref}.ref",
        )
    if h.get("align"):
        _align_order(devs, h)  # raises HINT_ALIGN_CONFLICT

    rp_devs: Dict[str, int] = {}
    for i, e in enumerate(h.get("row_pattern") or []):
        ref = f"row_pattern[{i}]"
        pat = e["pattern"]
        exist(pat, "HINT_PATTERN_INVALID", f"{ref}.pattern")
        members = _pattern_pair(e)
        _need(
            len(members) == 2,
            "HINT_PATTERN_INVALID",
            f"row_pattern draws exactly two devices as one interleaved row (limit of "
            f"the matched-array builder), but the pattern names {len(members)}: "
            f"{members}",
            f"{ref}.pattern",
        )
        for d in members:
            _need(
                d not in rp_devs,
                "HINT_PATTERN_INVALID",
                f"{d} is already in row_pattern[{rp_devs.get(d)}]",
                f"{ref}.pattern",
            )
            rp_devs[d] = i
            _need(
                d not in (h.get("fixed") or {}),
                "HINT_PATTERN_INVALID",
                f"{d} is in a row_pattern and in 'fixed'; a fixed slot would tear the row apart",
                f"{ref}.pattern",
            )
            r = (h.get("rows") or {}).get(d)
            _need(
                r is None or int(r) == int(e["row"]),
                "HINT_PATTERN_INVALID",
                f"{d} is on row {r} in 'rows' but row_pattern puts it on row {e['row']}",
                f"{ref}.row",
            )
            _need(
                not any(d in (a.get("devices") or []) for a in (h.get("array") or [])),
                "HINT_PATTERN_INVALID",
                f"{d} is in a row_pattern and in an 'array'",
                f"{ref}.pattern",
            )
        a, b = members
        why = array_ineligible(devs[a], devs[b], 10**9, check_pattern=False)
        _need(
            why is None,
            "HINT_PATTERN_INVALID",
            f"{a} and {b} cannot share one interleaved row: {why}",
            f"{ref}.pattern",
        )
        for d in members:
            have = devs[d].fingers * devs[d].multipliers
            n = pat.count(d)
            _need(
                n == have,
                "HINT_PATTERN_INVALID",
                f"{d} has {have} fingers in the netlist but appears {n} times in the pattern",
                f"{ref}.pattern",
            )


def _align_entry_devices(entry: dict, blocks: Dict[str, List[str]]) -> List[str]:
    return list(entry["devices"]) if "devices" in entry else list(blocks[entry["group"]])


def _align_order(devices, h: dict) -> List[int]:
    """Indices of the ``align`` entries in the order they can be applied: an
    entry runs after the entry that moves its reference. A device moved twice,
    a block aligned to itself, or a reference cycle is HINT_ALIGN_CONFLICT."""
    blocks = _hint_blocks(h)
    entries = h.get("align") or []
    moved = [set(_align_entry_devices(a, blocks)) for a in entries]
    refs = [
        set(blocks[a["ref"]]) if a["ref"] in blocks and a["ref"] not in devices else {a["ref"]}
        for a in entries
    ]
    owner: Dict[str, int] = {}
    for i, m in enumerate(moved):
        for d in sorted(m):
            _need(
                d not in owner,
                "HINT_ALIGN_CONFLICT",
                f"{d} is moved by both align[{owner.get(d)}] and align[{i}]",
                f"align[{i}]",
            )
            owner[d] = i
        _need(
            not (m & refs[i]),
            "HINT_ALIGN_CONFLICT",
            f"align[{i}] aligns {sorted(m & refs[i])} to itself",
            f"align[{i}].ref",
        )
    deps = {i: {j for j in range(len(entries)) if j != i and moved[j] & refs[i]} for i in range(len(entries))}
    order: List[int] = []
    left = dict(deps)
    while left:
        ready = sorted(i for i, d in left.items() if not (d & set(left)))
        if not ready:
            cyc = sorted(left)
            raise HintError(
                "HINT_ALIGN_CONFLICT",
                f"align entries {cyc} reference each other in a cycle; "
                f"each block must be placed relative to something already "
                f"placed",
                f"align[{cyc[0]}].ref",
            )
        for i in ready:
            order.append(i)
            del left[i]
    return order


def _apply_hint_groups(ctx, cfg) -> None:
    """Validate the hints against the netlist; ``groups`` hints (and the pair
    of a ``row_pattern``) become matching groups, ahead of the detected ones.

    A device named in a hinted group is taken out of any detected group, so
    the agent's grouping wins instead of fighting the detector.
    """
    from mg.design_context import MatchingGroup

    _validate_hints(cfg.hints)
    _validate_hint_devices(ctx, cfg.hints)
    h = cfg.hints
    if not _hints_take_floorplan(h):
        return  # intent-only hints: detection stands
    hinted = {}
    taken = set()
    for i, e in enumerate(h.get("row_pattern") or []):
        devs = _pattern_pair(e)
        hinted[f"row_pattern_{i + 1}"] = MatchingGroup(f"row_pattern_{i + 1}", "generic", devs, False)
        taken.update(devs)
    for i, g in enumerate(h.get("groups") or []):
        devs = [d for d in g.get("devices", []) if d not in taken]
        if len(devs) >= 2:
            name = g.get("name") or f"hint_{i + 1}"
            hinted[name] = MatchingGroup(name, g.get("kind", "generic"), devs, bool(g.get("symmetric", True)))
            taken.update(devs)
    rest = {}
    for name, g in ctx.matching_groups.items():
        devs = [d for d in g.devices if d not in taken]
        if len(devs) >= 2:
            g.devices = devs
            rest[name] = g
    ctx.matching_groups = {**hinted, **rest}


def _apply_orient(cfg, placements: Dict[str, Placement]) -> Dict[str, Placement]:
    """``orient`` hints land on the placements, whichever floorplan made them."""
    import dataclasses

    for d, o in ((cfg.hints or {}).get("orient") or {}).items():
        p = placements.get(d)
        if p is not None and p.orientation != o:
            placements[d] = dataclasses.replace(p, orientation=o)
    return placements


def _check_orient_supported(ctx, cfg, in_array, in_island) -> None:
    for d, o in ((cfg.hints or {}).get("orient") or {}).items():
        ref = f"orient.{d}"
        dev = ctx.devices[d]
        if o == "R0":
            continue
        if dev.kind == "res" and o in ("R90", "R180", "R270") and d not in in_array:
            continue
        if not dev.is_mos:
            raise HintError(
                "HINT_ORIENT_UNSUPPORTED",
                f"{d} is a {dev.kind}; only MOS devices can be mirrored or "
                f"mirrored. Rotate only a standalone resistor or an entire matched group",
                ref,
            )
        if d in in_array or d in in_island:
            raise HintError(
                "HINT_ORIENT_UNSUPPORTED",
                f"{d} is drawn inside a matched array or shared island, "
                f"which is one block; orient the block's neighbours, not "
                f"one member",
                ref,
            )


def _orient_ref(ref, orientation: str) -> None:
    """Turn or mirror a placed reference about its own origin; the caller
    re-anchors the bounding box afterwards, so ports and geometry follow."""
    if orientation == "R180":
        ref.rotate(180)
    elif orientation == "MY":  # x -> -x: left/right mirror
        ref.mirror((0, 0), (0, 1))
    elif orientation == "MX":  # y -> -y: top/bottom mirror
        ref.mirror((0, 0), (1, 0))
    else:
        raise HintError("HINT_ORIENT_UNSUPPORTED", f"orientation {orientation}", "")


def _resolve_align(
    ctx,
    h: dict,
    best: Dict[str, Placement],
    sizes: Dict[str, Tuple[float, float]],
    cfg: PlacementConfig,
    rp_pairs: Dict[frozenset, List[str]],
) -> None:
    """Move each ``align`` block, as a rigid block, beside its reference."""
    import dataclasses

    entries = h.get("align") or []
    if not entries:
        return
    blocks = _hint_blocks(h)
    for i in _align_order(ctx.devices, h):
        a = entries[i]
        moving = [d for d in _align_entry_devices(a, blocks) if d in best]
        ref_devs = (
            [d for d in blocks[a["ref"]] if d in best]
            if a["ref"] in blocks and a["ref"] not in ctx.devices
            else [a["ref"]]
            if a["ref"] in best
            else []
        )
        if not moving or not ref_devs:
            continue
        for fs, pair in rp_pairs.items():
            hit = fs & set(moving)
            _need(
                not hit or hit == fs,
                "HINT_ALIGN_CONFLICT",
                f"align[{i}] moves {sorted(hit)} but not its row_pattern partner; "
                f"the interleaved row is one block",
                f"align[{i}].devices",
            )

        def box(devs):
            return (
                min(best[d].x for d in devs),
                min(best[d].y for d in devs),
                max(best[d].x + sizes[d][0] for d in devs),
                max(best[d].y + sizes[d][1] for d in devs),
            )

        mx0, my0, mx1, my1 = box(moving)
        rx0, ry0, rx1, ry1 = box(ref_devs)
        side = a["side"]
        gap = (
            float(a["gap"]) if "gap" in a else (cfg.channel_x if side in ("left", "right") else cfg.channel_y)
        )
        mode = a.get("align", "min")
        if side == "left":
            dx = (rx0 - gap) - mx1
        elif side == "right":
            dx = (rx1 + gap) - mx0
        elif mode == "min":
            dx = rx0 - mx0
        elif mode == "max":
            dx = rx1 - mx1
        else:
            dx = (rx0 + rx1) / 2.0 - (mx0 + mx1) / 2.0
        if side == "above":
            dy = (ry1 + gap) - my0
        elif side == "below":
            dy = (ry0 - gap) - my1
        elif mode == "min":
            dy = ry0 - my0
        elif mode == "max":
            dy = ry1 - my1
        else:
            dy = (ry0 + ry1) / 2.0 - (my0 + my1) / 2.0
        for d in moving:
            best[d] = dataclasses.replace(best[d], x=best[d].x + dx, y=best[d].y + dy)


def _plan_with_hints(
    ctx, sizes: Dict[str, Tuple[float, float]], cfg: PlacementConfig
) -> Dict[str, Placement]:
    """The floorplan with the agent's rows / order / arrays / fixed slots.

    Same row model as :func:`plan_floorplan` (row 0 on top, clusters left to
    right, n-well gaps between wells), with three differences: a hinted row
    keeps the given order and is not reshuffled; an ``array`` is one block
    laid out as a grid; ``fixed`` devices are moved to the given slot last,
    and any overlap that causes is reported, never silently resolved.
    """
    import math

    h = cfg.hints
    wrap = _validate_hints(h)
    arrays = [dict(a) for a in (h.get("array") or [])]
    in_array = {d: i for i, a in enumerate(arrays) for d in a.get("devices", [])}
    clusters = []
    for cl in _cluster_devices(ctx):
        rest = [d for d in cl if d not in in_array and d in sizes]
        if rest:
            clusters.append(rest)
    for i, a in enumerate(arrays):
        clusters.append([d for d in a["devices"] if d in sizes])
    array_idx = {tuple(a["devices"]): a for a in arrays}

    row_hint = {d: int(r) for d, r in (h.get("rows") or {}).items()}
    order = {int(r): list(seq) for r, seq in (h.get("order") or {}).items()}
    # a row_pattern pair is one block in its row, left slot first
    rp_pairs: Dict[frozenset, List[str]] = {}
    for e in h.get("row_pattern") or []:
        pair = _pattern_pair(e)
        rp_pairs[frozenset(pair)] = pair
        for d in pair:
            row_hint[d] = int(e["row"])

    def cluster_row(cl):
        for d in cl:
            if d in row_hint:
                return row_hint[d]
        for r, seq in order.items():
            if any(d in seq for d in cl):
                return r
        return _cluster_row(ctx, cl)

    rows: Dict[int, List[List[str]]] = {}
    for cl in clusters:
        rows.setdefault(cluster_row(cl), []).append(cl)
    for r, cls in rows.items():
        if r in order:
            seq = order[r]
            cls.sort(key=lambda cl: min([seq.index(d) for d in cl if d in seq] or [len(seq)]))

    def members(cl):
        if tuple(cl) in array_idx:
            return list(cl)
        if frozenset(cl) in rp_pairs:
            return list(rp_pairs[frozenset(cl)])
        for seq in order.values():
            if all(d in seq for d in cl):
                return sorted(cl, key=seq.index)
        return _symmetric_order(ctx, cl)

    def array_geom(cl):
        a = array_idx[tuple(cl)]
        cols = max(1, int(a.get("cols", len(cl))))
        nrow = int(math.ceil(len(cl) / cols))
        colw = max(sizes[d][0] for d in cl)
        rowh = max(sizes[d][1] for d in cl)
        gap = float(a.get("gap", cfg.intra_cluster_gap))
        if any(_has_nwell(ctx.devices[d]) for d in cl):
            gap = max(gap, cfg.nwell_spacing)
        return cols, nrow, colw, rowh, gap

    def dims(cl):
        if tuple(cl) in array_idx:
            cols, nrow, colw, rowh, gap = array_geom(cl)
            return cols * colw + (cols - 1) * gap, nrow * rowh + (nrow - 1) * gap
        ms = members(cl)
        w = sum(sizes[d][0] for d in ms) + sum(
            _gap_between(ctx, ms[i], ms[i + 1], cfg, cfg.intra_cluster_gap) for i in range(len(ms) - 1)
        )
        return w, max(sizes[d][1] for d in ms)

    def bands(rows_map):
        """(role row, clusters) bands top to bottom; a wrapped role row is
        split into consecutive sub-rows of ceil(n / N) clusters, first on top."""
        out = []
        for r in sorted(rows_map, reverse=True):
            cls = rows_map[r]
            n = wrap.get(r, 1)
            size = -(-len(cls) // n) if n > 1 else len(cls)
            chunks = [cls[i : i + size] for i in range(0, len(cls), size)] or [cls]
            out.extend((r, ch) for ch in reversed(chunks))
        return out

    def layout(rows_map) -> Dict[str, Placement]:
        placements: Dict[str, Placement] = {}
        y = 0.0
        for r, cls in bands(rows_map):
            height = max(dims(cl)[1] for cl in cls)
            total = sum(dims(cl)[0] for cl in cls)
            for i in range(len(cls) - 1):
                total += _gap_between(ctx, members(cls[i])[-1], members(cls[i + 1])[0], cfg, cfg.channel_x)
            x = -total / 2.0
            for k, cl in enumerate(cls):
                if tuple(cl) in array_idx:
                    cols, nrow, colw, rowh, gap = array_geom(cl)
                    for i, d in enumerate(cl):
                        ci, ri = i % cols, i // cols
                        placements[d] = Placement(
                            instance=d,
                            x=x + ci * (colw + gap),
                            y=y + (nrow - 1 - ri) * (rowh + gap),
                            orientation="R0",
                            row=r,
                        )
                    x += dims(cl)[0]
                else:
                    ms = members(cl)
                    for i, d in enumerate(ms):
                        placements[d] = Placement(instance=d, x=x, y=y, orientation="R0", row=r)
                        x += sizes[d][0]
                        if i + 1 < len(ms):
                            x += _gap_between(ctx, d, ms[i + 1], cfg, cfg.intra_cluster_gap)
                if k + 1 < len(cls):
                    x += _gap_between(ctx, members(cl)[-1], members(cls[k + 1])[0], cfg, cfg.channel_x)
            y += height + cfg.channel_y
        return placements

    def cost(pl):
        return _hpwl_of_order(
            ctx, {d: (p.x + sizes[d][0] / 2.0, p.y + sizes[d][1] / 2.0) for d, p in pl.items()}
        )

    best = layout(rows)
    best_cost = cost(best)
    improved, passes = True, 0
    while improved and passes < cfg.refine_passes:
        improved, passes = False, passes + 1
        for r, cls in rows.items():
            if r in order:
                continue  # the agent fixed this row's order
            for i in range(len(cls)):
                for j in range(i + 1, len(cls)):
                    cls[i], cls[j] = cls[j], cls[i]
                    cand = layout(rows)
                    c = cost(cand)
                    if c < best_cost - 1e-9:
                        best, best_cost, improved = cand, c, True
                    else:
                        cls[i], cls[j] = cls[j], cls[i]

    _resolve_align(ctx, h, best, sizes, cfg, rp_pairs)
    for d, pos in (h.get("fixed") or {}).items():
        if d in best:
            best[d] = Placement(
                instance=d, x=float(pos["x"]), y=float(pos["y"]), orientation="R0", row=best[d].row
            )
    overlaps = []
    names = list(best)
    for i in range(len(names)):
        a = best[names[i]]
        wa, ha = sizes[names[i]]
        for j in range(i + 1, len(names)):
            b = best[names[j]]
            wb, hb = sizes[names[j]]
            if a.x < b.x + wb and b.x < a.x + wa and a.y < b.y + hb and b.y < a.y + ha:
                overlaps.append([names[i], names[j]])
    if overlaps:
        cfg.log(1, f"  [PLACEMENT] WARNING hinted placement overlaps: {overlaps}")
    ctx.metrics["hint_overlaps"] = overlaps
    ctx.metrics["placement_hints"] = sorted(k for k, v in h.items() if v)
    ctx.metrics["placement_weighted_hpwl"] = round(cost(best), 3)
    return best


# ── the placer ─────────────────────────────────────────────────────────


def place(ctx, pdk, cfg: Optional[PlacementConfig] = None) -> Component:
    """Generate devices, place them, and fully populate the DesignContext."""
    cfg = cfg or PlacementConfig()
    if ctx.rules is None:
        from mg.pdk_rules import get_rules

        ctx.rules = get_rules(pdk)
    ctx.pdk = pdk
    if cfg.profile is None:
        cfg.profile = getattr(ctx, "profile", None)
    cfg.bind_pdk(cfg.profile or pdk)
    check_isolation_supported(cfg, cfg.profile or pdk)
    if cfg.hints:
        _apply_hint_groups(ctx, cfg)

    from mg.isolation_policy import prepare_device_isolation

    prepare_device_isolation(ctx, cfg)

    symmetry = _placement_symmetry(ctx, cfg)
    arrays = _plan_arrays(ctx, cfg, symmetry)
    in_array = {name for array in arrays.values() for name in array["members"]}
    array_dummies = _plan_dummies(ctx, pdk, cfg, symmetry, in_array)
    isolation = _plan_isolation(ctx, pdk, cfg, symmetry, arrays, in_array)

    # Reserve slots using real PDK dimensions before asking the floorplanner
    # for coordinates. Paired isolation frames can enlarge individual slots.
    slots = _device_slots(ctx, pdk, cfg, arrays, in_array, isolation)
    mos_models = {d.model.lower() for d in ctx.devices.values() if d.is_mos}
    native_models = {model for model in mos_models if hasattr(pdk, "mapped") and "_hv_" in model}
    if mos_models - native_models:
        ctx.metrics["device_generator"] = dict(
            cell="mg.placement_engine.build_device",
            provider="gLayout",
            mos="mg.glayout_devices.mos",
            matched_row="glayout.primitives.fet.multiplier",
            mapped_pdk=getattr(pdk, "mapped", pdk).name,
            sizing="mg.placement_engine.drawn_geometry",
            padded_slots_um=slots.sizes.copy(),
        )
    if native_models:
        ctx.metrics.setdefault("device_generator", {})["native_mos_models"] = sorted(native_models)
    blocks = _array_slots(ctx, pdk, cfg, arrays, array_dummies, slots)
    frames = _paired_frames(ctx, pdk, cfg, isolation.islands, slots)
    placements = _place_slots(ctx, cfg, symmetry, arrays, isolation.islands, slots.sizes)
    unified_frames = _unified_frames(
        ctx, pdk, cfg, isolation.unified_groups, arrays, blocks, slots, placements
    )

    # Harvest only after the final move. Pin access and obstacles must use
    # the same coordinates as the exported component.
    top = _reset_placement(ctx)
    device_pins, device_obstacles = _register_devices(ctx, pdk, cfg, top, placements, slots)
    array_pins, array_obstacles = _register_arrays(ctx, cfg, top, placements, slots.sizes, arrays, blocks)
    frame_obstacles = _register_isolation(
        ctx, pdk, cfg, top, placements, slots, isolation, frames, unified_frames
    )
    _report_placement(
        ctx,
        cfg,
        top,
        symmetry,
        device_pins + array_pins,
        device_obstacles + array_obstacles + frame_obstacles,
    )
    return top


@dataclass
class _IsolationPlan:
    """Shared frames and guard clearances chosen before building primitives."""

    islands: Dict[str, List[str]]
    unified_groups: Dict[str, List[str]]
    shared_devices: set[str]
    guards: List[dict]
    guard_pad: Dict[str, float]


@dataclass
class _PlacementSlots:
    """Per-device geometry in µm, keyed by the original SPICE instance name.

    Sizes include reserved clearance. Offsets locate a primitive inside its
    slot. Arrays share one drawing and have separate logical slots.
    """

    components: Dict[str, object]
    sizes: Dict[str, Tuple[float, float]]
    pads: Dict[str, float]
    offsets: Dict[str, Tuple[float, float]]


def _placement_symmetry(ctx, cfg):
    """Merge inferred and declared pairs unless hints own the floorplan."""
    # The circuit's own symmetry (mg.matching.symmetry). Hints that decide
    # the floorplan mean the agent has taken it over, so nothing is derived
    # then; hints that only describe intent (symmetry, orient, guard) leave
    # the automatic symmetry in force, with the declared pairs merged in.
    symmetry = None
    declared = _declared_symmetry(cfg.hints)
    if cfg.hints:
        ctx.metrics["placement_hints"] = sorted(k for k, v in cfg.hints.items() if v)
    if not _hints_take_floorplan(cfg.hints):
        from mg.matching.symmetry import from_context, merge_declared

        symmetry = from_context(ctx)
        if declared:
            symmetry = merge_declared(
                symmetry, ctx.devices, declared[0], declared[1], set(ctx.power_nets) | set(ctx.ground_nets)
            )
            ctx.metrics["symmetry_declared"] = {
                "pairs": [list(p) for p in declared[0]],
                "self": list(declared[1]),
            }
        for note in symmetry.notes:
            cfg.log(1, f"  [PLACEMENT] symmetry: {note}")
        # A device and its mirror image must share isolation for the same
        # reason a matched group must: one in a deep n-well and one not is
        # two different bulk conditions. (Only with the symmetric floorplan:
        # switched off, the row floorplan runs exactly as it always did and
        # the plan is used for reporting alone.)
        for p in symmetry.pairs if cfg.symmetric_floorplan else ():
            a, b = ctx.devices[p.left], ctx.devices[p.right]
            for d, other in ((a, b), (b, a)):
                if d.kind == "nmos" and _wants_dnwell(other, cfg) and not _wants_dnwell(d, cfg):
                    cfg.resolved_dnwell_devices.add(d.name)
                    cfg.isolation_reasons[d.name] = f"mirror image of {other.name}"
                    cfg.log(
                        1, f"  [PLACEMENT] {d.name}: deep n-well added to match its mirror image {other.name}"
                    )

    if declared and _hints_take_floorplan(cfg.hints):
        cfg.log(
            1,
            "  [PLACEMENT] symmetry hint not used: the hints also set the "
            "floorplan (rows/order/groups/array/fixed/wrap/align/row_pattern), "
            "which switches the automatic symmetric floorplan off",
        )
        ctx.metrics["symmetry_declared_ignored"] = True
    return symmetry


def _plan_dummies(ctx, pdk, cfg, symmetry, in_array):
    """Record primitive dummies here and leave array ends to the array builder."""
    # Dummies go on the devices whose matching the circuit depends on.
    cfg.dummy_devices = set()
    if cfg.matched_dummies:
        wanted = {
            d
            for g in ctx.matching_groups.values()
            if g.kind in ("diff_pair", "current_mirror")
            for d in g.devices
        }
        if symmetry:
            wanted |= {d for p in symmetry.pairs if p.priority <= 2 for d in p}
        cfg.dummy_devices = {d for d in wanted if d in ctx.devices and ctx.devices[d].is_mos}
    # an array has its own dummies, one at each end of the row
    cfg.dummy_devices -= in_array
    array_dummies = bool(cfg.matched_dummies or cfg.with_dummy)
    ctx.metrics["dummy_devices"] = sorted(cfg.dummy_devices)
    # glayout draws one dummy at each end of every multiplier row; the count
    # for the arrays is added once they are built
    ctx.metrics["dummy_fingers_expected"] = sum(
        2 * drawn_geometry(ctx.devices[d])[2]
        for d in (ctx.devices if cfg.with_dummy else cfg.dummy_devices)
        if ctx.devices[d].is_mos and d not in in_array
    )
    ctx.metrics["dummy_instances"] = []
    for d in sorted(ctx.devices if cfg.with_dummy else cfg.dummy_devices):
        dv = ctx.devices[d]
        if not dv.is_mos or d in in_array:
            continue
        ctx.metrics["dummy_instances"].extend(
            _dummy_records(pdk, dv, f"XDUMMY_{_bare(d)}", d, 2 * drawn_geometry(dv)[2])
        )
    return array_dummies


def _plan_isolation(ctx, pdk, cfg, symmetry, arrays, in_array):
    """Select shared wells, then reserve guards for the remaining devices."""
    # In unified_dnwell mode, group all NMOS devices sharing a bulk net into one
    # shared deep-nwell frame instead of per-device or per-pair islands.
    unified_dnw = getattr(cfg, "isolation_mode", None) == "unified_dnwell"
    unified_groups: Dict[str, List[str]] = {}
    if unified_dnw:
        by_bulk: Dict[str, List[str]] = {}
        for dname, dev in ctx.devices.items():
            if _wants_dnwell(dev, cfg):
                bulk = str(dev.terminals.get("body") or dev.terminals.get("b") or "VSS")
                by_bulk.setdefault(bulk, []).append(dname)
        for bulk, members in by_bulk.items():
            if len(members) >= 2:
                unified_groups[bulk] = sorted(members)
    in_unified = {d for members in unified_groups.values() for d in members}
    if in_unified:
        for arr in arrays.values():
            if any(m in in_unified for m in arr["members"]):
                arr["isolated"] = False

    # A matching-critical NMOS pair that needs isolation shares one island.
    # The symmetric floorplan puts such a pair alone at the centre of its own
    # band, which is what lets its two slots be the two halves of the island.
    islands: Dict[str, List[str]] = {}
    cfg.island_mates = {}
    if symmetry and cfg.symmetric_floorplan and cfg.shared_islands and not _hints_take_floorplan(cfg.hints):
        from mg.isolation import can_share_island

        for p in symmetry.pairs:
            members = [ctx.devices[p.left], ctx.devices[p.right]]
            if p.left in in_array or p.left in in_unified or p.right in in_unified:
                continue  # the array or unified island handles isolation
            if p.priority > 2 or not all(_wants_dnwell(d, cfg) for d in members):
                continue
            why = can_share_island(members)
            if why:
                cfg.log(1, f"  [PLACEMENT] {p.left}/{p.right}: separate isolation islands — {why}")
                continue
            islands[f"ISLAND_{p.left}_{p.right}"] = [p.left, p.right]
            cfg.island_mates[p.left] = p.right
            cfg.island_mates[p.right] = p.left
    in_island = {d for members in islands.values() for d in members}
    _check_orient_supported(ctx, cfg, in_array, in_island | in_unified)
    ctx.guard_rings.clear()
    guards = _plan_guards(ctx, pdk, cfg, in_array, in_island | in_unified)
    guard_pad = {d: g["ext"] for g in guards for d in g["devices"]}
    return _IsolationPlan(islands, unified_groups, in_island | in_unified, guards, guard_pad)


def _device_slots(ctx, pdk, cfg, arrays, in_array, isolation):
    """Size standalone primitives once, including private well and guard clearance."""
    if cfg.mim_antenna_relief:
        caps = [d for d in ctx.devices.values() if d.kind == "cap"]
        if (
            getattr(cfg.profile, "name", None) != "gf180mcuD"
            or not caps
            or any(d.name in in_array or mim_model_stack(d.model) != "m4m5" for d in caps)
        ):
            raise ValueError("Manual Via4 relief requires standalone GF180 M4/M5 MIM capacitors")
        ctx.metrics["mim_antenna_relief"] = sorted(d.name for d in caps)
    comps: Dict[str, object] = {}
    sizes: Dict[str, Tuple[float, float]] = {}
    pads: Dict[str, float] = {}
    offsets: Dict[str, Tuple[float, float]] = {}
    for name, dev in ctx.devices.items():
        if name in in_array:
            continue  # drawn as part of its array, below
        try:
            c = build_device(pdk, dev, cfg, dnwell=False if name in isolation.shared_devices else None)
        except UnsupportedDeviceError:
            # Never silently drop a device the netlist asked for — a layout
            # missing a device cannot match it, and the reason must reach the
            # caller rather than a log line.
            raise
        except Exception as e:
            # Same reason as above: a device that is silently skipped here is
            # a layout that can never pass LVS, discovered three stages later.
            raise ValueError(f"cannot build {name} ({dev.model}): {type(e).__name__}: {e}") from e
        comps[name] = c
        bb = c.bbox
        w_dev = float(bb[1][0] - bb[0][0])
        h_dev = float(bb[1][1] - bb[0][1])
        if (cfg.hints.get("orient") or {}).get(name) in ("R90", "R270"):
            # Reserve the physical footprint before planning rows, validating
            # fixed slots and computing the coordinates of adjacent devices.
            w_dev, h_dev = h_dev, w_dev
        # A deep n-well must stand clear of neighbouring wells (LPW.11 and
        # friends). The device bbox already contains the DNW, so the clearance
        # has to come from the floorplan: reserve it as padding around the slot.
        pad = (
            ctx.rules.dnwell_spacing()
            if _wants_dnwell(dev, cfg) and name not in isolation.shared_devices
            else 0.0
        )
        # a guard ring is drawn into the slot, so the slot reserves its room
        pad = max(pad, isolation.guard_pad.get(name, 0.0))
        pads[name] = pad
        ctx.metrics.setdefault('slot_pad', {})[name] = pad  # read by placement_opt
        offsets[name] = (pad, pad)  # sit centred inside the padded slot
        sizes[name] = (w_dev + 2 * pad, h_dev + 2 * pad)
        cfg.log(
            2,
            f"  [PLACEMENT] {name}: W_total={dev.width} nf={dev.fingers} "
            f"-> finger_w={unit_width(dev)} size={sizes[name][0]:.2f}"
            f"x{sizes[name][1]:.2f}um",
        )

    if not comps and not arrays:
        raise ValueError("no devices could be generated")
    return _PlacementSlots(comps, sizes, pads, offsets)


def _array_slots(ctx, pdk, cfg, arrays, array_dummies, slots):
    """Build each array once and divide its footprint among the member slots."""
    sizes, pads = slots.sizes, slots.pads
    # 1a. Each device gets an equal slot. Together the slots tile one
    # matched block, including any shared isolation and clearance.
    blocks: Dict[str, dict] = {}
    for aname, arr in arrays.items():
        members = arr["members"]
        left, right = members[0], members[-1]
        dev = ctx.devices[left]
        try:
            grid = arr["score"].grid
            dummies = bool(arr.get("dummies", array_dummies))
            trim = cfg.trim_gate_bus if len(grid) == 1 and arr["origin"] == "diff_pair" else "none"
            block = _build_array(pdk, dev, grid[0], dummies, trim_gate_bus=trim)
            if len(grid) == 2:
                from mg.matching.layout import stack_rows

                other = _build_array(pdk, dev, grid[1], dummies)
                block = stack_rows(pdk, block, other)
                arr["row_pitch_um"] = block.info["row_pitch"]
        except Exception as e:
            raise ValueError(f"cannot build matched array {aname}: {type(e).__name__}: {e}") from e
        bb = block.bbox
        bw, bh = float(bb[1][0] - bb[0][0]), float(bb[1][1] - bb[0][1])
        frame, ow, oh, pad = None, bw, bh, 0.0
        if arr["isolated"]:
            from mg.isolation import frame_inner_size, island_frame

            frame = island_frame(pdk, frame_inner_size(pdk, [(bw, bh)], 0.0))
            fb = frame.bbox
            ow, oh = float(fb[1][0] - fb[0][0]), float(fb[1][1] - fb[0][1])
            pad = ctx.rules.dnwell_spacing()
        for i, member in enumerate(members):
            sizes[member] = ((ow + 2 * pad) / len(members), oh + 2 * pad)
            pads[member] = pad
            cfg.island_mates[member] = members[(i + 1) % len(members)]
        blocks[aname] = {
            "block": block,
            "frame": frame,
            "pad": pad,
            "block_offset": (pad + (ow - bw) / 2.0, pad + (oh - bh) / 2.0),
        }
        arr["unit_pitch_um"] = float(block.info["unit_pitch"])
        arr["dummy_gates"] = int(block.info["dummy_gates"])
        ctx.metrics["dummy_fingers_expected"] += arr["dummy_gates"]
        ctx.metrics["dummy_instances"].extend(
            _dummy_records(pdk, dev, f"XDUMMY_{_bare(left)}_{_bare(right)}", left, arr["dummy_gates"])
        )
        cfg.log(
            1,
            f"  [PLACEMENT] {'/'.join(members)}: one matched array "
            f"{arr['score'].name} [{' '.join(arr['score'].grid[0])}] "
            f"{bw:.2f}x{bh:.2f}um" + (", in one isolation island" if frame is not None else ""),
        )
    return blocks


def _paired_frames(ctx, pdk, cfg, islands, slots):
    """Adjust the two member slots to tile their shared island."""
    comps, sizes, pads, offsets = slots.components, slots.sizes, slots.pads, slots.offsets
    # 1b. island frames. Each member's slot is half of the island (plus the
    # deep-n-well clearance on its outer side), so the floorplan keeps
    # reasoning about one slot per device and the two slots tile the island.
    frames: Dict[str, tuple] = {}
    for iname, (left, right) in islands.items():
        from mg.isolation import frame_inner_size, island_frame

        dims = []
        for d in (left, right):
            bb = comps[d].bbox
            dims.append((float(bb[1][0] - bb[0][0]), float(bb[1][1] - bb[0][1])))
        inner = frame_inner_size(pdk, dims, cfg.intra_cluster_gap)
        frame = island_frame(pdk, inner)
        fb = frame.bbox
        fw, fh = float(fb[1][0] - fb[0][0]), float(fb[1][1] - fb[0][1])
        pad = ctx.rules.dnwell_spacing()
        slot = (fw / 2.0 + pad, fh + 2 * pad)
        sizes[left] = sizes[right] = slot
        pads[left] = pads[right] = pad
        # device lower-left, measured from its own slot's lower-left corner
        offsets[left] = (pad + fw / 2.0 - inner[0] / 2.0, pad + fh / 2.0 - dims[0][1] / 2.0)
        offsets[right] = (inner[0] / 2.0 - dims[1][0], pad + fh / 2.0 - dims[1][1] / 2.0)
        frames[iname] = (frame, left, right)
        cfg.log(1, f"  [PLACEMENT] {left}/{right}: one shared isolation island {fw:.2f}x{fh:.2f}um")
    return frames


def _place_slots(ctx, cfg, symmetry, arrays, islands, sizes):
    """Place rigid groups, apply manual edits and orient the resulting slots."""
    # The symmetry planner may separate a shared tail from the other
    # outputs. Place each multi-output array as one rigid object first.
    rigid = [
        a["members"]
        for a in arrays.values()
        if len(a["members"]) > 2 and symmetry and cfg.symmetric_floorplan
    ]
    slots = sizes.copy()
    for members in rigid:
        slots[members[0]] = (sum(sizes[n][0] for n in members), sizes[members[0]][1])
        for name in members[1:]:
            del slots[name]
    placements = plan_floorplan(ctx, slots, cfg, symmetry=symmetry)
    for members in rigid:
        first = placements[members[0]]
        for i, name in enumerate(members[1:], start=1):
            placements[name] = Placement(
                name, first.x + i * sizes[name][0], first.y, first.orientation, first.row
            )
    from mg.placement_opt.planning import capture_or_apply

    placements = capture_or_apply(ctx, placements, sizes, cfg, symmetry, arrays, islands)
    if "interactive" in cfg.hints or hasattr(cfg, "interactive_edits"):
        centers = {n: (p.x + sizes[n][0] / 2, p.y + sizes[n][1] / 2) for n, p in placements.items()}
        ctx.metrics["placement_weighted_hpwl"] = round(_hpwl_of_order(ctx, centers), 3)
    placements = _apply_orient(cfg, placements)
    return placements


def _unified_frames(ctx, pdk, cfg, unified_groups, arrays, blocks, slots, placements):
    """Fit each shared well to device geometry and move neighboring slots clear."""
    if not unified_groups:
        return []
    from dataclasses import replace
    from mg.isolation import _ceil_2xgrid, island_frame

    unified_frames = []
    by_member = {
        name: (array["members"][0], blocks[key]) for key, array in arrays.items() for name in array["members"]
    }

    def _unit_bbox(name: str) -> BoundingBox:
        if name in by_member:
            first, block = by_member[name]
            placement = placements[first]
            component = block["block"]
            ox, oy = block["block_offset"]
            rotated = False
        else:
            placement = placements[name]
            component = slots.components[name]
            ox, oy = slots.offsets.get(name, (0.0, 0.0))
            rotated = placement.orientation in ("R90", "R270")
        box = component.bbox
        width, height = float(box[1][0] - box[0][0]), float(box[1][1] - box[0][1])
        if rotated:
            width, height = height, width
        x, y = placement.x + ox, placement.y + oy
        return BoundingBox(x, y, x + width, y + height)

    for bulk, members in unified_groups.items():
        mboxes = [_unit_bbox(d) for d in members]
        nmos_box = BoundingBox(
            min(b.xmin for b in mboxes),
            min(b.ymin for b in mboxes),
            max(b.xmax for b in mboxes),
            max(b.ymax for b in mboxes),
        )
        # The center is snapped when placing the frame. Size about that
        # snapped point so rounding cannot leave a member's P-well outside
        # the frame's P-well and reduce its DNW enclosure (GF180 LPW.3).
        cx, cy = (ctx.rules.snap(value) for value in nmos_box.center)
        inner_w = _ceil_2xgrid(pdk, 2 * max(cx - nmos_box.xmin, nmos_box.xmax - cx))
        inner_h = _ceil_2xgrid(pdk, 2 * max(cy - nmos_box.ymin, nmos_box.ymax - cy))
        frame = island_frame(pdk, (inner_w, inner_h))
        fb = frame.bbox
        fw, fh = float(fb[1][0] - fb[0][0]), float(fb[1][1] - fb[0][1])
        dnw_sep = ctx.rules.dnwell_spacing()
        req_xmin = cx + float(fb[0][0]) - dnw_sep
        req_xmax = cx + float(fb[1][0]) + dnw_sep
        req_ymin = cy + float(fb[0][1]) - dnw_sep
        req_ymax = cy + float(fb[1][1]) + dnw_sep

        dy_up = 0.0
        dy_dn = 0.0
        non_members = [d for d in placements if d not in members]
        above, below, side_shift = [], [], {}
        for d in non_members:
            ub = _unit_bbox(d)
            if ub.ymin >= nmos_box.ymax - 1e-6:
                above.append(d)
                if ub.ymin < req_ymax:
                    dy_up = max(dy_up, req_ymax - ub.ymin)
            elif ub.ymax <= nmos_box.ymin + 1e-6:
                below.append(d)
                if ub.ymax > req_ymin:
                    dy_dn = max(dy_dn, ub.ymax - req_ymin)
            else:
                if ub.xmax > req_xmin and ub.xmin < req_xmax:
                    if ub.center[0] >= nmos_box.center[0]:
                        side_shift[d] = _ceil_2xgrid(pdk, req_xmax - ub.xmin)
                    else:
                        side_shift[d] = -_ceil_2xgrid(pdk, ub.xmax - req_xmin)
        if dy_up > 0:
            dy_up = _ceil_2xgrid(pdk, dy_up)
            for d in above:
                p = placements[d]
                placements[d] = replace(p, y=p.y + dy_up)
        if dy_dn > 0:
            dy_dn = _ceil_2xgrid(pdk, dy_dn)
            for d in below:
                p = placements[d]
                placements[d] = replace(p, y=p.y - dy_dn)
        for d, dx in side_shift.items():
            p = placements[d]
            placements[d] = replace(p, x=p.x + dx)
        unified_frames.append((bulk, members, frame))
        cfg.log(
            1,
            f"  [PLACEMENT] unified DNW ({bulk}, {len(members)} NMOS): "
            f"inner={inner_w:.2f}x{inner_h:.2f}um frame={fw:.2f}x{fh:.2f}um",
        )
    return unified_frames


def _reset_placement(ctx):
    """Start a fresh component and discard geometry from previous trials."""
    top = Component(name=ctx.name)
    ctx.component = top
    ctx.references.clear()
    ctx.net_to_access.clear()
    ctx.terminal_to_ports.clear()
    ctx.obstacles.clear()
    ctx.reserved_zones.clear()
    ctx.device_bboxes.clear()
    ctx.placements.clear()
    ctx.islands.clear()
    return top


def _register_devices(ctx, pdk, cfg, top, placements, slots):
    """Move individual references and record their access points and keepouts."""
    comps, offsets = slots.components, slots.offsets
    n_ap = n_ob = 0
    for name, comp in comps.items():
        p = placements.get(name)
        if p is None:
            continue
        ref = top << comp
        ref.name = name
        if p.orientation != 'R0':
            if ctx.devices[name].is_mos and p.orientation in ('R180', 'MX', 'MY'):
                _orient_ref(ref, p.orientation)  # from an orient hint
            elif ctx.devices[name].kind != 'res' or p.orientation not in ('R90', 'R180', 'R270'):
                raise ValueError('unsupported physical device rotation')
            else:
                ref.rotate(int(p.orientation[1:]))
        local = ref.bbox
        ox, oy = offsets.get(name, (0.0, 0.0))
        ref.movex(p.x + ox - float(local[0][0]))
        ref.movey(p.y + oy - float(local[0][1]))
        ctx.references[name] = ref

        bb = BoundingBox.from_gf(ref.bbox)
        ctx.add_placement(p, bb)
        dev = ctx.devices[name]
        n_ap += harvest_access_points(ctx, dev, ref, cfg)
        n_ob += harvest_obstacles(ctx, name, ref, cfg)

        # device-local interconnect is reserved from general routing (§27)
        ctx.add_zone(Zone(kind="device_local", bbox=bb, layers=["met1", "met2"], owner=name))
        if dev.kind == "cap" and str(getattr(pdk, "name", "")).startswith("gf180"):
            # MIMTM.1 / MIM.1 use a virtual bottom plate, not ordinary metal
            # spacing, so the keep-out is generated per capacitor type. For the
            # M4/M5 MIM both native terminals escape on met3: ALL new M4
            # routing/vias stay clear, including routes on the bottom-plate net.
            # For the M2/M3 MIM it is Metal2 and the Metal2 landing pads of
            # vias, again including the owner's own net. Otherwise a new via
            # near the plate creates a 1.2um spacing violation even though
            # generic metal spacing is legal.
            stack = _cap_stack(dev, cfg)
            layers, kbox = mim_keepout(
                stack,
                (bb.xmin, bb.ymin, bb.xmax, bb.ymax),
                max(dev.finger_width if dev.finger_width else (dev.width or 3.0), dev.length or 0.5),
            )
            ctx.add_zone(Zone(kind="mim_keepout", bbox=BoundingBox(*kbox), layers=layers, owner=name))
        if dev.kind == "cap" and getattr(ctx.profile, "name", "") == "sky130A":
            # capm.2b_a: unrelated physical M3 must clear the virtual
            # bottom plate. Both terminals of this PCell leave on M2.
            capm = tuple(ctx.profile.data["passives"]["layers"]["capm"])
            plates = ref.get_polygons(by_spec=True).get(capm, ())
            if not plates:
                raise ValueError(f"{name}: missing SKY130 MIM plate")
            for plate in plates:
                xs, ys = zip(*plate)
                protected = BoundingBox(min(xs), min(ys), max(xs), max(ys))
                ctx.add_zone(
                    Zone(kind="mim_keepout", bbox=protected, layers=["met4"], owner=name, clearance=1.34)
                )
        ctx.deep_nwell_flags[name] = bool(_wants_dnwell(dev, cfg))
        cfg.log(
            1,
            f"  [PLACEMENT] {name} -> x={bb.xmin:.2f}, y={bb.ymin:.2f}, "
            f"orientation={p.orientation}, row={p.row}",
        )
    return n_ap, n_ob


def _register_arrays(ctx, cfg, top, placements, sizes, arrays, blocks):
    """Register a shared reference with separate terminal access for each device."""
    n_ap = n_ob = 0
    from mg.matching.layout import array_terminal_ports

    for aname, arr in arrays.items():
        members = arr["members"]
        left, right = members[0], members[-1]
        blk = blocks[aname]
        if any(n not in placements for n in members):
            raise ValueError(f"{aname}: an array member was not placed")
        pl = placements[left]
        for a, b in zip(members, members[1:]):
            pa, pb = placements[a], placements[b]
            if abs(pa.x + sizes[a][0] - pb.x) > 1e-6 or abs(pa.y - pb.y) > 1e-6:
                raise ValueError(f"{aname}: {a} and {b} are not adjacent in the floorplan")
        ref = top << blk["block"]
        ref.name = aname
        local = blk["block"].bbox
        ref.movex(pl.x + blk["block_offset"][0] - float(local[0][0]))
        ref.movey(pl.y + blk["block_offset"][1] - float(local[0][1]))
        bb = BoundingBox.from_gf(ref.bbox)
        for d in members:
            ctx.references[d] = ref
            ctx.add_placement(placements[d], bb)
            got = harvest_access_points(
                ctx, ctx.devices[d], ref, cfg, names=array_terminal_ports(arr["labels"][d])
            )
            if arr["score"].rows == 2:
                extra = {
                    t: ["upper_" + port for port in ports]
                    for t, ports in array_terminal_ports(arr["labels"][d]).items()
                }
                if not all(any(p in ref.ports for p in ports) for ports in extra.values()):
                    raise ValueError(f"{aname}: incomplete upper row access for {d}")
                got += harvest_access_points(ctx, ctx.devices[d], ref, cfg, names=extra, access_group="upper")
            if got == 0:
                raise ValueError(f"{aname}: no access points found for {d}")
            n_ap += got
            ctx.deep_nwell_flags[d] = bool(_wants_dnwell(ctx.devices[d], cfg))
            cfg.log(
                1,
                f"  [PLACEMENT] {d} -> array {aname} at x={bb.xmin:.2f}, "
                f"y={bb.ymin:.2f}, row={placements[d].row}",
            )
        n_ob += harvest_obstacles(ctx, aname, ref, cfg, instances=members)
        ctx.add_zone(Zone(kind="device_local", bbox=bb, layers=["met1", "met2"], owner=aname))
        if blk["frame"] is not None:
            iname = f"ISLAND_{left}_{right}"
            fref = top << blk["frame"]
            fref.name = iname
            fb = blk["frame"].bbox
            fref.movex(pl.x + blk["pad"] - float(fb[0][0]))
            fref.movey(pl.y + blk["pad"] - float(fb[0][1]))
            ibox = BoundingBox.from_gf(fref.bbox)
            if not ibox.contains_box(bb):
                raise ValueError(f"{iname}: the array is not inside its island frame")
            ctx.islands[iname] = {"members": list(members), "ref": fref, "bbox": ibox}
            n_ob += harvest_obstacles(ctx, iname, fref, cfg)
            ctx.add_zone(Zone(kind="device_local", bbox=ibox, layers=["met1", "met2"], owner=iname))
    ctx.metrics["matched_arrays"] = {aname: _array_entry(arr) for aname, arr in arrays.items()}
    return n_ap, n_ob


def _register_isolation(ctx, pdk, cfg, top, placements, slots, isolation, frames, unified_frames):
    """Check enclosure of the actual references before publishing the islands."""
    n_ob = 0
    sizes, pads = slots.sizes, slots.pads
    islands, guards = isolation.islands, isolation.guards
    # island frames go in after their members: the frame spans both slots
    for iname, (frame, left, right) in frames.items():
        pl, pr = placements.get(left), placements.get(right)
        if pl is None or pr is None:
            raise ValueError(f"{iname}: an island member was not placed")
        if abs((pl.x + sizes[left][0]) - pr.x) > 1e-6 or abs(pl.y - pr.y) > 1e-6:
            # Never draw a ring around devices that are not where it assumes.
            raise ValueError(
                f"{iname}: {left} and {right} are not adjacent in the floorplan "
                f"(x {pl.x + sizes[left][0]:.3f} vs {pr.x:.3f}, y {pl.y:.3f} vs "
                f"{pr.y:.3f}); a shared island needs its two slots side by side"
            )
        fref = top << frame
        fref.name = iname
        fb = frame.bbox
        pad = pads[left]
        fref.movex(pl.x + pad - float(fb[0][0]))
        fref.movey(pl.y + pad - float(fb[0][1]))
        ibox = BoundingBox.from_gf(fref.bbox)
        for d in (left, right):
            if not ibox.contains_box(ctx.device_bboxes[d]):
                raise ValueError(f"{iname}: {d} is not inside its island frame")
        ctx.islands[iname] = {"members": [left, right], "ref": fref, "bbox": ibox}
        n_ob += harvest_obstacles(ctx, iname, fref, cfg)
        # the island's own interior is device-local, exactly as the interior
        # of a single isolated device is
        ctx.add_zone(Zone(kind="device_local", bbox=ibox, layers=["met1", "met2"], owner=iname))
    for bulk, members, frame in unified_frames:
        mboxes = [ctx.device_bboxes[d] for d in members]
        actual_box = BoundingBox(
            min(b.xmin for b in mboxes),
            min(b.ymin for b in mboxes),
            max(b.xmax for b in mboxes),
            max(b.ymax for b in mboxes),
        )
        cx = ctx.rules.snap(actual_box.center[0])
        cy = ctx.rules.snap(actual_box.center[1])
        iname = f"ISLAND_UNIFIED_{bulk}"
        fref = top << frame
        fref.name = iname
        fref.move((cx, cy))
        ibox = BoundingBox.from_gf(fref.bbox)
        for d in members:
            if not ibox.contains_box(ctx.device_bboxes[d]):
                raise ValueError(f"{iname}: {d} is not inside its unified island frame")
            ctx.deep_nwell_flags[d] = True
        ctx.islands[iname] = {"members": list(members), "ref": fref, "bbox": ibox}
        n_ob += harvest_obstacles(ctx, iname, fref, cfg)

    ctx.metrics["shared_islands"] = {
        **{k: list(v) for k, v in islands.items()},
        **{k: list(v["members"]) for k, v in ctx.islands.items() if k not in islands},
    }

    for gi, g in enumerate(guards):
        n_ob += _draw_guard(ctx, top, pdk, cfg, g, gi)
    ctx.metrics["guard_rings"] = [{k: v for k, v in g.items() if k not in ("cell_key",)} for g in guards]
    return n_ob


def _report_placement(ctx, cfg, top, symmetry, n_ap, n_ob):
    """Report measured matching error and spacing on the assembled layout."""
    # symmetry report (§76) — measured, not asserted
    for sc in ctx.symmetry_constraints:
        a, b = ctx.device_bboxes.get(sc.device_a), ctx.device_bboxes.get(sc.device_b)
        if a and b:
            err = abs(a.height - b.height) + abs(a.width - b.width)
            cfg.log(
                1, f"  [PLACEMENT] matched pair {sc.device_a}/{sc.device_b} geometry mismatch = {err:.3f}um"
            )
            ctx.metrics[f"symmetry_err_{sc.group}"] = round(err, 4)

    _report_symmetry(ctx, symmetry, cfg)
    _report_nwell_spacing(ctx, top, cfg)

    cfg.log(
        1,
        f"  [PLACEMENT] {len(ctx.references)} devices, {n_ap} access points, "
        f"{n_ob} obstacle shapes, {len(ctx.reserved_zones)} reserved zones",
    )


_ARRAY_RANK_CACHE: Dict[tuple, object] = {}


def _best_row(units_a: int, units_b: int):
    """The best single-row pattern for two devices, or None when no row
    brings their centroids together."""
    key = (units_a, units_b)
    if key not in _ARRAY_RANK_CACHE:
        from mg.matching.scoring import rank_patterns

        rows = [s for s in rank_patterns({"A": units_a, "B": units_b}) if s.rows == 1]
        best = rows[0] if rows else None
        if best is not None and best.centroid_error > 1e-9:
            best = None
        _ARRAY_RANK_CACHE[key] = best
    return _ARRAY_RANK_CACHE[key]


def array_ineligible(a: Device, b: Device, max_units: int, check_pattern: bool = True) -> Optional[str]:
    """Why two devices cannot be drawn as one unit array, or None if they can.

    The units of an array are identical single-finger transistors in one
    well, so the two devices must differ in nothing but how many units they
    have: same type, model, channel length, finger width and bulk net.
    """
    if not (a.is_mos and b.is_mos):
        return "only MOS devices are drawn as unit arrays"
    if a.kind != b.kind or (a.model or "").lower() != (b.model or "").lower():
        return "different device types"
    if a.length is None or b.length is None or abs(a.length - b.length) > 1e-9:
        return "different channel lengths"
    wa, wb = unit_width(a), unit_width(b)
    if not wa or not wb or abs(wa - wb) > 1e-9:
        return f"different finger widths ({wa} vs {wb} um)"
    body_a, body_b = a.terminals.get("body"), b.terminals.get("body")
    if body_a is None or body_a != body_b:
        return f"different bulk nets ({body_a}, {body_b}); one well is one node"
    ua, ub = a.fingers * a.multipliers, b.fingers * b.multipliers
    if ua + ub > max_units:
        return f"{ua + ub} units is more than max_array_units={max_units}"
    if check_pattern and _best_row(ua, ub) is None:
        return f"no single-row common-centroid pattern for {ua} and {ub} unit(s)"
    return None


def _plan_arrays(ctx, cfg, symmetry) -> Dict[str, dict]:
    """Plan matched pairs and compatible multi-output mirror arrays.

    Reserve hinted arrays and eligible symmetry pairs first. A multi-output
    mirror needs compatible units, a shared source and a realizable pattern.
    """
    hinted = _hinted_arrays(ctx, cfg)
    if not cfg.matched_arrays or _hints_take_floorplan(cfg.hints):
        return hinted
    cands: List[Tuple[str, str, str]] = []
    taken = set()
    if symmetry and cfg.symmetric_floorplan:
        cands += [(p.left, p.right, p.origin) for p in symmetry.pairs if p.priority <= 2]
        taken = symmetry.paired_devices() | set(symmetry.on_axis)
    kinds = {d: g.kind for g in ctx.matching_groups.values() for d in g.devices}
    for cl in _cluster_devices(ctx):
        if len(cl) == 2 and not taken.intersection(cl):
            a, b = _symmetric_order(ctx, cl)  # the order a cluster is laid out in
            cands.append((a, b, kinds.get(a, "generic")))
    out: Dict[str, dict] = {}
    used = set()
    for a, b, origin in cands:
        if a in used or b in used:
            continue
        da, db = ctx.devices[a], ctx.devices[b]
        why = array_ineligible(da, db, cfg.max_array_units)
        if why:
            if (
                da.is_mos
                and db.is_mos
                and (da.fingers * da.multipliers > 1 or db.fingers * db.multipliers > 1)
            ):
                cfg.log(1, f"  [PLACEMENT] {a}/{b}: not drawn as an array — {why}")
            continue
        ua, ub = da.fingers * da.multipliers, db.fingers * db.multipliers
        score = _best_row(ua, ub)
        if cfg.array_rows == 2:
            from mg.matching.patterns import balanced_pair_2d
            from mg.matching.scoring import score_pattern

            grid = balanced_pair_2d(ua, ub)
            if not grid:
                raise ValueError(f"{a}/{b}: no two-row common centroid with {ua}:{ub} units")
            score = score_pattern("common_centroid_2d", grid)
        out[f"ARRAY_{a}_{b}"] = {
            "members": [a, b],
            "labels": {a: "A", b: "B"},
            "origin": origin,
            "units": {a: ua, b: ub},
            "score": score,
            "isolated": bool(_wants_dnwell(da, cfg) or _wants_dnwell(db, cfg)),
        }
        used.update((a, b))
    # A mirror may span more than two branches and include an on-axis
    # tail source. Never absorb a member of an independent symmetry pair.
    paired = symmetry.paired_devices() if symmetry else set()
    for group in ctx.matching_groups.values():
        names = sorted(group.devices)
        if (
            group.kind != "current_mirror"
            or not 3 <= len(names) <= 26
            or (paired | used).intersection(names)
            or cfg.array_rows != 1
        ):
            continue
        devices = [ctx.devices[n] for n in names]
        if len({d.terminals.get("source") for d in devices}) != 1:
            continue
        if any(
            array_ineligible(devices[0], d, cfg.max_array_units, check_pattern=False) for d in devices[1:]
        ):
            continue
        units = {d.name: d.fingers * d.multipliers for d in devices}
        if min(units.values()) < 2 or sum(units.values()) > cfg.max_array_units:
            continue
        from mg.matching.patterns import common_centroid_1d
        from mg.matching.scoring import score_pattern

        labels = {n: chr(65 + i) for i, n in enumerate(names)}
        grid = common_centroid_1d({labels[n]: units[n] for n in names})
        if not grid:
            continue
        if symmetry and cfg.symmetric_floorplan:
            names.sort(key=lambda n: n not in symmetry.on_axis)
        out["ARRAY_" + "_".join(names)] = dict(
            members=names,
            labels=labels,
            units=units,
            origin=group.kind,
            score=score_pattern("common_centroid_1d", grid),
            isolated=any(_wants_dnwell(d, cfg) for d in devices),
        )
        used.update(names)
    return out


def _build_array(pdk, dev: Device, row: List[str], dummies: bool, *, trim_gate_bus="none"):
    if hasattr(pdk, "mapped") and dev.model.lower() != pdk.mapped.models[dev.kind[0] + "fet"]:
        raise UnsupportedDeviceError(f"Unsupported SG13 matched MOS model {dev.model}")
    pdk = getattr(pdk, "mapped", pdk)
    key = (
        "array",
        getattr(pdk, "name", str(id(pdk))),
        dev.kind,
        tuple(row),
        round(unit_width(dev), 6),
        round(dev.length or 0.5, 6),
        bool(dummies),
        trim_gate_bus,
    )
    if key not in _DEV_CACHE:
        from mg.matching.layout import matched_row

        _DEV_CACHE[key] = matched_row(
            pdk, dev.kind, row, width=unit_width(dev), length=dev.length or 0.5,
            dummies=dummies, trim_gate_bus=trim_gate_bus,
        )
    return _DEV_CACHE[key]


def _hinted_arrays(ctx, cfg) -> Dict[str, dict]:
    """``row_pattern`` hints as arrays: the agent's exact finger sequence for
    one device pair, drawn through the same matched-row builder as the
    automatic arrays (one well, one tie ring, optional end dummies)."""
    out: Dict[str, dict] = {}
    entries = (cfg.hints or {}).get("row_pattern") or []
    if not entries:
        return out
    from mg.matching.scoring import score_pattern

    for i, e in enumerate(entries):
        ref = f"row_pattern[{i}]"
        a, b = _pattern_pair(e)
        da, db = ctx.devices[a], ctx.devices[b]
        why = array_ineligible(da, db, cfg.max_array_units, check_pattern=False)
        if why:
            raise HintError(
                "HINT_PATTERN_INVALID",
                f"{a} and {b} cannot share one interleaved row: {why}",
                f"{ref}.pattern",
            )
        label = {a: "A", b: "B"}
        seq = [label[d] for d in e["pattern"]]
        grid = [seq]
        ua, ub = da.fingers * da.multipliers, db.fingers * db.multipliers
        out[f"ARRAY_{a}_{b}"] = {
            "members": [a, b],
            "labels": dict(label),
            "origin": "row_pattern",
            "units": {a: ua, b: ub},
            "score": score_pattern("row_pattern", grid),
            "isolated": bool(_wants_dnwell(da, cfg) or _wants_dnwell(db, cfg)),
            "dummies": bool(e.get("dummies", False)),
        }
    return out


def _guard_cell(pdk, mos_kind: str, ew: float, eh: float):
    """A tie ring around an ``ew`` x ``eh`` rectangle, with one well over the
    ring and everything inside it (the matched-row recipe), centred on the
    origin. Ports: ``<N|E|S|W>_top_met_<N|E|S|W>`` from the ring."""
    pdk = getattr(pdk, "mapped", pdk)
    key = ("guard", getattr(pdk, "name", str(id(pdk))), mos_kind, round(ew, 4), round(eh, 4))
    if key not in _DEV_CACHE:
        from glayout.primitives.guardring import tapring
        from mg.matching.layout import KINDS

        _dev, _sd, tie_doping, well = KINDS[mos_kind]
        comp = Component()
        ring = comp << tapring(
            pdk,
            enclosed_rectangle=(ew, eh),
            sdlayer=tie_doping,
            horizontal_glayer="met2",
            vertical_glayer="met1",
        )
        comp.add_ports(ring.get_ports_list())
        enc = float(pdk.get_grule(well, "active_tap")["min_enclosure"])
        (x0, y0), (x1, y1) = ring.bbox
        x0, y0, x1, y1 = (float(x0) - enc, float(y0) - enc, float(x1) + enc, float(y1) + enc)
        comp.add_polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], layer=pdk.get_glayer(well))
        from mg.glayout_devices import physical_cell

        _DEV_CACHE[key] = physical_cell(pdk, comp.flatten())
    return _DEV_CACHE[key]


def _plan_guards(ctx, pdk, cfg, in_array, in_island) -> List[dict]:
    """One shared tie/guard ring per ``guard`` hint, sized from PDK rules.

    The ring is drawn after the floorplan, around the union of its devices;
    the room it needs is reserved here as padding on each member's slot.
    """
    out: List[dict] = []
    for i, g in enumerate((cfg.hints or {}).get("guard") or []):
        ref = f"guard[{i}]"
        devs = list(g["devices"])
        for d in devs:
            if d in in_array or d in in_island:
                raise HintError(
                    "HINT_GUARD_UNSUPPORTED",
                    f"{d} is drawn inside a matched array or shared island that already has its own ring",
                    f"{ref}.devices",
                )
            if _wants_dnwell(ctx.devices[d], cfg):
                raise HintError(
                    "HINT_GUARD_UNSUPPORTED",
                    f"{d} sits in its own deep n-well island, whose ring is "
                    f"its guard; a shared ring would short the islands "
                    f"(use isolation 'auto' or leave {d} out)",
                    f"{ref}.devices",
                )
        mos_kind = _KIND_OF_FET[g["kind"]]
        from mg.matching.layout import KINDS

        _dev, _sd, tie_doping, well = KINDS[mos_kind]
        sep = float(
            max(pdk.util_max_metal_seperation(), pdk.get_grule("active_diff", "active_tap")["min_separation"])
            + pdk.get_grule(tie_doping, "active_tap")["min_enclosure"]
        )
        grid = float(pdk.grid_size)
        margin = max(sep, float(g["margin"])) if "margin" in g else sep
        e0 = 10.0 * max(1.0, sep)
        probe = _guard_cell(pdk, mos_kind, e0, e0)
        (px0, py0), (px1, py1) = probe.bbox
        beyond = (float(px1) - float(px0) - float(pdk.snap_to_2xgrid(e0, return_type="float"))) / 2.0
        tap_w = max(
            float(pdk.get_grule("active_tap")["min_width"]),
            2 * float(pdk.get_grule("active_tap", "mcon")["min_enclosure"])
            + float(pdk.get_grule("mcon")["width"]),
        )
        out.append(
            {
                "name": f"HGUARD_{i + 1}",
                "ref": ref,
                "devices": devs,
                "kind": g["kind"],
                "mos_kind": mos_kind,
                "net": ctx.devices[devs[0]].terminals["body"],
                "margin_um": round(margin, 4),
                "tap_width_um": round(tap_w, 4),
                "width_requested_um": g.get("width"),
                "ext": round(margin + 4 * grid + beyond, 4),
            }
        )
    return out


def _draw_guard(ctx, top, pdk, cfg, g: dict, index: int) -> int:
    """Draw one guard ring, register it as an obstacle and give it access
    points on the bulk net so the router ties it like any other terminal."""
    from types import SimpleNamespace
    from mg.isolation import _ceil_2xgrid

    boxes = [ctx.device_bboxes[d] for d in g["devices"]]
    union = BoundingBox(
        min(b.xmin for b in boxes),
        min(b.ymin for b in boxes),
        max(b.xmax for b in boxes),
        max(b.ymax for b in boxes),
    )
    grid = float(pdk.grid_size)
    ew = _ceil_2xgrid(pdk, union.width + 2 * (g["margin_um"] + grid))
    eh = _ceil_2xgrid(pdk, union.height + 2 * (g["margin_um"] + grid))
    cell = _guard_cell(pdk, g["mos_kind"], ew, eh)
    cx, cy = union.center
    cx, cy = ctx.rules.snap(cx), ctx.rules.snap(cy)
    ref = top << cell
    ref.name = g["name"]
    ref.movex(cx).movey(cy)
    bb = BoundingBox.from_gf(ref.bbox)
    inside = set(g["devices"])
    for other, ob in ctx.device_bboxes.items():
        if other not in inside and bb.overlaps(ob):
            raise HintError(
                "HINT_GUARD_OVERLAP",
                f"the guard ring around {g['devices']} would enclose or touch {other}; "
                f"place the guarded devices side by side (order/rows hints) so no "
                f"other device lies between them",
                f"{g['ref']}.devices",
            )
    names = {"body": [f"{d}_top_met_{d}" for d in "NESW"]}
    pseudo = SimpleNamespace(name=g["name"], terminals={"body": g["net"]})
    got = harvest_access_points(ctx, pseudo, ref, cfg, names=names)
    if got == 0:
        raise HintError(
            "HINT_GUARD_UNSUPPORTED",
            f"{g['name']}: the ring exposes no access point to tie it to {g['net']}",
            g["ref"],
        )
    n_ob = harvest_obstacles(ctx, g["name"], ref, cfg)
    ctx.add_zone(Zone(kind="device_local", bbox=bb, layers=["met1", "met2"], owner=g["name"]))
    ctx.guard_rings[g["name"]] = {"devices": list(g["devices"]), "net": g["net"], "ref": ref, "bbox": bb}
    g["bbox_um"] = [round(bb.xmin, 3), round(bb.ymin, 3), round(bb.xmax, 3), round(bb.ymax, 3)]
    g["access_points"] = got
    cfg.log(
        1,
        f"  [PLACEMENT] {g['name']}: shared {g['kind']} guard ring around {g['devices']}, tied to {g['net']}",
    )
    return n_ob


def _array_entry(arr: dict) -> dict:
    """An array as it goes into the metrics: what was drawn and what it
    leaves, in microns, from the pitch the units were actually placed at."""
    from mg.matching.scoring import centroid_error, score_pattern

    grid = arr["score"].grid
    pitch = arr.get("unit_pitch_um", 1.0)
    row_pitch = arr.get("row_pitch_um", 1.0)
    scored = score_pattern(arr["score"].name, grid, pitch_x=pitch, pitch_y=row_pitch)
    return {
        "members": list(arr["members"]),
        "origin": arr["origin"],
        "units": dict(arr["units"]),
        "pattern": arr["score"].name,
        "grid": [" ".join(r) for r in grid],
        "labels": dict(arr["labels"]),
        "unit_pitch_um": round(pitch, 4),
        "dummy_gates": arr.get("dummy_gates", 0),
        "isolated": bool(arr["isolated"]),
        "row_pitch_um": arr.get("row_pitch_um"),
        "centroid_error_um": round(centroid_error(grid, pitch, row_pitch), 6),
        "second_moment_error_um2": round(scored.second_moment_error, 6),
        "linear_mismatch_per_1e-3_per_um": round(scored.linear_mismatch, 9),
        "quadratic_mismatch_per_1e-4_per_um2": round(scored.quadratic_mismatch, 9),
    }


def _report_symmetry(ctx, plan, cfg) -> None:
    """Measure the symmetry the floorplan actually produced.

    Read back from the placed bounding boxes, not from the plan: the numbers
    say what is on the layout, whichever floorplan drew it. The axis is x = 0
    unless the floorplan declared one per pair: free packing does, and so do
    rows with pairs side by side (``symmetry_local_axes``).
    """
    if not plan:
        return
    from mg.matching.scoring import pair_symmetry_error

    axes = ctx.metrics.get("symmetry_local_axes") or {}
    pair_axes = ctx.metrics.get("optimization_local_axes") or axes
    worst_axis = worst_dy = worst_size = 0.0
    separation = {}
    matching = {}
    critical_sep = 0.0
    measured = 0
    for p in plan.pairs:
        a, b = ctx.device_bboxes.get(p.left), ctx.device_bboxes.get(p.right)
        if not (a and b):
            continue
        e = pair_symmetry_error(
            (a.xmin, a.ymin, a.xmax, a.ymax),
            (b.xmin, b.ymin, b.xmax, b.ymax),
            pair_axes.get(f"{p.left}/{p.right}", 0.0),
        )
        measured += 1
        worst_axis = max(worst_axis, e["axis_offset"])
        worst_dy = max(worst_dy, e["dy"])
        worst_size = max(worst_size, e["size_mismatch"])
        # edge-to-edge distance between the two devices, in the floorplan plane
        gap = max(0.0, max(a.xmin, b.xmin) - min(a.xmax, b.xmax), max(a.ymin, b.ymin) - min(a.ymax, b.ymax))
        separation[f"{p.left}/{p.right}"] = round(gap, 3)
        if p.priority <= 2:
            critical_sep = max(critical_sep, gap)
            matching[f"{p.left}/{p.right}"] = _matching_entry(ctx, p, a, b)
        cfg.log(
            1,
            f"  [PLACEMENT] pair {p.left}/{p.right} ({p.origin}): "
            f"axis offset {e['axis_offset']:.3f}um, dy {e['dy']:.3f}um, "
            f"gap {gap:.2f}um",
        )
    axis_off = 0.0
    for d in [] if ctx.metrics.get("optimization_free_axes") else plan.on_axis:
        bb = ctx.device_bboxes.get(d)
        if bb:
            axis_off = max(axis_off, abs((bb.xmin + bb.xmax) / 2.0 - axes.get(d, 0.0)))
    ctx.metrics["symmetry_pairs"] = measured
    ctx.metrics["symmetry_on_axis"] = list(plan.on_axis)
    ctx.metrics["symmetry_axis_offset_max_um"] = round(worst_axis, 4)
    ctx.metrics["symmetry_dy_max_um"] = round(worst_dy, 4)
    ctx.metrics["symmetry_size_mismatch_max_um"] = round(worst_size, 4)
    ctx.metrics["symmetry_axis_device_offset_max_um"] = round(axis_off, 4)
    ctx.metrics["matched_pair_gap_max_um"] = round(critical_sep, 3)
    ctx.metrics["symmetry_pair_gap_um"] = separation
    ctx.metrics["matching_report"] = matching
    ctx.metrics["symmetry_plan"] = plan.as_dict()


def _matching_entry(ctx, pair, box_a, box_b) -> dict:
    """What one matched pair looks like on the layout, and what it could be.

    Each device is drawn as one block, so the distance between the two
    blocks' centres is the centroid separation a linear gradient sees. If
    each device has two or more units (fingers x multipliers) an interleaved
    array would bring the centroids together; that is reported as available,
    never as done, because the placer does not draw unit arrays yet.
    """
    from mg.matching.scoring import rank_patterns

    for arr in (ctx.metrics.get("matched_arrays") or {}).values():
        if set(arr["members"]) == {pair.left, pair.right}:
            return {
                "origin": pair.origin,
                "units_per_device": arr["units"],
                "drawn_as": f"one unit array, {arr['pattern']}: {arr['grid'][0]}",
                "centroid_distance_um": arr["centroid_error_um"],
                "interleaved_array_available": True,
                "best_pattern": arr["pattern"],
                "best_pattern_grid": arr["grid"],
            }
    dev = ctx.devices[pair.left]
    units = max(1, int(dev.fingers) * int(dev.multipliers))
    distance = math.hypot(
        (box_a.xmin + box_a.xmax - box_b.xmin - box_b.xmax) / 2.0,
        (box_a.ymin + box_a.ymax - box_b.ymin - box_b.ymax) / 2.0,
    )
    best = rank_patterns({"A": units, "B": units})[0]
    return {
        "origin": pair.origin,
        "units_per_device": units,
        "drawn_as": "one block per device, side by side",
        "centroid_distance_um": round(distance, 3),
        "interleaved_array_available": units >= 2,
        "best_pattern": best.name if units >= 2 else None,
        "best_pattern_grid": [" ".join(r) for r in best.grid] if units >= 2 else None,
    }


def _report_nwell_spacing(ctx, top, cfg) -> None:
    """Measure the n-well islands the floorplan actually produced.

    Placement reasons about device bounding boxes, but NW.2 is a rule about
    n-well polygons, and the two are not the same line. This measures the
    real geometry and records it, so the spacing claim is evidence rather
    than an assumption.

    It is also what would notice if a well-merging device generator were
    added later: the island count would drop and the spacing would stop
    applying on its own, without anyone having to remember to flip a flag.
    """
    import itertools
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    try:
        spec = tuple(ctx.pdk.get_glayer("nwell"))
    except Exception as e:  # noqa: BLE001
        cfg.log(1, f"  [PLACEMENT] n-well check skipped: no nwell layer ({e})")
        return
    # gdsfactory's by_spec mapping, the same idiom harvest_obstacles uses.
    # Reading the whole placed component (not per-ref) is deliberate: wells
    # only merge across device boundaries, which is exactly what is measured.
    polys = []
    try:
        for ref in ctx.references.values():
            by_spec = ref.get_polygons(by_spec=True)
            for pts in by_spec.get(spec, ()):
                if len(pts) >= 3:
                    polys.append(Polygon([(float(x), float(y)) for x, y in pts]))
    except Exception as e:  # noqa: BLE001
        cfg.log(1, f"  [PLACEMENT] n-well check skipped: {type(e).__name__}: {e}")
        return
    if not polys:
        cfg.log(2, "  [PLACEMENT] n-well check: no nwell geometry placed")
        return
    merged = unary_union(polys)
    islands = list(getattr(merged, "geoms", (merged,)))
    gaps = sorted(a.distance(b) for a, b in itertools.combinations(islands, 2) if a.distance(b) > 1e-9)
    ctx.metrics["nwell_islands"] = len(islands)
    if gaps:
        ctx.metrics["nwell_min_gap_um"] = round(gaps[0], 4)
    # The floor is the PLACEMENT target (1.5um), not the deck minimum
    # (1.4um): the extra 0.1um is the guard band that absorbs the difference
    # between a device bounding box and its n-well edge after grid snapping.
    floor = float(cfg.nwell_spacing)
    deck = ctx.rules.nwell_spacing()
    if len(islands) <= 1:
        cfg.log(1, "  [PLACEMENT] n-well: one island — no well-to-well spacing to rule on")
        return
    if not gaps:
        return
    worst = gaps[0]
    ctx.metrics["nwell_spacing_ok"] = bool(worst >= floor - 1e-6)
    if worst < floor - 1e-6:
        severity = "VIOLATION" if worst < deck - 1e-6 else "below target"
        cfg.log(
            0,
            f"  [PLACEMENT] n-well {severity}: {len(islands)} islands, "
            f"min gap {worst:.3f}um < {floor}um floor "
            f"(deck NW.2b_LV is {deck}um)",
        )
    else:
        cfg.log(
            1,
            f"  [PLACEMENT] n-well: {len(islands)} islands, "
            f"min gap {worst:.3f}um >= {floor}um floor "
            f"(deck NW.2b_LV {deck}um)",
        )


def clear_perimeter(ctx):
    """Remove generated terminals before rebuilding a placement attempt."""
    for net in ctx.nets.values():
        net.terminals[:] = [
            (i, t)
            for i, t in net.terminals
            if not i.startswith(("RAIL_", "PIN_", "GUARD_", "MACRO_", "DNW_BIAS_", "DNW_SUBSTRATE_"))
        ]
    ctx.macro_bbox = None
    ctx.macro_interface.clear()


def place_with_routability(
    ctx, pdk, cfg: Optional[PlacementConfig] = None, router_cfg=None, before_route=None
):
    """Placement with trial-routing feedback (§29/§30).

    Runs a trial route on the current floorplan; if nets cannot be attached,
    widens the channels and replaces, up to ``max_placement_attempts``. Merged
    rows (:mod:`mg.row_packing`) that still do not route, or that the frame and
    its pins do not fit, are given up for the one-axis rows, which start again
    from the original channels.
    Returns (component, PlacementFeedback).
    """
    from mg import row_packing

    cfg = cfg or PlacementConfig()
    channels = cfg.channel_x, cfg.channel_y
    try:
        top, feedback = _trial_routes(ctx, pdk, cfg, router_cfg, before_route)
        if feedback.clean or not row_packing.proposed(ctx):
            return top, feedback
        why = "did not route cleanly"
    except ValueError as exc:  # e.g. a pin finds no slot on the shorter edge
        if not row_packing.proposed(ctx):
            raise
        why = f"stopped with {exc}"
    record = row_packing.withdrawn(ctx.metrics["row_packing"], why)
    cfg.log(1, f"  [FEEDBACK] {record['reason']}")
    cfg.row_packing = False
    cfg.channel_x, cfg.channel_y = channels
    ctx.clear_routing()
    top, feedback = _trial_routes(ctx, pdk, cfg, router_cfg, before_route)
    ctx.metrics["row_packing"] = record
    return top, feedback


def _trial_routes(ctx, pdk, cfg, router_cfg, before_route):
    """Place and route on trial, with wider channels after each failure."""
    from mg.design_context import PlacementFeedback
    from mg.router import GridRouter, RouterConfig

    attempt = 0
    feedback = PlacementFeedback()
    top = None

    while attempt < cfg.max_placement_attempts:
        attempt += 1
        clear_perimeter(ctx)
        top = place(ctx, pdk, cfg)
        if before_route is not None:
            before_route(ctx, top)
        if not cfg.trial_route or "interactive" in cfg.hints:
            return top, feedback

        trial_cfg = router_cfg or RouterConfig(verbosity=max(0, cfg.verbosity - 1))
        trial = GridRouter(ctx, trial_cfg)
        result = trial.run()

        feedback = PlacementFeedback(
            unrouted_nets=list(result["failed"]),
            congestion_regions=(ctx.routing_congestion.hotspots(1.0) if ctx.routing_congestion else []),
            failures=list(ctx.failures),
            excessive_detours=[
                p.net
                for rn in ctx.routed_nets.values()
                for p in rn.plans
                if p.detour_factor > trial_cfg.detour_limit
            ],
        )
        cfg.log(
            1,
            f"  [FEEDBACK] attempt {attempt}: "
            f"{len(result['routed'])} routed, "
            f"{len(feedback.unrouted_nets)} unroutable, "
            f"{len(feedback.congestion_regions)} congested regions",
        )

        if feedback.clean:
            return top, feedback

        for f in feedback.failures[:5]:
            cfg.log(1, f"  [FEEDBACK] net {f.net}: {f.cause} — {f.suggested_action}")

        if attempt >= cfg.max_placement_attempts:
            break
        # placement response: open the channels the router could not get through
        cfg.channel_x = min(cfg.max_channel_x, cfg.channel_x * 1.6)
        cfg.channel_y = min(cfg.max_channel_y, cfg.channel_y * 1.5)
        cfg.log(
            1, f"  [FEEDBACK] widening channels -> x={cfg.channel_x:.1f} y={cfg.channel_y:.1f} and replacing"
        )
        ctx.clear_routing()

    return top, feedback
