"""Explicit, first-order passive synthesis for technology ports.

Input dimensions describe a target area (MIM) or number of squares (poly).
The returned array is a new schematic. It needs its own LVS and simulation.
Never substitute it for a supplied reference during verification.
"""

from dataclasses import dataclass
from math import ceil, isfinite, sqrt


@dataclass(frozen=True)
class PassiveArray:
    model: str
    width_um: float
    length_um: float
    series: int
    parallel: int
    relative_error: float

    def instances(self, name, nodes):
        """Generate explicit units, including all resistor substrate terminals."""
        resistor = self.model == "rhigh"
        if len(nodes) != (3 if resistor else 2):
            raise ValueError("Unexpected terminal count for " + self.model)
        prefix = self.model.startswith("cap_mim_")
        w, l = ("c_width", "c_length") if prefix else ("w", "l")
        params = f"{w}={self.width_um:g}u {l}={self.length_um:g}u"
        for branch in range(self.parallel):
            a = nodes[0]
            for segment in range(self.series):
                uid = f"{name}_p{branch}s{segment}"
                b = nodes[1] if segment + 1 == self.series else "mid_" + uid
                yield " ".join([uid, a, b, *nodes[2:], self.model, params])
                a = b


def plan_units(pdk, model, width_um, length_um, *, tolerance=0.001):
    """Find legal 10 nm units with at most the requested fractional error.

    Return None for a target already inside the supported size window.
    Only the selected physical primitives are supported. Area does not model
    fringe capacitance, and sheet resistance ignores contact resistance.
    """
    if not all(isfinite(v) and v > 0 for v in (width_um, length_um)) or not 0 <= tolerance < 1:
        raise ValueError("Expected positive finite dimensions and tolerance in [0, 1)")
    w, l = width_um, length_um
    if (pdk, model) == ("ihp-sg13g2", "cap_cmim"):
        # Keep lead enclosures inside the unslotted Metal6 limit (Slt.c).
        low, high = 2, 28
    elif (pdk, model) == ("gf180mcuD", "cap_mim_2f0_m4m5_noshield"):
        low, high = 5, 30
    elif pdk in ("ihp-sg13g2", "ihp-sg13cmos5l") and model == "rhigh":
        low, high = 0.5, 100
    else:
        raise ValueError(f"No passive unit policy for {model} on {pdk}")
    if min(w, l) >= low and max(w, l) <= high and all(abs(v * 100 - round(v * 100)) < 1e-7 for v in (w, l)):
        return None
    resistor = model == "rhigh"
    target = l / w if resistor else l * w
    if not isfinite(target) or target <= 0:
        raise ValueError("Target outside representable range")
    minimum = low / high if resistor else low * low
    maximum = high / low if resistor else high * high
    if resistor:
        series = max(1, ceil(target / maximum))
        parallel = max(1, ceil(minimum / target))
        unit = target * parallel / series
        ideal = min(w, high / unit)
    else:
        series = max(1, ceil(minimum / target))
        parallel = max(1, ceil(target / maximum))
        unit = target * series / parallel
        ideal = sqrt(unit)
    # Prefer compact nearly square MIM plates and minimal resistor width
    # changes, then minimize quantization error within that pitch.
    options = []
    for ticks in range(round(low * 100), round(high * 100) + 1):
        width = ticks / 100
        length = round(unit * width if resistor else unit / width, 2)
        if low <= length <= high:
            estimate = length / width if resistor else length * width
            error = estimate / unit - 1
            if abs(error) <= tolerance:
                options.append((abs(width - ideal), abs(error), width, length, error))
    if not options:
        raise ValueError(f"Cannot meet {model} sizing tolerance on a 10 nm grid")
    _, _, width, length, error = min(options)
    return PassiveArray(model, width, length, series, parallel, error)
