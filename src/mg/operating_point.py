"""Compare like-for-like schematic and extracted DC operating points."""

from math import isfinite


def compare_op(pre, post, *, pre_bias, post_bias, threshold_mv=50.0):
    """Rank voltage changes at non-supply probes, preserving the signed error.

    Both bias dictionaries must describe the same nominal experiment. Include
    every independent stimulus and load in them. The threshold flags a probe
    for investigation, it does not establish circuit-level correctness.
    """
    required = {"pdk", "corner", "temperature_c", "supplies", "sources", "isources"}
    if not required.issubset(pre_bias) or pre_bias != post_bias or not pre_bias["supplies"]:
        raise ValueError("Missing or inconsistent DC conditions")
    if not isfinite(threshold_mv) or threshold_mv < 0:
        raise ValueError("Expected a finite non-negative threshold in mV")
    if not pre or pre.keys() != post.keys():
        raise ValueError("Expected matching DC probe sets")
    rails = {name.casefold() for name in pre_bias["supplies"]}
    result = []
    for name, before in pre.items():
        after = post[name]
        if not all(isfinite(value) for value in (before, after)):
            raise ValueError(f"Non-finite DC result for {name}")
        if name.casefold() in rails:
            continue
        delta = (after - before) * 1000
        result.append(
            dict(probe=name, pre_v=before, post_v=after, delta_mv=delta, review=abs(delta) > threshold_mv)
        )
    return sorted(result, key=lambda row: (-abs(row["delta_mv"]), row["probe"]))
