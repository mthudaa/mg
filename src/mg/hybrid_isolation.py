"""Adapter for a common deep-Nwell surrounding a complementary MOS core."""

import klayout.db as db


def _device_bounds(group, terminals, tech, *, rail_edge=False):
    from mg.hybrid import _guard_bounds

    gates = [y for uid, _, _, _, y in terminals if uid.endswith(".G") and uid[:-2] in group]
    device, ring = _guard_bounds(group.values(), tech, gates)
    if rail_edge:
        # In column and matched banks the outward edge carries the via
        # stacks feeding the rail, 1.3 um from the terminal diffusion.
        if next(iter(group.values()))["kind"] == "nmos":
            ring.bottom = device.bottom - 1300
        else:
            ring.top = device.top + 1300
    return device, ring


def _bank_guards(a, ground, supply):
    """Close pre-routed column and matched banks around devices and local gate pads."""
    for kind, net in (("nmos", ground), ("pmos", supply)):
        group = {k: d for k, d in a.devices.items() if d["kind"] == kind}
        device, ring = _device_bounds(group, a.terminals, a.t, rail_edge=True)
        a.ring(net, ring, kind == "pmos")
        a.rings[-1].update(
            scope="devices",
            rows=sorted({d["row"] for d in group.values()}),
            device_bounds_nm=[device.left, device.bottom, device.right, device.top],
        )


def _extent(boxes):
    result = db.Box()
    for b in boxes:
        result += b
    return result


def _well_bounds(tech, p_banks, n_banks):
    """Each polarity may have multiple contacted M1 loops in its shared well."""
    nwell = _extent(n_banks).enlarged(850)
    if tech.well_collar_nm:
        clearance, inside, _ = tech.well_collar_nm
        pwell = _extent(p_banks).enlarged(clearance)
        if pwell.top > nwell.bottom:
            raise ValueError("Insufficient separation between isolated body banks")
        return pwell, (pwell + nwell).enlarged(inside)
    pwell = _extent(p_banks).enlarged(650)
    return pwell, pwell.enlarged(2600) + nwell.enlarged(800)


def enclose(a, dims, matches):
    # One isolated p-well for the NMOS bank and an already contacted
    # PMOS N-well tied to VDD inside the same deep well.
    ground = next(n for n, (_, use, _) in a.pins.items() if use == "GROUND")
    supply = next(n for n, (_, use, _) in a.pins.items() if use == "POWER")
    if not a.rings:
        _bank_guards(a, ground, supply)
    p_banks = [db.Box(*r["bounds_nm"]) for r in a.rings if r["net"] == ground]
    n_banks = [db.Box(*r["bounds_nm"]) for r in a.rings if r["net"] == supply]
    if not p_banks or not n_banks:
        raise ValueError("Deep well requires a contacted body ring for each polarity")
    pwell, deep = _well_bounds(a.t, p_banks, n_banks)
    if a.t.well_collar_nm:
        outside = a.t.well_collar_nm[-1]
        a.put(a.t.nwell, db.Region(deep.enlarged(outside)) - db.Region(pwell))
    else:
        a.put(a.t.isolation_masks[0], pwell)
    a.put(a.t.isolation_masks[1], deep)
    # Metal above M1 may leave the isolation island. Only the macro boundary
    # encloses both the island and the original pin/routing canvas.
    outer = deep.enlarged(a.t.substrate_tap_nm)
    a.ring(ground, outer, perimeter=True)
    a.rings[-1]["scope"] = "substrate"
    bottom = min(p_banks, key=lambda b: b.bottom)
    for x in (bottom.left, bottom.right):
        a.wire(ground, 1, x, bottom.bottom, outer.bottom)
    outline = db.Box(0, 0, *dims) + outer.enlarged(650)
    dx, dy = -outline.left, -outline.bottom
    move = translate_array(a, matches, dx, dy)
    w, h = outline.width(), outline.height()
    return [w, h], dict(
        effective="unified_dnwell",
        contains_dnwell=True,
        deep_layer=list(a.t.isolation_masks[1]),
        pwell_nm=move([pwell.left, pwell.bottom, pwell.right, pwell.top]),
        deep_nm=move([deep.left, deep.bottom, deep.right, deep.top]),
        bias=supply,
        substrate=ground,
    )


def translate_array(a, matches, dx, dy):
    """Translate geometry and the placement and routing evidence together."""
    a.cell.transform(db.Trans(dx, dy))

    return remap_coordinates(a, matches, dx, lambda y: y + dy)


def remap_coordinates(a, matches, dx, move_y):
    """Keep the physical snapshot aligned with translated or compacted geometry."""

    def move(values):
        return [move_y(v) if i % 2 else v + dx for i, v in enumerate(values)]

    for d in a.devices.values():
        d["center_nm"] = move(d["center_nm"])
        d["x"] += dx / 1000
        d["y"] = move_y(round(d["y"] * 1000)) / 1000
    for r in a.rings:
        r["bounds_nm"] = move(r["bounds_nm"])
        if "device_bounds_nm" in r:
            r["device_bounds_nm"] = move(r["device_bounds_nm"])
    for d in a.shared:
        d["center_nm"] = move(d["center_nm"])
    for m in matches:
        m["centroids_nm"] = [move(pt) for pt in m["centroids_nm"]]
        if m.get("role") in ("series_resistor", "matched_resistor"):
            from mg.resistor_array import moments

            m["moment_sums"] = moments(
                [[a.devices[n + "[0]"]["center_nm"] for n in group] for group in m["unit_groups"]], m["order"]
            )
    for r in a.routes:
        for key in ("start_nm", "end_nm"):
            r[key] = move(r[key])
    for n, (direction, use, box) in a.pins.items():
        a.pins[n] = (direction, use, box.moved(dx, move_y(box.bottom) - box.bottom))
    a.terminals = [(uid, n, layer, x + dx, move_y(y)) for uid, n, layer, x, y in a.terminals]
    if hasattr(a, "ordering") and "axis_nm" in a.ordering:
        a.ordering["axis_nm"] += dx
    for slot in getattr(a, "column_slots", ()):
        slot["unit_y_nm"] = [move_y(y) for y in slot["unit_y_nm"]]
        slot["tracks_nm"] = {n: move_y(y) for n, y in slot["tracks_nm"].items()}
    if hasattr(a, "floorplan"):
        for rail in a.floorplan.get("power_rails", {}).values():
            rail["y_nm"] = move_y(rail["y_nm"])
        for row, y in a.floorplan.get("bridges_nm", {}).items():
            a.floorplan["bridges_nm"][row] = move_y(y)
        for channel in a.floorplan.get("channels", ()):
            if "unit_y_nm" in channel:
                channel["unit_y_nm"] = [move_y(y) for y in channel["unit_y_nm"]]
            for n in channel["tracks_nm"]:
                channel["tracks_nm"][n] = move_y(channel["tracks_nm"][n])
        for side in a.floorplan.get("spines_nm", {}).values():
            for n in side:
                side[n] += dx
    return move


def verify_masks(layout, cell, tech, isolation, guards, *, devices=None, terminals=(), rail_edge=False):
    """Check the exported well polygons and body-bank coverage in the 1 nm grid."""
    if not tech.isolation_masks:
        return [tech.isolation_restriction or "Missing deep well adapter"]

    def shapes(layer):
        index = layout.find_layer(*layer)
        return db.Region() if index is None else db.Region(cell.begin_shapes_rec(index)).merged()

    errors = []
    drawn_pwell, mask = tech.isolation_masks
    deep = db.Box(*isolation["deep_nm"])
    pwell = db.Box(*isolation["pwell_nm"])
    if (
        list(mask) != isolation["deep_layer"]
        or deep.empty()
        or not (shapes(mask) ^ db.Region(deep)).is_empty()
    ):
        errors.append("Deep well mask differs from the isolation plan")
    if pwell.empty() or not pwell.inside(deep):
        errors.append("Invalid isolated P-well opening")
    nwell = shapes(tech.nwell)
    if drawn_pwell:
        if not (shapes(drawn_pwell) ^ db.Region(pwell)).is_empty():
            errors.append("Isolated P-well mask differs from the isolation plan")
    else:
        _, inside, outside = tech.well_collar_nm
        expected = db.Region(deep.enlarged(outside)) - db.Region(pwell)
        if not pwell.inside(deep.enlarged(-inside)) or not (nwell ^ expected).is_empty():
            errors.append("Missing or malformed N-well collar")
    ground, supply = isolation["substrate"], isolation["bias"]
    contacts = [g for g in guards if g.get("scope") == "devices"]
    banks = [db.Box(*g["bounds_nm"]) for g in contacts if g["net"] == ground]
    ties = [db.Box(*g["bounds_nm"]) for g in contacts if g["net"] == supply]
    outer = [db.Box(*g["bounds_nm"]) for g in guards if g.get("scope") == "substrate" and g["net"] == ground]
    if (
        ground == supply
        or not banks
        or not all(b.inside(pwell) for b in banks)
        or outer != [deep.enlarged(tech.substrate_tap_nm)]
    ):
        errors.append("Expected isolated NMOS and outer substrate rings")
    if not ties or any(not b.inside(deep) or not (db.Region(b) - nwell).is_empty() for b in ties):
        errors.append("PMOS body ring outside biased N-well")
    if devices is not None:
        # Rebuild the design envelope from the units, including dummies.
        # Track coordinates and the routing canvas are deliberately absent.
        covered = set()
        for g in contacts:
            group = {k: d for k, d in devices.items() if d["row"] in g.get("rows", ())}
            kind = "nmos" if g["net"] == ground else "pmos"
            if not group or covered.intersection(group) or any(d["kind"] != kind for d in group.values()):
                errors.append("Invalid device assignment to isolated guard")
                continue
            covered.update(group)
            device, ring = _device_bounds(group, terminals, tech, rail_edge=rail_edge)
            if device != db.Box(*g["device_bounds_nm"]) or ring != db.Box(*g["bounds_nm"]):
                errors.append("Guard differs from local device envelope")
        if covered != set(devices):
            errors.append("Missing local guard for isolated device")
        if banks and ties and _well_bounds(tech, banks, ties) != (pwell, deep):
            errors.append("Well extent differs from the guarded banks")
        metal = shapes(tech.metals[1])
        for b in banks + ties + outer:
            loop = db.Region(b.enlarged(270)) - db.Region(b.enlarged(-270))
            if not (loop - metal).is_empty():
                errors.append("Incomplete isolated M1 guard ring")
    return errors
