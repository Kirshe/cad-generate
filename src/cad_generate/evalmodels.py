"""Project-authored geometry for controlled evaluation cases (millimeters)."""

from math import pi


PARTS = {
    "mounting_plate": {
        "split": "dev",
        "description": "Rectangular plate with four identical through-holes on a centered rectangular pattern. No edge treatment.",
        "parameters": {"length": 80, "width": 50, "thickness": 6, "hole_diameter": 6, "hole_spacing_x": 50, "hole_spacing_y": 30},
        "critical": "thickness",
        "bbox_mm": [80, 50, 6],
        "volume_mm3": 80 * 50 * 6 - 4 * pi * 3**2 * 6,
    },
    "annular_spacer": {
        "split": "dev",
        "description": "Cylindrical spacer with a concentric circular through-bore. Flat end faces; no edge treatment.",
        "parameters": {"outer_diameter": 30, "bore_diameter": 10, "height": 12},
        "critical": "height",
        "bbox_mm": [30, 30, 12],
        "volume_mm3": pi * (15**2 - 5**2) * 12,
    },
    "angle_bracket": {
        "split": "dev",
        "description": "Solid L bracket: horizontal foot and vertical web share one uniform thickness. Length and height are outside dimensions. Width is the extrusion along Y. No holes or edge treatment.",
        "parameters": {"length": 60, "width": 30, "height": 40, "thickness": 4},
        "critical": "thickness",
        "bbox_mm": [60, 30, 40],
        "volume_mm3": 30 * (60 * 4 + 40 * 4 - 4**2),
    },
    "pocket_block": {
        "split": "test",
        "description": "Rectangular solid with one centered rectangular blind pocket cut down from the top. Pocket walls are vertical and corners sharp. Pocket dimensions are internal. No other features.",
        "parameters": {"length": 60, "width": 40, "height": 20, "pocket_length": 40, "pocket_width": 24, "pocket_depth": 12},
        "critical": "pocket_depth",
        "bbox_mm": [60, 40, 20],
        "volume_mm3": 60 * 40 * 20 - 40 * 24 * 12,
    },
    "open_tray": {
        "split": "test",
        "description": "Open-top rectangular tray with sharp corners. Length, width and height are outside dimensions. All four walls and the floor have the same thickness. No lid, holes, draft or edge treatment.",
        "parameters": {"length": 70, "width": 45, "height": 20, "wall_and_floor_thickness": 3},
        "critical": "wall_and_floor_thickness",
        "bbox_mm": [70, 45, 20],
        "volume_mm3": 70 * 45 * 20 - 64 * 39 * 17,
    },
}


def build_model(part_id):
    """Build only our own five definitions; never execute downloaded CAD code."""
    import cadquery as cq

    p = PARTS[part_id]["parameters"]
    if part_id == "annular_spacer":
        return cq.Workplane("XY").circle(p["outer_diameter"] / 2).circle(p["bore_diameter"] / 2).extrude(p["height"])
    if part_id == "angle_bracket":
        t = p["thickness"]
        foot = cq.Workplane("XY").box(p["length"], p["width"], t, centered=False)
        web = cq.Workplane("XY").box(t, p["width"], p["height"], centered=False)
        return foot.union(web).clean()
    height = p.get("height", p.get("thickness"))
    result = cq.Workplane("XY").box(p["length"], p["width"], height, centered=(True, True, False))
    if part_id == "mounting_plate":
        points = [(sx * p["hole_spacing_x"] / 2, sy * p["hole_spacing_y"] / 2) for sx in (-1, 1) for sy in (-1, 1)]
        return result.faces(">Z").workplane().pushPoints(points).hole(p["hole_diameter"])
    if part_id == "pocket_block":
        return result.faces(">Z").workplane().rect(p["pocket_length"], p["pocket_width"]).cutBlind(-p["pocket_depth"])
    if part_id == "open_tray":
        t = p["wall_and_floor_thickness"]
        return result.faces(">Z").workplane().rect(p["length"] - 2 * t, p["width"] - 2 * t).cutBlind(-(height - t))
    raise ValueError(f"Unknown part: {part_id}")
