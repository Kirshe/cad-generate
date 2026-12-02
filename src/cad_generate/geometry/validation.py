"""Inspect exported geometry against analytic CSG probes, without executing its script."""

import itertools
import json
import math
import struct
from collections import Counter


def envelope(features):
    lows, highs = [], []
    for f in features:
        if f["operation"] != "add":
            continue
        o, d = f["origin"], f["dimensions"]
        if f["kind"] == "box":
            low, high = o, [o[i] + d[i] for i in range(3)]
        else:
            r, h = d[0] / 2, d[1]
            low, high = [o[0] - r, o[1] - r, o[2]], [o[0] + r, o[1] + r, o[2] + h]
        lows.append(low)
        highs.append(high)
    return [min(p[i] for p in lows) for i in range(3)], [max(p[i] for p in highs) for i in range(3)]


def primitive_inside(point, feature):
    o, d = feature["origin"], feature["dimensions"]
    p = [point[i] - o[i] for i in range(3)]
    if feature["kind"] == "box":
        return all(0 < p[i] < d[i] for i in range(3))
    return p[0] ** 2 + p[1] ** 2 < (d[0] / 2) ** 2 and 0 < p[2] < d[1]


def inside(point, features):
    material = False
    for feature in features:
        hit = primitive_inside(point, feature)
        material = (material or hit) if feature["operation"] == "add" else (material and not hit)
    return material


def near_boundary(point, features, tolerance=1e-5):
    for f in features:
        o, d = f["origin"], f["dimensions"]
        p = [point[i] - o[i] for i in range(3)]
        if f["kind"] == "box":
            if all(-tolerance <= p[i] <= d[i] + tolerance for i in range(3)) and any(
                min(abs(p[i]), abs(p[i] - d[i])) < tolerance for i in range(3)
            ):
                return True
        elif -tolerance <= p[2] <= d[1] + tolerance:
            radial = math.hypot(p[0], p[1])
            if abs(radial - d[0] / 2) < tolerance or (
                radial <= d[0] / 2 + tolerance and min(abs(p[2]), abs(p[2] - d[1])) < tolerance
            ):
                return True
    return False


def probes(features):
    low, high = envelope(features)
    # An offset lattice avoids common primitive/symmetry boundaries.
    for fractions in itertools.product((0.073, 0.217, 0.383, 0.557, 0.731, 0.917), repeat=3):
        yield [low[i] + (high[i] - low[i]) * fractions[i] for i in range(3)]
    for f in features:
        o, d = f["origin"], f["dimensions"]
        delta = max(0.0001, min(d) * 0.002)
        if f["kind"] == "box":
            for axis, side, a, b, sign in itertools.product(
                range(3), (0, 1), (0.211, 0.503, 0.789), (0.211, 0.503, 0.789), (-1, 1)
            ):
                other = [i for i in range(3) if i != axis]
                point = o.copy()
                point[axis] += side * d[axis] + sign * delta
                point[other[0]] += a * d[other[0]]
                point[other[1]] += b * d[other[1]]
                yield point
        else:
            r, h = d[0] / 2, d[1]
            for angle, z, sign in itertools.product(range(16), (0.211, 0.503, 0.789), (-1, 1)):
                theta = 2 * math.pi * (angle + 0.137) / 16
                yield [
                    o[0] + (r + sign * delta) * math.cos(theta),
                    o[1] + (r + sign * delta) * math.sin(theta),
                    o[2] + h * z,
                ]
            for side, sign in itertools.product((0, 1), (-1, 1)):
                yield [o[0] + 0.173 * r, o[1] + 0.217 * r, o[2] + side * h + sign * delta]


def stl_metrics(data):
    if len(data) < 84:
        raise ValueError("Truncated STL")
    count = struct.unpack_from("<I", data, 80)[0]
    if count < 1 or count > 1000000 or len(data) != 84 + count * 50:
        raise ValueError("Invalid binary STL length")
    import numpy as np

    edges, oriented, vertices = Counter(), Counter(), []
    volume = 0.0
    for index in range(count):
        row = struct.unpack_from("<12fH", data, 84 + 50 * index)
        triangle = [tuple(round(v, 6) for v in row[j : j + 3]) for j in (3, 6, 9)]
        if not all(math.isfinite(v) for p in triangle for v in p) or len(set(triangle)) != 3:
            raise ValueError("Invalid STL triangle")
        a, b, c = map(np.array, triangle)
        if np.linalg.norm(np.cross(b - a, c - a)) < 1e-12:
            raise ValueError("Degenerate STL triangle")
        volume += float(np.dot(a, np.cross(b, c))) / 6
        vertices.extend(triangle)
        for i in range(3):
            edge = triangle[i], triangle[(i + 1) % 3]
            edges[tuple(sorted(edge))] += 1
            oriented[edge] += 1
    watertight = set(edges.values()) == {2} and all(
        oriented[a, b] == oriented[b, a] == 1 for a, b in edges
    )
    return {
        "triangles": count,
        "watertight_oriented": watertight,
        "volume_mm3": volume,
        "bounds_mm": [
            [min(p[i] for p in vertices) for i in range(3)],
            [max(p[i] for p in vertices) for i in range(3)],
        ],
    }


def glb_bounds(data):
    """Read embedded float position accessors and scene transforms from the exported GLB."""
    import numpy as np

    if len(data) < 20 or struct.unpack_from("<4sII", data) != (b"glTF", 2, len(data)):
        raise ValueError("Invalid GLB header")
    chunks, offset = {}, 12
    while offset < len(data):
        size, tag = struct.unpack_from("<I4s", data, offset)
        offset += 8
        if size > len(data) - offset or tag in chunks:
            raise ValueError("Invalid GLB chunk")
        chunks[tag] = data[offset : offset + size]
        offset += size
    document = json.loads(chunks[b"JSON"])
    binary = chunks[b"BIN\x00"]
    if any("uri" in b for b in document["buffers"]):
        raise ValueError("External GLB buffers are unsupported")

    def positions(index):
        accessor = document["accessors"][index]
        if accessor["componentType"] != 5126 or accessor["type"] != "VEC3" or "sparse" in accessor:
            raise ValueError("Unsupported GLB position encoding")
        view = document["bufferViews"][accessor["bufferView"]]
        if view.get("buffer", 0) != 0:
            raise ValueError("Unexpected GLB buffer")
        start = view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
        count, stride = accessor["count"], view.get("byteStride", 12)
        if (
            not 1 <= count <= 1000000
            or stride < 12
            or start + (count - 1) * stride + 12 > len(binary)
        ):
            raise ValueError("GLB position buffer exceeds bounds")
        return np.ndarray((count, 3), dtype="<f4", buffer=binary, offset=start, strides=(stride, 4))

    points, visited = [], set()

    def node(index, parent, stack):
        if index in stack or index in visited:
            raise ValueError("Invalid GLB scene graph")
        visited.add(index)
        n = document["nodes"][index]
        if "matrix" in n:
            transform = np.array(n["matrix"], dtype=float).reshape((4, 4), order="F")
        else:
            x, y, z, w = n.get("rotation", [0, 0, 0, 1])
            transform = np.eye(4)
            transform[:3, :3] = np.array(
                [
                    [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                    [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                    [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
                ]
            ) @ np.diag(n.get("scale", [1, 1, 1]))
            transform[:3, 3] = n.get("translation", [0, 0, 0])
        transform = parent @ transform
        if "mesh" in n:
            for primitive in document["meshes"][n["mesh"]]["primitives"]:
                if primitive.get("mode", 4) != 4:
                    raise ValueError("GLB must contain triangles")
                p = positions(primitive["attributes"]["POSITION"])
                points.append(p @ transform[:3, :3].T + transform[:3, 3])
        for child in n.get("children", []):
            node(child, transform, stack | {index})

    for index in document["scenes"][document.get("scene", 0)]["nodes"]:
        node(index, np.eye(4), set())
    all_points = np.concatenate(points)
    if not np.isfinite(all_points).all():
        raise ValueError("Nonfinite GLB positions")
    return [all_points.min(axis=0).tolist(), all_points.max(axis=0).tolist()]


def validate_exports(directory, features, outputs):
    import cadquery as cq
    import numpy as np

    objects = cq.importers.importStep(str(directory / "model.step")).vals()
    shape = objects[0] if len(objects) == 1 else cq.Compound.makeCompound(objects)
    box = shape.BoundingBox()
    bounds = [[box.xmin, box.ymin, box.zmin], [box.xmax, box.ymax, box.zmax]]
    expected_bounds = envelope(features)
    checks = []

    def check(name, passed, message, observed=None, expected=None):
        checks.append(
            {
                "name": name,
                "status": "pass" if passed else "fail",
                "message": message,
                "observed": observed,
                "expected": expected,
            }
        )

    volume = shape.Volume()
    valid = shape.isValid() and len(shape.Solids()) == 1 and volume > 1e-9
    check(
        "brep_valid",
        valid,
        "STEP must contain one valid positive-volume solid.",
        {"volume_mm3": volume, "solid_count": len(shape.Solids())},
    )
    check(
        "bounds_match",
        bool(np.allclose(bounds, expected_bounds, atol=0.01, rtol=0)),
        "STEP bounds agree with the additive envelope; cuts must preserve that envelope.",
        bounds,
        list(expected_bounds),
    )
    mismatches, tested, material = [], 0, 0
    for point in probes(features):
        if near_boundary(point, features):
            continue
        expected = inside(point, features)
        observed = bool(shape.isInside(cq.Vector(*point), 1e-7))
        tested += 1
        material += expected
        if expected != observed and len(mismatches) < 20:
            mismatches.append(
                {"point_mm": point, "expected_material": expected, "observed_material": observed}
            )
    check(
        "feature_probes",
        not mismatches and tested > 200 and material > 0,
        "Analytic CSG boundary and lattice probes agree with the reimported STEP.",
        {"tested": tested, "mismatches": mismatches},
    )
    if "stl" in outputs:
        metrics = stl_metrics((directory / "model.stl").read_bytes())
        passed = (
            metrics["watertight_oriented"]
            and metrics["volume_mm3"] > 0
            and abs(metrics["volume_mm3"] - volume) <= max(0.01, volume * 0.005)
            and np.allclose(metrics["bounds_mm"], bounds, atol=0.05, rtol=0)
        )
        check(
            "stl_mesh",
            bool(passed),
            "STL is closed, consistently oriented and matches STEP scale/volume.",
            metrics,
        )
    if "glb" in outputs:
        observed = glb_bounds((directory / "model.glb").read_bytes())
        low, high = bounds
        expected = [
            [low[0] / 1000, low[2] / 1000, -high[1] / 1000],
            [high[0] / 1000, high[2] / 1000, -low[1] / 1000],
        ]
        check(
            "glb_bounds",
            bool(np.allclose(observed, expected, atol=0.00005, rtol=0)),
            "GLB scene bounds match STEP in metres with glTF's Y-up coordinates.",
            observed,
            expected,
        )
    if "dxf" in outputs:
        import ezdxf

        drawing = ezdxf.readfile(directory / "section_xy.dxf")
        check(
            "dxf_section",
            not drawing.audit().has_errors and len(drawing.modelspace()) > 0,
            "DXF is a nonempty XY section at the midpoint of the additive Z envelope.",
        )
    return {
        "scope": "reviewed_csg_geometry",
        "bounds_mm": bounds,
        "volume_mm3": volume,
        "checks": checks,
        "physical_printing": "not_tested",
        "limitations": [
            "Agreement with the approved feature plan is checked, not drawing interpretation accuracy.",
            "Feature probes sample geometry; they are not a proof of complete shape equivalence.",
            "Wall thickness, supports, material and printer tolerances need separate review.",
        ],
    }
