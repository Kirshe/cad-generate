"""Create schematic drawings with kernel-generated outlines and explicit callouts."""

import html
import io
import random
import textwrap
import xml.etree.ElementTree as ET

SVG = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG)


def render_png(svg_path, png_path, rough=False):
    import cairosvg
    from PIL import Image

    pixels = cairosvg.svg2png(url=str(svg_path))
    picture = Image.open(io.BytesIO(pixels)).convert("RGB")
    if rough:
        # Cairo does not implement SVG displacement filters. Apply a small,
        # continuous raster warp to the view region so the PNG is roughened too.
        rng = random.Random(51)
        step = 60
        nodes = {}
        for y in range(0, 901, step):
            for x in range(0, 1201, step):
                active = 0 < x < 780 and 150 < y < 700
                nodes[x, y] = (x + rng.uniform(-1.8, 1.8), y + rng.uniform(-1.8, 1.8)) if active else (x, y)
        mesh = []
        for y in range(0, 900, step):
            for x in range(0, 1200, step):
                quad = nodes[x, y] + nodes[x, y + step] + nodes[x + step, y + step] + nodes[x + step, y]
                mesh.append(((x, y, x + step, y + step), quad))
        picture = picture.transform(picture.size, Image.Transform.MESH, mesh, Image.Resampling.BICUBIC)
    picture.save(png_path)


def drawing(model, case_id, part, condition):
    import cadquery as cq

    rough = condition == "sketch_complete"
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="900" viewBox="0 0 1200 900">',
        '<defs><filter id="rough"><feTurbulence type="fractalNoise" baseFrequency="0.035" numOctaves="2" seed="17" result="noise"/><feDisplacementMap in="SourceGraphic" in2="noise" scale="1.4"/></filter></defs>',
        '<rect width="1200" height="900" fill="#faf7ed"/>' if rough else '<rect width="1200" height="900" fill="white"/>',
    ]
    if rough:
        rng = random.Random(72)
        for _ in range(450):
            x, y = rng.randrange(1200), rng.randrange(900)
            lines.append(f'<circle cx="{x}" cy="{y}" r="0.6" fill="#ded8c8"/>')

    def text(x, y, content, size=17, attrs=""):
        lines.append(f'<text x="{x}" y="{y}" font-family="sans-serif" font-size="{size}" fill="#182430" {attrs}>{html.escape(content)}</text>')

    text(35, 40, part["title"], 23)
    text(35, 72, "SCHEMATIC VIEWS · ALL DIMENSIONS IN mm · DO NOT SCALE", 16)
    text(35, 100, "X = length, Y = width, Z = height / thickness. Top opening faces +Z.", 15)
    views = [(35, 140, "TOP (+Z)", (0, 0, 1)), (420, 140, "ISOMETRIC", (1, -1, 1)), (35, 420, "FRONT (-Y)", (0, -1, 0)), (420, 420, "RIGHT (+X)", (1, 0, 0))]
    for x, y, label, direction in views:
        text(x, y, label, 17)
        # OCCT chooses an arbitrary in-plane X direction for some camera axes.
        # Rotate front/right views onto XY first to keep Z upright on the page.
        projected = model
        if label.startswith("FRONT"):
            projected = model.rotate((0, 0, 0), (1, 0, 0), -90)
            direction = (0, 0, 1)
        elif label.startswith("RIGHT"):
            projected = model.rotate((0, 0, 0), (0, 0, 1), -90).rotate((0, 0, 0), (1, 0, 0), -90)
            direction = (0, 0, 1)
        raw = cq.exporters.getSVG(projected.val(), {"width": 340, "height": 225, "marginLeft": 20, "marginTop": 20, "projectionDir": direction, "showAxes": False, "showHidden": True, "strokeWidth": 1.0})
        fragment = ET.fromstring(raw)
        fragment.set("x", str(x))
        fragment.set("y", str(y + 15))
        if rough:
            fragment.set("filter", "url(#rough)")
        lines.append(ET.tostring(fragment, encoding="unicode"))

    text(815, 145, "DIMENSION CALLOUTS", 19)
    y = 185
    for parameter, value in part["parameters"].items():
        if condition == "missing_critical" and parameter == part["critical"]:
            continue
        # Attribute makes auditing the visible callouts possible without OCR.
        text(815, y, parameter.replace("_", " "), 16)
        text(815, y + 23, f"{value} mm", 18, f'data-parameter="{parameter}" data-value="{value}"')
        y += 62
    if condition == "conflicting_dimension":
        parameter = part["critical"]
        value = part["parameters"][parameter] + 2
        text(815, y + 8, "ADDITIONAL SHOP NOTE", 16)
        text(815, y + 33, parameter.replace("_", " "), 15)
        text(815, y + 58, f"{value} mm", 18, f'data-parameter="{parameter}" data-value="{value}"')

    y = 755
    for line in textwrap.wrap(part["description"], 116):
        text(35, y, line, 16)
        y += 23
    text(35, 852, "Displayed geometry is schematic. Use explicit callouts; resolve missing or conflicting measurements with the user.", 14)
    label = "Procedurally roughened vector drawing; not a human sketch." if rough else "Project-authored schematic; not a manufacturing drawing."
    text(35, 879, f"{case_id} · {label}", 13)
    lines.append("</svg>")
    return "\n".join(lines) + "\n"
