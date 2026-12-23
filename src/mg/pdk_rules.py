"""
@Owner: Huda (Lead Analog / Mixed-Signal Designer)
@Role: Analog Layout Strategist
@Responsibility: Centralised PDK design-rule abstraction.

Wraps a glayout ``MappedPDK`` so that placement, routing and verification
never hardcode GDS layer numbers, metal widths, spacings, via sizes or
enclosures.  Every value returned here comes from the PDK itself
(``get_glayer`` / ``get_grule`` / ``grid_size``); nothing is invented.

This module deliberately *wraps* rather than *duplicates* the PDK: if
glayout already knows a rule we ask it, and we only supply a documented
fallback when the PDK genuinely has no rule for the query.
"""

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# Routing metal stack, bottom → top.  Names are glayout glayer names; the
# concrete GDS layers are resolved from the PDK at runtime.
DEFAULT_METALS = ["met1", "met2", "met3", "met4", "met5"]

# Via glayer between consecutive metals (index i connects METALS[i] → METALS[i+1]).
DEFAULT_VIAS = ["via1", "via2", "via3", "via4"]

# Index by physical metal number, never by position in a routing subset.
DEFAULT_DIRECTIONS = {f"met{i}": "V" if i % 2 else "H" for i in range(1, 7)}


#: Rules the foundry deck enforces but glayout's ``get_grule`` under-reports.
#:
#: glayout returns min_width 0.28 / min_separation 0.30 for *every* GF180
#: metal, including the top one.  The foundry decks do not agree: the thick
#: top metal has its own, larger rules, and both sign-off engines enforce
#: them --
#:
#:     libs.tech/klayout/tech/drc/rule_decks/metaltop.rb   MT.1 / MT.2a / MT.4
#:     libs.tech/magic/gf180mcuD-drc.tech (included by       "width *m5,rm5 440"
#:       gf180mcuD.tech since open_pdks 2fdf40d5)            "spacing allm5,obsm5 ... 460"
#:
#: which metaltop branch applies is set by the PDK variant's MetalTop
#: thickness (options.rb: A=30K, B/D=11K, C/E/F=9K), and 9K and 11K carry the
#: same numbers.  Routing on the top metal at 0.28um is therefore a
#: guaranteed MT.1 violation -- latent for as long as the router only ever
#: put wide power rails up there, and immediate as soon as a signal net used
#: it.  Trusting the PDK object is the right default; where the shipped deck
#: contradicts it, the deck wins, because the deck is what signs the design
#: off.  ``tests/test_router_synthetic.py`` re-reads the deck sources and
#: fails if these numbers drift away from them.
TOP_METAL_RULES = {
    "6K": {"min_width": 0.36, "min_spacing": 0.38, "min_area": 0.5625},
    "9K": {"min_width": 0.44, "min_spacing": 0.46, "min_area": 0.5625},
    "11K": {"min_width": 0.44, "min_spacing": 0.46, "min_area": 0.5625},
    "30K": {"min_width": 0.44, "min_spacing": 0.46, "min_area": 0.5625},
}

#: PDK variant -> (MetalTop thickness, number of metal levels), from the
#: deck's own options.rb table.  The top metal is ``met<metal_level>``.
GF180_VARIANTS = {
    "gf180mcua": ("30K", 3),
    "gf180mcub": ("11K", 4),
    "gf180mcuc": ("9K", 5),
    "gf180mcud": ("11K", 5),
    "gf180mcue": ("9K", 6),
    "gf180mcuf": ("9K", 6),
}


def _pdk_variant(pdk) -> str:
    """Which GF180 variant is in play: ``gf180mcuD``, ``gf180mcuC``, ...

    The glayout PDK object only calls itself ``gf180`` — it does not carry
    the variant, and the variant is what selects the MetalTop thickness and
    therefore the top-metal rules.  ``$PDK`` is where the rest of the flow
    (Magic techfile, netgen setup, KLayout deck variant switch) already
    reads it from, so it is read from there here too rather than guessed.
    """
    name = (getattr(pdk, "name", "") or "").lower()
    if name in GF180_VARIANTS:
        return name
    if name.startswith("gf180"):
        import os

        env = (os.environ.get("PDK") or "").lower()
        if env in GF180_VARIANTS:
            return env
        return "gf180mcud"  # project default, see AGENTS.md
    return name


#: Per-process rule constants that used to be GF180 literals scattered over
#: the placer and the LVS driver. Keys are the rule *family* (``pdk_family``).
#:
#: gf180
#:   nwell_space_*: shipped KLayout deck, rule_decks/nwell.rb.
#:   nwell_placement_floor: the deck's 1.4 um plus a 0.1 um guard band.
#:   default_length: the fallback drawn L when a device carries none.
#: sky130
#:   nwell_space_*: Magic sky130A.tech ``spacing allnwell allnwell 1270``
#:   (nwell.2a); one value, wells that touch merge instead.
#:   nwell_placement_floor: 1.27 um plus the same 0.1 um guard band.
#:   default_length: nfet_01v8/pfet_01v8 lmin = 0.15 um in the model bins
#:   (sky130_fd_pr__nfet_01v8.pm3.spice) and ``width allpoly 150`` in the
#:   Magic tech.
#:   lvs_strip_permute_default: True -- stripped as for GF180. Measured on
#:   the three MOS-only reference designs: LVS matches both with and without
#:   it, so nothing here needs it kept; the sky130 setup file still permutes
#:   its own resistor/capacitor/MOS classes explicitly.
#:   deep_nwell_isolation: False -- the MG sky130 path has no isolated-NMOS
#:   generator, so a request for one is refused rather than ignored.
PDK_RULE_CONSTANTS: Dict[str, Dict[str, object]] = {
    "sg13": {
        "nwell_space_equipotential": 1.2,
        "nwell_space_different": 1.2,
        "nwell_placement_floor": 1.4,
        "default_length": 0.5,
        "deep_nwell_isolation": False,
        "lvs_strip_permute_default": True,
    },
    "gf180": {
        "nwell_space_equipotential": 0.6,
        "nwell_space_different": 1.4,
        "nwell_placement_floor": 1.5,
        "default_length": 0.5,
        "deep_nwell_isolation": True,
        "lvs_strip_permute_default": True,
    },
    "sky130": {
        "nwell_space_equipotential": 1.27,
        "nwell_space_different": 1.27,
        "nwell_placement_floor": 1.37,
        "default_length": 0.15,
        "deep_nwell_isolation": False,
        "lvs_strip_permute_default": True,
    },
}


def pdk_family(pdk) -> Optional[str]:
    """``"gf180"``, ``"sky130"``, ``"sg13"`` or ``None`` for a PDK profile, a variant or
    family name (``sky130A``, ``gf180mcuD``) or a glayout PDK object.

    Anything unrecognised returns ``None``; ``pdk_constant`` then keeps the
    GF180 value, which is what every caller did before this table existed.
    """
    fam = getattr(pdk, "family", None)
    name = fam if isinstance(fam, str) else (pdk if isinstance(pdk, str) else getattr(pdk, "name", ""))
    name = (name or "").lower() if isinstance(name, str) else ""
    if name.startswith("ihp-sg13"):
        return "sg13"
    for family in PDK_RULE_CONSTANTS:
        if name.startswith(family):
            return family
    return None


def pdk_constant(pdk, key: str):
    """Rule constant ``key`` for ``pdk``; GF180's value for an unknown PDK."""
    return PDK_RULE_CONSTANTS[pdk_family(pdk) or "gf180"][key]


#: sky130A deck rules live in ``pdks/sky130A.json`` ("rules"), with the rule ID
#: beside each value.  glayer name -> physical layer -> rules, from
#: libs.tech/klayout/drc/sky130A_mr.drc (Magic sky130A.tech agrees):
#:
#:   met1 = li1   width 0.17 li.1 | space 0.17 li.3 | area 0.0561 li.6
#:   met2 = met1  width 0.14 m1.1 | space 0.14 m1.2 | area 0.083  m1.6
#:   met3 = met2  width 0.14 m2.1 | space 0.14 m2.2 | area 0.0676 m2.6
#:   met4 = met3  width 0.30 m3.1 | space 0.30 m3.2 | area 0.24   m3.6
#:   met5 = met4  width 0.30 m4.1 | space 0.30 m4.2 | area 0.24   m4.4a
#:   (spacing to/from a >3um-wide wire is 0.28/0.28/0.40/0.40: m1.3ab, m2.3ab,
#:   m3.3cd, m4.5ab -- gLayout's own separations already cover those)
#:   cuts: mcon 0.17/0.19 (ct.1_a, ct.2), via 0.15/0.17 (via.1a_a, via.2),
#:   via2 0.20/0.20 (via2.1a_a, via2.2), via3 0.20/0.20 (via3.1_a, via3.2)
#:
#: ``min_area`` is the one number gLayout does not report for any layer.
def _profile_for(pdk):
    """The PDK profile (``mg.pdk_profile``) for a glayout PDK object or name,
    or ``None`` when the family has no profile carrying deck rules.

    Only a profile with a ``rules`` table changes what ``PDKRules`` reports,
    so GF180 -- whose rules come from glayout plus ``TOP_METAL_RULES`` --
    is untouched.
    """
    fam = pdk_family(pdk)
    if fam is None:
        return None
    try:
        from mg import pdk_profile

        prof = pdk_profile.family_default(fam)
    except Exception:
        return None
    return prof if prof.data.get("rules") else None


def top_metal_rules(pdk_name: str) -> Tuple[Optional[str], Optional[dict]]:
    """``(top metal glayer name, its deck rules)`` for a GF180 variant.

    Returns ``(None, None)`` for a PDK this table does not describe, so a
    non-GF180 flow keeps whatever its own PDK object reports.
    """
    entry = GF180_VARIANTS.get((pdk_name or "").lower())
    if entry is None:
        return None, None
    thickness, levels = entry
    return f"met{levels}", TOP_METAL_RULES.get(thickness)


@dataclass
class LayerInfo:
    """Everything the router needs to know about one routing metal."""

    name: str
    gds_layer: int
    gds_datatype: int
    min_width: float
    min_spacing: float
    direction: str  # "H" | "V"
    index: int  # position in the metal stack, 0 = met1
    #: Minimum polygon area, 0 when the deck states no area rule for the
    #: layer.  Only the top metal carries one in GF180 (MT.4).
    min_area: float = 0.0

    @property
    def layer_tuple(self) -> Tuple[int, int]:
        return (self.gds_layer, self.gds_datatype)


@dataclass
class ViaInfo:
    """Everything the router needs to know about one via cut layer."""

    name: str
    lower: str
    upper: str
    cut_width: float
    cut_spacing: float
    enclosure_lower: float
    enclosure_upper: float

    def min_pad(self) -> float:
        """Smallest legal metal pad width around this via (both directions)."""
        return self.cut_width + 2.0 * max(self.enclosure_lower, self.enclosure_upper)


class PDKRules:
    """Design-rule facade over a glayout MappedPDK.

    All queries are cached, because ``get_grule`` is a pydantic-validated
    call and the router asks for the same rules thousands of times.
    """

    def __init__(
        self,
        pdk,
        metals: Optional[List[str]] = None,
        vias: Optional[List[str]] = None,
        directions: Optional[Dict[str, str]] = None,
    ):
        self.pdk = pdk
        self.metals = list(metals or getattr(pdk, "routing_metals", DEFAULT_METALS))
        self.vias = list(vias or DEFAULT_VIAS)
        self._directions = dict(directions or {})
        if any(axis not in ("H", "V") for axis in self._directions.values()):
            raise ValueError("metal directions must be H or V")
        self._layer_cache: Dict[str, LayerInfo] = {}
        self._via_cache: Dict[str, ViaInfo] = {}
        self._explicit = frozenset()
        self._top_metal, self._top_rules = top_metal_rules(_pdk_variant(pdk))
        self._profile = _profile_for(pdk)
        self._deck_metals = self._profile.layer_rules if self._profile else {}
        self._deck_vias = self._profile.via_rules if self._profile else {}
        self._build()

    @property
    def local_only_layers(self) -> List[str]:
        """glayer names the profile reserves for short device-local wiring
        (sky130 li1). Empty for a PDK without such a layer, i.e. GF180."""
        if not self._profile:
            return []
        return list(self._profile.routing_policy.get("local_only_layers", []))

    # ── construction ────────────────────────────────────────────────
    def _grule(self, a, b=None) -> dict:
        try:
            return self.pdk.get_grule(a, b) if b else self.pdk.get_grule(a)
        except Exception:
            return {}

    def _build(self):
        for i, m in enumerate(self.metals):
            try:
                gds = self.pdk.get_glayer(m)
            except Exception:
                continue
            r = self._grule(m)
            width = float(r.get("min_width", 0.28))
            spacing = float(r.get("min_separation", 0.3))
            area = 0.0
            # Where the shipped DRC deck is stricter than the PDK object, the
            # deck wins — it is what signs the design off (see TOP_METAL_RULES).
            if m == self._top_metal and self._top_rules:
                width = max(width, float(self._top_rules["min_width"]))
                spacing = max(spacing, float(self._top_rules["min_spacing"]))
                area = float(self._top_rules.get("min_area", 0.0))
            # A PDK profile that carries deck rules (sky130A: sky130A_mr.drc)
            # is held to them the same way: never below the deck, and the
            # min-area rule, which gLayout does not report, comes from it.
            deck = self._deck_metals.get(m)
            if deck:
                width = max(width, float(deck["min_width"]))
                spacing = max(spacing, float(deck["min_spacing"]))
                area = max(area, float(deck.get("min_area", 0.0)))
            physical = self._profile.physical_layer(m) if self._profile else m
            # sky130A met1 is local interconnect, outside the numbered stack.
            axis = DEFAULT_DIRECTIONS.get(physical, "H")
            self._layer_cache[m] = LayerInfo(
                name=m,
                gds_layer=int(gds[0]),
                gds_datatype=int(gds[1]) if len(gds) > 1 else 0,
                min_width=width,
                min_spacing=spacing,
                min_area=area,
                direction=self._directions.get(m, axis),
                index=i,
            )
        for i, v in enumerate(self.vias):
            if i + 1 >= len(self.metals):
                break
            lower, upper = self.metals[i], self.metals[i + 1]
            r = self._grule(v)
            if not r:
                continue
            info = ViaInfo(
                name=v,
                lower=lower,
                upper=upper,
                cut_width=float(r.get("width", 0.26)),
                cut_spacing=float(r.get("min_separation", 0.36)),
                enclosure_lower=float(self._grule(v, lower).get("min_enclosure", 0.12)),
                enclosure_upper=float(self._grule(v, upper).get("min_enclosure", 0.12)),
            )
            deck = self._deck_vias.get(v)
            if deck:
                info.cut_width = max(info.cut_width, float(deck["cut_width"]))
                info.cut_spacing = max(info.cut_spacing, float(deck["cut_spacing"]))
                info.enclosure_lower = max(info.enclosure_lower, float(deck["enclosure_lower"]))
                info.enclosure_upper = max(info.enclosure_upper, float(deck["enclosure_upper"]))
            self._via_cache[v] = info

    # ── layer queries ───────────────────────────────────────────────
    def layer(self, name: str) -> LayerInfo:
        if name not in self._layer_cache:
            raise KeyError(f"{name!r} is not a routing metal in this PDK (known: {list(self._layer_cache)})")
        return self._layer_cache[name]

    def has_layer(self, name: str) -> bool:
        return name in self._layer_cache

    def layer_tuple(self, name: str) -> Tuple[int, int]:
        return self.layer(name).layer_tuple

    def gds_layer(self, name: str) -> int:
        return self.layer(name).gds_layer

    def name_of_gds(self, gds_layer: int, datatype: Optional[int] = None) -> Optional[str]:
        """The routing-metal name of a GDS layer, or None.

        With a ``datatype`` the match is exact. In sky130 metal, via cut and
        pin share a layer number (met1 68/20, via 68/44, pin 68/16), so
        matching on the number alone counted every via cut as met1 metal —
        a false SHORT in the internal checker. gf180 metals are all
        datatype 0, so its behaviour is unchanged.
        """
        for n, li in self._layer_cache.items():
            if li.gds_layer != gds_layer:
                continue
            if datatype is None or tuple(li.layer_tuple)[1] == datatype:
                return n
        return None

    def min_width(self, layer: str) -> float:
        return self.layer(layer).min_width

    def min_area(self, layer: str) -> float:
        """Minimum polygon area for a layer; 0 when the deck states none."""
        return self.layer(layer).min_area

    def min_spacing(self, layer: str, other_layer: Optional[str] = None) -> float:
        """Same-layer spacing.  Different metals never interact laterally,
        so a cross-layer query returns 0."""
        if other_layer is not None and other_layer != layer:
            return 0.0
        return self.layer(layer).min_spacing

    def preferred_direction(self, layer: str) -> str:
        return self.layer(layer).direction

    def routing_width(self, layer: str, multiplier: float = 1.0) -> float:
        """Default conductor width for a layer: min_width, optionally widened."""
        return self.snap(self.layer(layer).min_width * multiplier)

    # ── via queries ─────────────────────────────────────────────────
    def via_between(self, lower: str, upper: str) -> Optional[ViaInfo]:
        """The single via cut directly connecting two adjacent metals."""
        for v in self._via_cache.values():
            if (v.lower, v.upper) == (lower, upper) or (v.lower, v.upper) == (upper, lower):
                return v
        return None

    def via_stack_between(self, lower: str, upper: str) -> List[ViaInfo]:
        """All via cuts traversed when stacking from ``lower`` to ``upper``."""
        if lower == upper:
            return []
        li, ui = self.layer(lower).index, self.layer(upper).index
        lo, hi = min(li, ui), max(li, ui)
        out = []
        for i in range(lo, hi):
            v = self.via_between(self.metals[i], self.metals[i + 1])
            if v:
                out.append(v)
        return out

    def via_spacing(self, via: ViaInfo) -> float:
        return via.cut_spacing

    def via_enclosure(self, via: ViaInfo, layer: str) -> float:
        if layer == via.lower:
            return via.enclosure_lower
        if layer == via.upper:
            return via.enclosure_upper
        return max(via.enclosure_lower, via.enclosure_upper)

    def explicit_stack(self, lower, upper):
        """A resized pad must be drawn from the same rules used in search."""
        return (
            any(c.name in self._explicit for c in self.via_stack_between(lower, upper))
            if self._explicit
            else False
        )

    def with_deck_pads(self):
        """Return independent via geometry for explicit directional routing.

        Some PCell stacks reserve large convenience pads (e.g. SKY via2).
        Draw a single cut with symmetric enclosure, rounding up to the
        manufacturing grid. Meet minimum polygon area even on isolated pads.
        Never mutate the cached PCell rules used by other layouts.
        """
        import copy
        import math

        rules = copy.copy(self)
        rules._via_cache = self._via_cache.copy()
        grid = self.manufacturing_grid()
        explicit = set()
        for name, via in self._via_cache.items():
            deck = self._deck_vias.get(name)
            if not deck or via.lower in self.local_only_layers:
                continue
            pad = max(max(self.min_width(k), math.sqrt(self.min_area(k))) for k in (via.lower, via.upper))
            enclosure = max((pad - via.cut_width) / 2, deck['enclosure_lower'], deck['enclosure_upper'])
            enclosure = math.ceil(enclosure / grid - 1e-9) * grid
            if via.min_pad() <= via.cut_width + 2 * enclosure:
                continue
            rules._via_cache[name] = ViaInfo(
                name, via.lower, via.upper, via.cut_width, via.cut_spacing, enclosure, enclosure
            )
            explicit.add(name)
        rules._explicit = frozenset(explicit)
        return rules

    def via_footprint(self, lower: str, upper: str) -> float:
        """Worst-case metal pad size needed for a stack from lower→upper.

        Used by the router to reserve occupancy on *every* metal the stack
        passes through, which is what prevents two different nets dropping
        overlapping via stacks onto the same spot.
        """
        stack = self.via_stack_between(lower, upper)
        if not stack:
            return self.min_width(lower)
        return max(v.min_pad() for v in stack)

    def layers_traversed(self, lower: str, upper: str) -> List[str]:
        """Every metal a via stack from lower→upper occupies, inclusive."""
        li, ui = self.layer(lower).index, self.layer(upper).index
        lo, hi = min(li, ui), max(li, ui)
        return self.metals[lo : hi + 1]

    # ── grid ────────────────────────────────────────────────────────
    def manufacturing_grid(self) -> float:
        return float(getattr(self.pdk, "grid_size", 0.005) or 0.005)

    def snap_grid(self) -> float:
        """The grid every emitted coordinate is placed on (§54).

        Deliberately 2x the manufacturing grid, because the output stage runs
        gLayout's ``component_snap_to_grid`` which snaps to 2x.  Emitting
        coordinates on the 1x grid means that final snap can move the two
        edges of a wire in opposite directions and turn a legal 0.28um
        conductor into an illegal 0.27um one — Magic reported exactly that as
        "Metal3 width < 0.28um".  Placing geometry on the coarser grid to
        begin with makes the final snap a no-op.
        """
        return 2.0 * self.manufacturing_grid()

    def snap(self, value: float) -> float:
        """Snap one coordinate to the output grid (§54)."""
        g = self.snap_grid()
        return round(round(value / g) * g, 6)

    def snap_xy(self, x: float, y: float) -> Tuple[float, float]:
        return self.snap(x), self.snap(y)

    # ── misc ────────────────────────────────────────────────────────
    #: GF180 n-well spacing, from the shipped KLayout deck
    #: (rule_decks/nwell.rb): ``conn_space(nwell, 0.6, 1.4, euclidian)``.
    #: The deck picks between the two by EXTRACTED CONNECTIVITY -- it builds
    #: nets and filters same-net pairs -- so two wells tied to the same
    #: supply are checked at 0.6um and two isolated wells at 1.4um.
    NWELL_SPACE_EQUIPOTENTIAL = 0.6  # NW.2a_LV
    NWELL_SPACE_DIFFERENT = 1.4  # NW.2b_LV

    def nwell_spacing(self, equipotential: bool = False) -> float:
        """Minimum n-well to n-well spacing, in microns.

        ``equipotential`` selects NW.2a (wells that are electrically joined)
        over NW.2b (wells that are not). Placement cannot know whether the
        supply will actually reach a tap, so it should assume the
        conservative value unless the wells are genuinely shared -- see
        ``PlacementConfig.nwell_spacing``.
        """
        if equipotential:
            # The deck is authoritative here. glayout reports a single
            # nwell min_separation (1.4um, the different-potential number),
            # so max()-ing against it would force 1.4 on wells that are
            # electrically joined and legal at 0.6.
            return float(pdk_constant(self.pdk, "nwell_space_equipotential"))
        pdk_value = float(self._grule("nwell").get("min_separation", 0.0) or 0.0)
        return max(pdk_value, float(pdk_constant(self.pdk, "nwell_space_different")))

    def dnwell_spacing(self) -> float:
        """Clearance a deep n-well needs from neighbouring wells.

        Takes the largest of the PDK's relevant rules so one number is safe
        for floorplanning: DNW-to-DNW separation, and the p-well and n-well
        enclosure/separation requirements around it.
        """
        vals = []
        for a, b in (("dnwell", None), ("dnwell", "pwell"), ("dnwell", "nwell")):
            r = self._grule(a, b) if b else self._grule(a)
            for k in ("min_separation", "min_enclosure"):
                if k in r:
                    vals.append(float(r[k]))
        return max(vals) if vals else 5.5

    def has_dnwell(self) -> bool:
        return bool(self._grule("dnwell"))

    def max_metal_separation(self) -> float:
        try:
            return float(self.pdk.util_max_metal_seperation())
        except Exception:
            return max(li.min_spacing for li in self._layer_cache.values())

    def summary(self) -> str:
        lines = [f"PDKRules({getattr(self.pdk, 'name', '?')}) grid={self.manufacturing_grid()}"]
        for m in self.metals:
            if m in self._layer_cache:
                li = self._layer_cache[m]
                lines.append(
                    f"  {li.name:5s} gds={li.gds_layer:3d} w>={li.min_width:.3f} "
                    f"s>={li.min_spacing:.3f} dir={li.direction}"
                )
        for v in self._via_cache.values():
            lines.append(
                f"  {v.name:5s} {v.lower}->{v.upper} cut={v.cut_width:.3f} "
                f"sep={v.cut_spacing:.3f} enc={v.enclosure_lower:.3f}/{v.enclosure_upper:.3f}"
            )
        return "\n".join(lines)


_RULES_CACHE: Dict[int, PDKRules] = {}


def get_rules(pdk) -> PDKRules:
    """Cached PDKRules for a given MappedPDK instance."""
    key = id(pdk)
    if key not in _RULES_CACHE:
        _RULES_CACHE[key] = PDKRules(pdk)
    return _RULES_CACHE[key]
