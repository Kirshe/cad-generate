"""Author test drawings, exercise the stdio MCP handoff, and read browser downloads."""

import argparse
import asyncio
import base64
import hashlib
import json
import struct
import sys
from io import BytesIO
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEMO = REPO / "src/cad_generate/ui_assets/demo"
OUTPUTS = ["step", "stl", "glb", "dxf", "cadquery_script", "model_spec"]
PDF_NAMES = ("block-top.pdf", "block-side.pdf")
PLATE = (80, 50, 6)
BLOCK = (36, 24, 9)
PLATE_HOLES = [(x, y, 3) for x in (-25, 25) for y in (-15, 15)]


def make_pdfs(directory):
    from PIL import Image, ImageDraw

    for name, view, width, height, label in (
        (PDF_NAMES[0], "TOP VIEW", 36, 24, "Width: 24 mm"),
        (PDF_NAMES[1], "SIDE VIEW", 36, 9, "Thickness: 9 mm"),
    ):
        with Image.new("RGB", (480, 320), "white") as image:
            draw = ImageDraw.Draw(image)
            draw.text((28, 24), f"SOLID RECTANGULAR BLOCK / {view}", fill="black", font_size=16)
            draw.rectangle((32, 78, 32 + width * 7, 78 + height * 7), outline="black", width=3)
            draw.text((32, 88 + height * 7), "Length: 36 mm", fill="black", font_size=16)
            draw.text((295, 78), label, fill="black", font_size=16)
            image.save(directory / name, resolution=96)


def authored_proposal(case):
    proposal = json.loads((DEMO / "mounting_plate.proposal.json").read_text())
    proposal["intent"]["outputs"] = OUTPUTS
    if case == "plate":
        return proposal
    proposal["intent"]["description"] = "Reconstruct the dimensioned solid rectangular block."
    proposal["summary"] = "Test-authored interpretation of the top and side views, not a vision test."
    proposal["limitations"] = ["DXF represents only the XY section."]
    proposal["measurements"] = [
        {
            "key": key,
            "label": key,
            "value": value,
            "unit": "mm",
            "status": "observed",
            "required": True,
            "evidence": [{"source_id": sheet, "page": 1, "note": f"{key.title()} callout"}],
        }
        for key, value, sheet in zip(
            ("length", "width", "thickness"), BLOCK, ("sheet_1", "sheet_1", "sheet_2"), strict=True
        )
    ]
    proposal["design"]["features"] = [proposal["design"]["features"][0]]
    proposal["design"]["features"][0]["id"] = "block"
    proposal["design"]["notes"] = "Origin at the XY centre of the bottom face; Z is up."
    return proposal


def check_png(block):
    from PIL import Image, ImageChops

    assert (block.type, block.mime_type) == ("image", "image/png")
    data = base64.b64decode(block.data, validate=True)
    with Image.open(BytesIO(data)) as image:
        assert image.format == "PNG"
        gray = image.convert("L")
        assert ImageChops.invert(gray).getbbox() is not None
        return image.size


async def handoff(workspace, directory, project_id, case):
    from mcp import Client, StdioServerParameters

    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cad_generate.mcp_server", "--workspace", str(workspace),
              "--input-root", str(directory)],
        env={"OPENAI_API_KEY": "", "CAD_MODEL_VISION": ""},
        cwd=REPO,
    )
    async with Client(server, read_timeout_seconds=30) as client:
        async def tool(name, **arguments):
            result = await client.call_tool(name, {"project_id": project_id, **arguments})
            assert not result.is_error, (name, result.content)
            return result

        view = (await tool("cad_get_project")).structured_content
        project = view["project"]
        assert project["status"] == "awaiting_interpretation", project["status"]
        assert project["drawing_request"]["interpreter"] == "external_agent"
        assert not view["artifacts"]
        if case == "plate":
            source = await tool("cad_get_source", source_id="sheet_1")
            images = [block for block in source.content if block.type == "image"]
            assert len(images) == 1
            check_png(images[0])
            assert base64.b64decode(images[0].data) == (DEMO / "mounting_plate.png").read_bytes()
        else:
            previews = []
            for index, name in enumerate(PDF_NAMES, 1):
                source_id = f"sheet_{index}"
                expected = (directory / name).read_bytes()
                original = await tool("cad_get_source", source_id=source_id)
                metadata, link = original.content
                assert (metadata.type, link.type) == ("text", "resource_link")
                resource = await client.read_resource(link.uri)
                assert base64.b64decode(resource.contents[0].blob) == expected
                preview = await tool("cad_get_source_page", source_id=source_id, page=1)
                info, image = preview.content
                meta = json.loads(info.text)
                assert (meta["source_id"], meta["page"], meta["page_count"], meta["original_name"]) == (
                    source_id, 1, 1, name
                )
                assert meta["sha256"] == hashlib.sha256(expected).hexdigest()
                assert check_png(image) == (meta["width_px"], meta["height_px"])
                previews.append(image.data)
            assert previews[0] != previews[1], "Different drawings returned identical previews"

        submitted = (await tool(
            "cad_submit_proposal", expected_revision=project["revision"], proposal=authored_proposal(case)
        )).structured_content
        project = submitted["project"]
        assert not submitted["artifacts"]
        assert project["status"] == ("awaiting_input" if case == "plate" else "awaiting_review")
        if case == "block":
            assert submitted["pdf_page_citations"] == [
                {"source_id": f"sheet_{index}", "status": "checked", "page_count": 1}
                for index in (1, 2)
            ]


def check_downloads(directory, case):
    import cadquery as cq
    import ezdxf
    import numpy as np

    from cad_generate.geometry.validation import glb_bounds, stl_metrics

    length, width, thickness = PLATE if case == "plate" else BLOCK
    holes = PLATE_HOLES if case == "plate" else []
    expected_bounds = [[-length / 2, -width / 2, 0], [length / 2, width / 2, thickness]]
    mesh = stl_metrics((directory / "model.stl").read_bytes())
    assert mesh["triangles"] > 0 and mesh["watertight_oriented"] and mesh["volume_mm3"] > 0, mesh
    np.testing.assert_allclose(mesh["bounds_mm"], expected_bounds, atol=0.01, rtol=0)
    glb = (directory / "model.glb").read_bytes()
    np.testing.assert_allclose(
        glb_bounds(glb),
        np.array([[-length / 2, 0, -width / 2], [length / 2, thickness, width / 2]]) / 1000,
        atol=0.00005, rtol=0,
    )
    size, tag = struct.unpack_from("<I4s", glb, 12)
    assert tag == b"JSON"
    document = json.loads(glb[20 : 20 + size])
    counts = [
        document["accessors"][p.get("indices", p["attributes"]["POSITION"])]["count"]
        for mesh in document["meshes"] for p in mesh["primitives"]
    ]
    assert counts and all(count >= 3 and count % 3 == 0 for count in counts), counts

    solids = cq.importers.importStep(str(directory / "model.step")).solids().vals()
    assert len(solids) == 1 and solids[0].isValid() and solids[0].Volume() > 0
    bbox = solids[0].BoundingBox()
    np.testing.assert_allclose([bbox.xlen, bbox.ylen, bbox.zlen], [length, width, thickness],
                               atol=0.01, rtol=0)

    drawing = ezdxf.readfile(directory / "model.dxf")
    assert not drawing.audit().has_errors
    section = drawing.modelspace()
    assert {entity.dxftype() for entity in section} <= {"LINE", "CIRCLE"}

    def xy(point):
        return round(point.x, 4), round(point.y, 4)

    vertices = [(-length / 2, -width / 2), (length / 2, -width / 2),
                (length / 2, width / 2), (-length / 2, width / 2)]
    expected_edges = sorted(tuple(sorted((a, b))) for a, b in zip(vertices, vertices[1:] + vertices[:1]))
    actual_edges = sorted(tuple(sorted((xy(e.dxf.start), xy(e.dxf.end)))) for e in section.query("LINE"))
    assert actual_edges == expected_edges, actual_edges
    actual_holes = sorted((*xy(e.dxf.center), round(e.dxf.radius, 4)) for e in section.query("CIRCLE"))
    assert actual_holes == holes, actual_holes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("make-pdfs").add_argument("directory", type=Path)
    submit = commands.add_parser("handoff")
    submit.add_argument("workspace", type=Path)
    submit.add_argument("directory", type=Path)
    submit.add_argument("project_id")
    submit.add_argument("case", choices=["plate", "block"])
    verify = commands.add_parser("verify")
    verify.add_argument("directory", type=Path)
    verify.add_argument("case", choices=["plate", "block"])
    args = parser.parse_args()
    if args.command == "make-pdfs":
        make_pdfs(args.directory)
    elif args.command == "handoff":
        asyncio.run(handoff(args.workspace, args.directory, args.project_id, args.case))
    else:
        check_downloads(args.directory, args.case)


if __name__ == "__main__":
    main()
