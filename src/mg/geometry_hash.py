"""Canonical geometry hash of a GDS file.

A raw file hash changes with the stream timestamp and with the order in
which cells and shapes were written, so it cannot tell "same layout" from
"different routing". This hash covers only what is drawn: polygons, paths,
labels and cell references, each rounded to 0.1 nm and sorted.
"""

from __future__ import annotations

import hashlib
from pathlib import Path


def _points(points):
    return tuple(sorted((round(float(x), 4), round(float(y), 4)) for x, y in points))


def canonical_rows(gds_path) -> list:
    import gdstk

    rows = []
    for cell in gdstk.read_gds(str(gds_path)).cells:
        for poly in cell.polygons:
            rows.append(repr((cell.name, "P", poly.layer, poly.datatype, _points(poly.points))))
        for path in cell.paths:
            for poly in path.to_polygons():
                rows.append(repr((cell.name, "P", poly.layer, poly.datatype, _points(poly.points))))
        for label in cell.labels:
            rows.append(
                repr(
                    (
                        cell.name,
                        "L",
                        label.layer,
                        label.texttype,
                        label.text,
                        round(float(label.origin[0]), 4),
                        round(float(label.origin[1]), 4),
                    )
                )
            )
        for ref in cell.references:
            name = getattr(ref.cell, "name", str(ref.cell))
            rows.append(
                repr(
                    (
                        cell.name,
                        "R",
                        name,
                        round(float(ref.origin[0]), 4),
                        round(float(ref.origin[1]), 4),
                        round(float(ref.rotation or 0.0), 6),
                        bool(ref.x_reflection),
                        round(float(ref.magnification or 1.0), 6),
                    )
                )
            )
    return sorted(rows)


def canonical_gds_hash(gds_path) -> str:
    """sha256 over the sorted drawn content; independent of timestamps and write order."""
    return hashlib.sha256("\n".join(canonical_rows(gds_path)).encode()).hexdigest()


def raw_gds_hash(gds_path) -> str:
    return hashlib.sha256(Path(gds_path).read_bytes()).hexdigest()
