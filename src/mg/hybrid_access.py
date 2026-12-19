"""Optional GF180 Hybrid macro terminals for the hierarchical LibreLane flow."""

import klayout.db as db

from mg.hybrid_isolation import translate_array


def _directions(pins, directions):
    signals = {n for n, (_, use, _) in pins.items() if use == "SIGNAL"}
    if not isinstance(directions, dict) or set(directions) != signals:
        raise ValueError("composition_pins must specify exactly the signal ports")
    if any(d not in ("input", "output", "inout") for d in directions.values()):
        raise ValueError("composition_pins directions must be input, output or inout")
    return {n: d.upper() for n, d in directions.items()}


def add_access(a, dims, matches, directions, isolation):
    """Expose M3 landings beyond the upper-metal keepout, preserving local rails."""
    directions = _directions(a.pins, directions)
    w, h = dims
    border = 6000
    move = translate_array(a, matches, 0, border)
    if isolation:
        for key in ("deep_nm", "pwell_nm"):
            isolation[key] = move(isolation[key])
    height = h + 2 * border
    # GF180 AMS examples use 12um strap pitch, VDD/VSS half a pitch apart.
    # Align landing centres without perturbing the spacing inside the array.
    height += (10800 - height) % 12000
    access = dict(core_nm=[0, border, w, border + h])
    if not hasattr(a, "floorplan"):
        access["core_rails"] = {
            n: dict(y_nm=b.center().y, use=u, half_width_nm=b.height() // 2)
            for n, (_, u, b) in a.pins.items()
            if u in ("POWER", "GROUND")
        }

    # A MIM plate or M4 crossover needs a clear approach at an edge.
    # Otherwise signal pins remain accessible from M4 inside the macro.
    def region(layer):
        return db.Region(a.cell.begin_shapes_rec(a.layout.layer(*layer))).merged()

    access["supply_layer"] = 4
    access["core_m4"] = not region(a.t.metals[4]).is_empty()
    escape = access["core_m4"] or any(not region(layer).is_empty() for layer, _ in a.t.upper)
    for layer in (a.t.pin, a.t.label):
        a.cell.shapes(a.layout.layer(*layer)).clear()
    for n, (direction, use, box) in a.pins.items():
        c = box.center()
        pin = box
        if use == "SIGNAL":
            direction = directions[n]
        if use != "SIGNAL" or escape:
            # Subtract only the local conductor. Do not run through other nets.
            obstacles = region(a.t.metals[3]).not_interacting(db.Region(box))
            supply = use != "SIGNAL"
            half = 400 if supply else 230
            xs = [c.x]
            if supply:
                xs = sorted(range(box.left + half, box.right - half + 1, 500), key=lambda x: abs(x - c.x))
            sides = [use == "POWER"] if supply else [c.y > height // 2, c.y <= height // 2]

            def candidates():
                for high in sides:
                    edge = 2400 if supply else 1600
                    y = height - edge if high else edge
                    for x in xs:
                        pad = db.Box(x, y, x, y).enlarged(3500 if supply else 400, 2000 if supply else 1200)
                        path = db.Box(x, c.y, x, y).enlarged(half)
                        if (
                            pad.left >= 300
                            and pad.right <= w - 300
                            and (
                                (db.Region(path.enlarged(320)) + db.Region(pad.enlarged(320))) & obstacles
                            ).is_empty()
                        ):
                            yield x, y, pad

            selected = next(candidates(), None)
            if not selected:
                raise ValueError(f"No clear Metal3 access for {n}")
            x, y, pin = selected
            a.wire(n, 3, x, c.y, y, half)
            a.put(a.t.metals[3], pin)
            a.terminals.append((n + ".feed", n, 3, x, c.y))
        marker = a.t.pin
        if use != "SIGNAL":
            a.put(a.t.metals[4], pin)
            for dx in (-975, -325, 325, 975):
                for dy in (-325, 325):
                    a.join(n, 3, x + dx, y + dy, single=True)
            marker = (a.t.metals[4][0], 10)
        a.put(marker, pin)
        a.put(marker, db.Text(n, db.Trans(pin.center())))
        a.pins[n] = direction, use, pin
    a.terminals = [
        (uid, n, 3 if a.pins[n][1] == "SIGNAL" else 4, a.pins[n][2].center().x, a.pins[n][2].center().y)
        if uid == n and n in a.pins
        else (uid, n, layer, x, y)
        for uid, n, layer, x, y in a.terminals
    ]
    return [w, height], access
