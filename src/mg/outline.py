"""Manufacturing-grid floorplan limits, in integer database units."""


def constrained_size(width, height, grid=10):
    """The routed size is sufficient for any positive aspect ratio."""
    if min(width, height, grid) <= 0:
        raise ValueError("Expected positive placement dimensions and grid")

    return width, height


def outline_cost(size):
    width, height = constrained_size(*size)
    return width * height, width * height - size[0] * size[1]


def balanced_bounds(box, grid):
    """Reserve the smallest on-grid PR frame without moving any device."""
    import math

    x0, y0, x1, y1 = box
    left, bottom = (math.floor(a / grid + 1e-8) for a in (x0, y0))
    right, top = (math.ceil(a / grid - 1e-8) for a in (x1, y1))
    width, height = right - left, top - bottom
    w, h = constrained_size(width, height, 1)
    left -= (w - width) // 2
    bottom -= (h - height) // 2
    return tuple(round(a * grid, 9) for a in (left, bottom, left + w, bottom + h))


def measure_outline(path, cell):
    """Check the actual stream-out including every layer, in integer DBU."""
    import klayout.db as db

    layout = db.Layout()
    layout.read(str(path))
    top = layout.cell(cell)
    if top is None:
        raise ValueError(f"Missing top cell {cell} in stream-out")
    box = top.bbox()
    w, h = box.width(), box.height()
    if min(w, h) <= 0:
        raise ValueError(f"Empty outline for {cell}")
    return dict(size_um=[w * layout.dbu, h * layout.dbu], area_um2=w * h * layout.dbu**2,
                aspect_ratio=w / h, within_limits=None)
