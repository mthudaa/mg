"""Separate well domains for the Hybrid MOS core. All distances are in nm."""

import klayout.db as db


def required(spec, profile):
    """Find non-rail body connections without guessing from instance names."""
    ports = [n.upper() for n in spec["metrics"]["ports"]]
    rails = {
        kind: next((n for n in ports if n in profile.conventions[key]), None)
        for kind, key in (("nmos", "ground_names"), ("pmos", "supply_names"))
    }
    for device in spec["devices"]:
        kind = device["kind"]
        if kind in rails and len(device["nodes"]) == 4:
            # Two legal supply aliases can be distinct circuit nets.
            if device["nodes"][3].upper() != rails[kind]:
                return True
    return False


def partition(groups, weights, plans, vdd, vss):
    """Keep equal electrical levels together only inside one well domain."""
    # Only isolated NMOS wells require a separate high-side collar.
    needs_collar = any(d["nodes"][3] != vss for d in groups.get("nmos", ()))
    if not vss or (needs_collar and not vdd):
        raise ValueError("Independent NMOS bodies require named VDD and VSS pins")
    domains = {}
    for kind, devices in groups.items():
        bodies = sorted(
            {d["nodes"][3] for d in devices},
            key=lambda b: (b != vss if kind == "nmos" else b == vdd, b),
        )
        ranks = {body: index for index, body in enumerate(bodies)}
        for d in devices:
            body = d["nodes"][3]
            domains[d["name"]] = (kind, body)
            # Electrical levels lie in [-1, 1]. Leave disjoint ranges.
            weights[d["name"]] += 4 * ranks[body]
    for plan in plans:
        if "grid" in plan and len({domains[n] for n in plan["members"]}) != 1:
            raise ValueError("A common-centroid block cannot share active across different body domains")


def spacing(active, vss):
    """Reserve well clearance only between distinct guarded blocks."""

    def domain(row):
        return row.kind, row.items[0][0]["nodes"][3]

    gaps = {}
    for i, (below, above) in enumerate(zip(active, active[1:]), 1):
        if above.edge in ("top", "inner"):
            continue
        islands = sum(k == "nmos" and net != vss for k, net in (domain(below), domain(above)))
        if islands:
            # Adjacent isolated banks each have their own outer substrate tap.
            gaps[i] = 10000 if islands == 2 else 6000
        elif domain(below) != domain(above) and below.kind == above.kind:
            gaps[i] = 3000
    return gaps


def bounds(box):
    return [box.left, box.bottom, box.right, box.top]


def surround(a, ring, net, vdd, vss, connect):
    """Isolate a local NMOS P-well. The N collar and substrate have separate taps."""
    tech = a.t
    if not tech.isolation_masks:
        raise ValueError(tech.isolation_restriction or "No independent P-well in this PDK")
    pw_layer, mask = tech.isolation_masks
    if tech.well_collar_nm:
        gap, overlap, outside = tech.well_collar_nm
        opening = ring.enlarged(gap)
        deep = opening.enlarged(max(1500, overlap))
        collar = opening.enlarged(800)
        a.put(tech.nwell, db.Region(deep.enlarged(outside)) - db.Region(opening))
    else:
        # GF180 draws LVPW explicitly. The N+ contact lands in DNWELL.
        opening = ring.enlarged(650)
        deep = opening.enlarged(2600)
        collar = opening.enlarged(1300)
        a.put(pw_layer, opening)
    outer = deep.enlarged(tech.substrate_tap_nm)
    a.put(mask, deep)
    connect(vdd, collar, ring.center().y, well=True, collar=True)
    a.rings[-1]["scope"] = "bias"
    tap = connect(vss, outer, ring.center().y, perimeter=True)
    a.rings[-1]["scope"] = "substrate"
    a.islands.append(
        dict(
            body=net,
            pwell_nm=bounds(opening),
            deep_nm=bounds(deep),
            bias=vdd,
            substrate=vss,
            collar_nm=bounds(collar),
            outer_nm=bounds(outer),
        )
    )
    return tap


def verify(layout, cell, tech, isolation, guards, devices):
    """Reconstruct required well polygons and check each MOS body assignment."""
    errors = []

    def shapes(layer):
        return db.Region(cell.begin_shapes_rec(layout.layer(*layer))).merged()

    nwell, buried, pwell = db.Region(), db.Region(), db.Region()
    metal = shapes(tech.metals[1])
    contacted = shapes(tech.tap) & shapes(tech.contact) & metal
    for layer in tech.local[:2]:
        contacted &= shapes(layer)
    for guard in guards:
        frame = db.Box(*guard["bounds_nm"])
        loop = db.Region(frame.enlarged(260)) - db.Region(frame.enlarged(-260))
        if not (loop - metal).is_empty() or (loop & contacted).is_empty():
            errors.append(f"Missing body contact or broken loop on {guard['net']}")
    rings = [g for g in guards if g.get("scope") == "devices"]
    for g in rings:
        if g.get("polarity") == "pmos":
            nwell.insert(db.Box(*g["bounds_nm"]).enlarged(850))
    for info in isolation["islands"]:
        pw, dn = (db.Box(*info[k]) for k in ("pwell_nm", "deep_nm"))
        buried.insert(dn)
        if tech.well_collar_nm:
            nwell += db.Region(dn.enlarged(tech.well_collar_nm[-1])) - db.Region(pw)
        else:
            pwell.insert(pw)
        for role, net, box in (
            ("bias", info["bias"], "collar_nm"),
            ("substrate", info["substrate"], "outer_nm"),
        ):
            if not any(
                g.get("scope") == role and g["net"] == net and g["bounds_nm"] == info[box] for g in guards
            ):
                errors.append(f"Missing {role} contact for {info['body']}")
    if not (nwell ^ shapes(tech.nwell)).is_empty():
        errors.append("N-well mask differs from body domains")
    if tech.isolation_masks and not (buried ^ shapes(tech.isolation_masks[1])).is_empty():
        errors.append("Deep N-well mask differs from body domains")
    if (
        tech.isolation_masks
        and tech.isolation_masks[0]
        and not (pwell ^ shapes(tech.isolation_masks[0])).is_empty()
    ):
        errors.append("P-well mask differs from body domains")
    for uid, d in devices.items():
        if d["kind"] not in ("nmos", "pmos"):
            continue
        center = db.Point(*d["center_nm"])
        bulk = d["terminals"]["B"]
        if not any(
            g["net"] == bulk and g.get("polarity") == d["kind"] and db.Box(*g["bounds_nm"]).contains(center)
            for g in rings
        ):
            errors.append(f"{uid} missing its own contacted body")
        if d["kind"] == "nmos" and bulk != isolation["substrate"]:
            if not any(
                x["body"] == bulk and db.Box(*x["pwell_nm"]).contains(center) for x in isolation["islands"]
            ):
                errors.append(f"{uid} outside its assigned isolated P-well")
    return errors
