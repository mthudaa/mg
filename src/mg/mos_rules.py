"""MOS dimensions shared by netlist preflight and the standalone demo parser."""

from math import isfinite
import re


def positive_integer(value):
    return re.fullmatch(r"[1-9][0-9]*", str(value)) is not None


def dimension_issue(label, um, minimum, maximum, grid):
    """Check a physical channel dimension in microns, never snap or clamp it."""
    if not isfinite(um) or um <= 0:
        return "SIZE_RANGE", f"{label} must be finite and positive"
    if minimum is not None and um < minimum - 1e-9:
        return "SIZE_RANGE", f"{label}={um:g}um is below the minimum {minimum:g}um"
    if maximum is not None and um > maximum + 1e-9:
        return "SIZE_RANGE", f"{label}={um:g}um exceeds the model maximum {maximum:g}um"
    if um > (2**31 - 1) / 1000:
        return "SIZE_RANGE", f"{label} cannot be represented in the GDS database"
    if abs(um - round(um / grid) * grid) > 1e-9:
        return "MOS_GRID", f"{label}={um:g}um is off the {grid:g}um manufacturing grid"
    # Magic centers a channel on a grid intersection. Each half must
    # contain an integral number of grid steps or Magic enlarges the gate.
    if round(um / grid) % 2:
        return (
            "PCELL_GRID",
            f"{label}={um:g}um requires a multiple of {2 * grid:g}um for the centered MOS PCell",
        )
    return None


# Minimum gate lengths for standalone Magic variants whose simulation
# catalogues omit geometry. Profile values take precedence when available.
NATIVE_MIN_LENGTH = {
    "nfet_06v0": 0.70,
    "pfet_06v0": 0.55,
    "sky130_fd_pr__nfet_01v8_lvt": 0.15,
    "sky130_fd_pr__pfet_01v8_lvt": 0.35,
    "sky130_fd_pr__nfet_g5v0d10v5": 0.50,
    "sky130_fd_pr__pfet_g5v0d10v5": 0.50,
}
