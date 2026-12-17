import asyncio
import base64
import functools
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from cad_generate import pdf_preview
from cad_generate.mcp_service import CADService
from cad_generate.models_api import ModelConfig, OpenAIInterpreter
from cad_generate.runtime import Orchestrator

REPO = Path(__file__).resolve().parents[1]
DRAWING = REPO / "evaluation/seed-v1/inputs/c-8ca9cf9d2d69/drawing.png"
FIXTURE = REPO / "examples/mounting_plate.proposal.json"
HAS_MCP = importlib.util.find_spec("mcp") is not None
HAS_CAD = importlib.util.find_spec("cadquery") is not None
HAS_POPPLER = pdf_preview.Poppler.discover() is not None


def proposal(complete=False):
    value = json.loads(FIXTURE.read_text())
    if complete:
        value["measurements"][2].update(value=6, status="observed")
    return value


def synthetic_pdf(*pages):
    """Author small vector PDFs without a PDF writer or external fixtures."""
    kids = " ".join(f"{4 + i * 2} 0 R" for i in range(len(pages)))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, (width, height, label) in enumerate(pages):
        stream = (
            f"0.1 0.3 0.7 RG 20 20 {width - 40} {height - 100} re S\n"
            f"BT /F1 13 Tf 20 {height - 40} Td ({label}) Tj ET\n"
        ).encode()
        objects.extend(
            [
                (
                    f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
                    f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + i * 2} 0 R >>"
                ).encode(),
                f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream",
            ]
        )
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{i} 0 obj\n".encode() + obj + b"\nendobj\n")
    start = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(
        f"trailer\n<< /Root 1 0 R /Size {len(objects) + 1} >>\nstartxref\n{start}\n%%EOF\n".encode()
    )
    return bytes(data)


def pdf_bundle(root):
    files = {
        "plate.pdf": synthetic_pdf(
            (320, 200, "Synthetic plate outline: 80 x 50 mm"),
            (300, 400, "Synthetic hole pattern: X 50 mm / Y 30 mm"),
        ),
        "detail.pdf": synthetic_pdf((280, 280, "Synthetic detail: four through holes, dia 6 mm")),
    }
    for name, content in files.items():
        (root / name).write_bytes(content)
    return files


def pdf_proposal():
    data = proposal()
    data["summary"] = "Synthetic vector drawing bundle and manually authored plate proposal."
    data["intent"]["outputs"] = ["step", "stl", "glb"]
    for measurement, (source_id, page) in zip(
        data["measurements"],
        [("sheet_1", 1)] * 3 + [("sheet_2", 1)] + [("sheet_1", 2)] * 2,
        strict=True,
    ):
        measurement["evidence"][0].update(
            source_id=source_id, page=page, note="Manual citation for a synthetic PDF fixture"
        )
    return data


class MCPServiceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        (self.inputs / "drawing.png").write_bytes(DRAWING.read_bytes())
        self.service = CADService(self.root / "workspace", [self.inputs])

    def create(self):
        return self.service.create_project(["drawing.png"], "Reconstruct this plate")

    def test_external_agent_mode_never_calls_a_provider(self):
        with patch(
            "cad_generate.models_api.OpenAIInterpreter.interpret",
            side_effect=AssertionError("provider called"),
        ):
            project = self.create()["project"]
            self.assertEqual(project["status"], "awaiting_interpretation")
            project = self.service.run(project["id"])["project"]
            self.assertEqual(project["status"], "awaiting_interpretation")
            view = self.service.submit_proposal(project["id"], proposal(), project["revision"])
            self.assertEqual(view["project"]["status"], "awaiting_input")
            view = self.service.answer(project["id"], {"thickness": {"value": 0.006, "unit": "m"}})
            self.assertEqual(view["project"]["status"], "awaiting_review")
            self.assertEqual(view["project"]["measurements"]["thickness"]["value"], 6)
            self.assertFalse(view["project"]["tasks"])
            self.assertEqual(self.service.usage(project["id"])["model_calls"], [])

    def test_revision_conflicts_are_rejected_without_changing_state(self):
        project = self.create()["project"]
        with self.assertRaisesRegex(ValueError, "stale"):
            self.service.submit_proposal(project["id"], proposal(), project["revision"] - 1)
        self.assertEqual(self.service.get_project(project["id"])["project"], project)

    def test_geometry_repair_preserves_answered_dimensions_and_budget(self):
        p = self.create()["project"]
        p = self.service.submit_proposal(p["id"], proposal(), p["revision"])["project"]
        p = self.service.answer(p["id"], {"thickness": {"value": 6, "unit": "mm"}})["project"]
        corrected = proposal(complete=True)
        corrected["design"]["notes"] = "Revised geometry explanation"
        previous_fingerprint = p["review_fingerprint"]
        p = self.service.submit_proposal(p["id"], corrected, p["revision"])["project"]
        self.assertEqual(p["measurements"]["thickness"]["status"], "confirmed")
        self.assertNotEqual(p["review_fingerprint"], previous_fingerprint)
        corrected["measurements"][2]["value"] = 7
        with self.assertRaisesRegex(ValueError, "geometry only"):
            self.service.submit_proposal(p["id"], corrected, p["revision"])

    def test_intent_clarification_can_request_a_new_external_proposal(self):
        initial = proposal(complete=True)
        initial.update(
            design=None,
            unsupported_reason=None,
            intent_questions=[
                {
                    "target": "purpose",
                    "prompt": "Choose purpose",
                    "choices": ["engineering", "printing"],
                }
            ],
        )
        p = self.create()["project"]
        p = self.service.submit_proposal(p["id"], initial, p["revision"])["project"]
        with patch(
            "cad_generate.models_api.OpenAIInterpreter.interpret",
            side_effect=AssertionError("provider called"),
        ):
            p = self.service.choose(p["id"], "purpose", "printing")["project"]
        self.assertEqual(p["status"], "awaiting_interpretation")
        corrected = proposal(complete=True)
        corrected["intent"]["purpose"] = "printing"
        p = self.service.submit_proposal(p["id"], corrected, p["revision"])["project"]
        self.assertEqual(p["status"], "awaiting_review")
        self.assertEqual(p["intent"]["purpose"], "printing")

    def test_imports_cannot_escape_input_roots_or_read_hidden_files(self):
        outside = self.root / "outside.png"
        outside.write_bytes(DRAWING.read_bytes())
        (self.inputs / "escape.png").symlink_to(outside)
        (self.inputs / ".hidden.png").write_bytes(DRAWING.read_bytes())
        for value in (str(outside), "../outside.png", "escape.png", ".hidden.png", "/etc/passwd"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.service.create_project([value], "Read this")
        self.assertEqual(self.service.list_projects()["projects"], [])

    def test_source_is_managed_and_checksum_verified(self):
        p = self.create()["project"]
        (self.inputs / "drawing.png").unlink()
        data, mime_type, source = self.service.source(p["id"], "sheet_1")
        self.assertEqual(mime_type, "image/png")
        self.assertEqual(hashlib.sha256(data).hexdigest(), source.sha256)
        with Orchestrator(self.service.workspace) as runtime:
            runtime.store.path(source.path).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.service.source(p["id"], "sheet_1")

    def test_provider_projects_are_not_run_through_mcp(self):
        with Orchestrator(self.service.workspace) as runtime:
            p = runtime.create_drawing([DRAWING], "Provider-backed project")
        with self.assertRaisesRegex(ValueError, "external_agent"):
            self.service.run(p.id)

    def test_original_pdf_and_proposal_remain_usable_without_poppler(self):
        bundle = pdf_bundle(self.inputs)
        with patch.object(pdf_preview.Poppler, "discover", return_value=None):
            p = self.service.create_project(list(bundle), "Read PDFs in the client")["project"]
            self.assertFalse(self.service.capabilities()["pdf_page_preview"]["available"])
            self.assertEqual(
                self.service.source(p["id"], "sheet_1")[:2],
                (bundle["plate.pdf"], "application/pdf"),
            )
            with self.assertRaisesRegex(ValueError, "require pdfinfo and pdftoppm"):
                self.service.source_page(p["id"], "sheet_1", 1)
            view = self.service.submit_proposal(p["id"], pdf_proposal(), p["revision"])
            self.assertEqual(view["project"]["status"], "awaiting_input")
            self.assertEqual(
                [(c["source_id"], c["status"]) for c in view["pdf_page_citations"]],
                [("sheet_1", "deferred"), ("sheet_2", "deferred")],
            )

    @unittest.skipUnless(HAS_POPPLER, "install Poppler with process limit support")
    def test_geometry_repair_checks_retained_pdf_evidence_after_deferred_submission(self):
        bundle = pdf_bundle(self.inputs)
        initial = pdf_proposal()
        initial["measurements"][0]["evidence"][0]["page"] = 3  # sheet_1 has two pages.
        with patch.object(pdf_preview.Poppler, "discover", return_value=None):
            p = self.service.create_project(list(bundle), "Verify a synthetic plate")["project"]
            submitted = self.service.submit_proposal(p["id"], initial, p["revision"])
            self.assertEqual(submitted["pdf_page_citations"][0]["status"], "deferred")
        awaiting_review = self.service.answer(p["id"], {"thickness": {"value": 6, "unit": "mm"}})
        p = awaiting_review["project"]
        self.assertEqual(p["status"], "awaiting_review")
        self.assertEqual(p["measurements"]["length"]["evidence"][0]["page"], 3)
        replacement = pdf_proposal()  # All of the proposal's own citations are valid.
        replacement["measurements"][2].update(value=6, status="observed")
        replacement["design"]["notes"] = "Updated geometry notes"
        with self.assertRaisesRegex(
            ValueError,
            r"Retained measurement evidence for sheet_1: page 3 is out of range .*new project",
        ):
            self.service.submit_proposal(p["id"], replacement, p["revision"])
        self.assertEqual(self.service.get_project(p["id"]), awaiting_review)

    @unittest.skipUnless(HAS_POPPLER, "install Poppler with process limit support")
    def test_preview_rejects_malformed_tampered_and_raster_sources(self):
        (self.inputs / "malformed.pdf").write_bytes(b"%PDF-1.4\nnot a real PDF")
        pdf_bundle(self.inputs)
        p = self.service.create_project(
            ["malformed.pdf", "plate.pdf", "drawing.png"], "Test invalid previews"
        )["project"]
        with self.assertRaisesRegex(ValueError, "Malformed or unreadable PDF"):
            self.service.source_page(p["id"], "sheet_1", 1)
        with self.assertRaisesRegex(ValueError, "raster drawings"):
            self.service.source_page(p["id"], "sheet_3", 1)
        with Orchestrator(self.service.workspace) as runtime:
            runtime.store.path(p["sources"][1]["path"]).write_bytes(
                synthetic_pdf((100, 100, "Changed"))
            )
        with self.assertRaisesRegex(ValueError, "Source checksum mismatch"):
            self.service.source_page(p["id"], "sheet_2", 1)

    def test_direct_provider_transport_receives_both_original_pdfs(self):
        bundle = pdf_bundle(self.inputs)
        transport = Mock(
            return_value={
                "id": "synthetic-pdf-test",
                "model": "fake-vision-model",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": json.dumps(pdf_proposal())}],
                    }
                ],
                "usage": {"input_tokens": 100, "output_tokens": 100},
            }
        )
        interpreter = OpenAIInterpreter(ModelConfig("fake-vision-model"), transport)
        with Orchestrator(self.service.workspace, interpreter=interpreter) as runtime:
            p = runtime.create_drawing([self.inputs / name for name in bundle], "Fake transport")
            self.assertEqual(runtime.run(p.id).status, "awaiting_input")
        transport.assert_called_once()
        content = transport.call_args.args[0]["input"][0]["content"]
        for index, original in enumerate(bundle.values(), 1):
            label, attachment = content[index * 2 - 1 : index * 2 + 1]
            self.assertEqual(label["text"], f"Source sheet ID: sheet_{index}")
            self.assertEqual(attachment["type"], "input_file")
            self.assertEqual(attachment["filename"], f"sheet_{index}.pdf")
            prefix, data = attachment["file_data"].split(",", 1)
            self.assertEqual(prefix, "data:application/pdf;base64")
            self.assertEqual(base64.b64decode(data), original)


@unittest.skipUnless(HAS_POPPLER, "install Poppler with process limit support")
class PDFLimitTests(unittest.TestCase):
    def test_process_output_and_wall_time_are_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "output exceeds its size limit"):
                pdf_preview.Poppler._run(
                    directory,
                    [sys.executable, "-c", "import os; os.write(1, b'x' * 100000)"],
                    1024,
                )
            with (
                patch.object(pdf_preview, "WALL_SECONDS", 0.2),
                self.assertRaisesRegex(ValueError, "timed out"),
            ):
                pdf_preview.Poppler._run(
                    directory, [sys.executable, "-c", "import time; time.sleep(30)"], 1024
                )

    def test_password_error_is_classified_without_exposing_diagnostics(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            self.assertRaisesRegex(ValueError, "^Encrypted PDFs are not supported"),
        ):
            pdf_preview.Poppler._run(
                directory,
                [sys.executable, "-c", "import sys; sys.exit('Incorrect password - detail')"],
                1024,
                inspect=True,
            )


def protocol_test(function):
    @functools.wraps(function)
    def run(self):
        from mcp import Client

        async def scenario():
            async with Client(self.server, read_timeout_seconds=30) as client:
                self.client = client
                await function(self)

        asyncio.run(scenario())

    return run


@unittest.skipUnless(HAS_MCP, "install the mcp extra")
class MCPProtocolTests(unittest.TestCase):
    def setUp(self):

        from cad_generate.mcp_server import create_server

        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.server = create_server(self.root / "workspace", [REPO])

    async def call(self, name, arguments=None):
        result = await self.client.call_tool(name, arguments or {})
        self.assertFalse(result.is_error, result.content)
        return result.structured_content

    async def create(self):
        return await self.call(
            "cad_create_project",
            {"drawing_paths": [str(DRAWING)], "request": "Reconstruct this plate"},
        )

    @protocol_test
    async def test_discovery_schemas_resources_and_native_image_content(self):
        tools = {t.name: t for t in (await self.client.list_tools()).tools}
        self.assertEqual(len(tools), 15)
        self.assertTrue(tools["cad_get_project"].annotations.read_only_hint)
        self.assertTrue(tools["cad_get_source_page"].annotations.read_only_hint)
        self.assertFalse(tools["cad_approve"].annotations.read_only_hint)
        schema = await self.client.read_resource("cad://schemas/drawing-proposal")
        self.assertIn("design", json.loads(schema.contents[0].text)["properties"])
        view = await self.create()
        pid = view["project"]["id"]
        image = await self.client.call_tool(
            "cad_get_source", {"project_id": pid, "source_id": "sheet_1"}
        )
        self.assertFalse(image.is_error)
        blocks = [c for c in image.content if c.type == "image"]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(base64.b64decode(blocks[0].data), DRAWING.read_bytes())
        record = await self.client.read_resource(f"cad://projects/{pid}")
        self.assertEqual(json.loads(record.contents[0].text)["project"]["id"], pid)

    @protocol_test
    async def test_tool_errors_leave_project_unchanged(self):
        p = (await self.create())["project"]
        for name, arguments in [
            (
                "cad_submit_proposal",
                {
                    "project_id": p["id"],
                    "expected_revision": p["revision"] - 1,
                    "proposal": proposal(),
                },
            ),
            ("cad_approve", {"project_id": p["id"], "fingerprint": "unreviewed"}),
            ("cad_read_artifact", {"project_id": p["id"], "artifact_id": "../../etc/passwd"}),
        ]:
            with self.subTest(tool=name):
                result = await self.client.call_tool(name, arguments)
                self.assertTrue(result.is_error)
        self.assertEqual(
            (await self.call("cad_get_project", {"project_id": p["id"]}))["project"], p
        )

    @unittest.skipUnless(HAS_CAD, "install the cad extra")
    @protocol_test
    async def test_full_protocol_workflow_generates_and_retrieves_real_cad(self):
        p = (await self.create())["project"]
        data = proposal()
        data["measurements"][0]["evidence"][0]["region"] = [0.1, 0.1, 0.2, 0.2]
        view = await self.call(
            "cad_submit_proposal",
            {"project_id": p["id"], "expected_revision": p["revision"], "proposal": data},
        )
        self.assertEqual(view["pending_questions"][0]["measurement_key"], "thickness")
        p = (
            await self.call(
                "cad_answer_questions",
                {"project_id": p["id"], "answers": {"thickness": {"value": 6, "unit": "mm"}}},
            )
        )["project"]
        self.assertEqual(p["status"], "awaiting_review")
        view = await self.call(
            "cad_approve", {"project_id": p["id"], "fingerprint": p["review_fingerprint"]}
        )
        self.assertEqual(view["project"]["status"], "completed")
        artifacts = {a["kind"]: a for a in view["artifacts"]}
        self.assertTrue(all(a["accepted"] for a in artifacts.values()))
        report_resource = await self.client.read_resource(artifacts["validation_report"]["uri"])
        report = json.loads(base64.b64decode(report_resource.contents[0].blob))
        self.assertTrue(all(c["status"] == "pass" for c in report["checks"]))
        stl = artifacts["stl"]
        result = bytearray()
        offset = 0
        while offset is not None:
            chunk = await self.call(
                "cad_read_artifact",
                {
                    "project_id": p["id"],
                    "artifact_id": stl["id"],
                    "offset": offset,
                    "length": 65536,
                },
            )
            content = base64.b64decode(chunk["data_base64"])
            self.assertEqual(hashlib.sha256(content).hexdigest(), chunk["chunk_sha256"])
            result.extend(content)
            offset = chunk["next_offset"]
        self.assertEqual(hashlib.sha256(result).hexdigest(), stl["sha256"])
        usage = await self.call("cad_get_usage", {"project_id": p["id"]})
        self.assertEqual(usage["model_calls"], [])
        stale = await self.client.call_tool(
            "cad_submit_proposal",
            {"project_id": p["id"], "expected_revision": p["revision"], "proposal": data},
        )
        self.assertTrue(stale.is_error)


@unittest.skipUnless(HAS_MCP, "install the mcp extra")
class MCPStdioTests(unittest.TestCase):
    @unittest.skipUnless(HAS_CAD and HAS_POPPLER, "install the cad extra and Poppler")
    def test_synthetic_pdf_bundle_to_reviewed_cad_over_stdio(self):
        from mcp import Client, StdioServerParameters
        from mcp.types import ImageContent
        from PIL import Image

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = pdf_bundle(root)
            server = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-m",
                    "cad_generate.mcp_server",
                    "--workspace",
                    str(root / "workspace"),
                    "--input-root",
                    str(root),
                ],
                env={"OPENAI_API_KEY": "", "CAD_MODEL_VISION": ""},
                cwd=REPO,
            )

            async def scenario():
                async with Client(server, read_timeout_seconds=120) as client:

                    async def tool(name, **arguments):
                        result = await client.call_tool(name, arguments)
                        self.assertFalse(result.is_error, result.content)
                        return result

                    async def rejected(name, message, **arguments):
                        result = await client.call_tool(name, arguments)
                        self.assertTrue(result.is_error, result.content)
                        self.assertRegex(result.content[0].text, message)

                    capabilities = (await tool("cad_get_capabilities")).structured_content
                    limits = capabilities["pdf_page_preview"]
                    self.assertTrue(limits["available"])
                    data = pdf_proposal()
                    created = await tool(
                        "cad_create_project",
                        drawing_paths=list(bundle),
                        request="Synthetic engineering drawing bundle (manual regression fixture)",
                        outputs=data["intent"]["outputs"],
                    )
                    p = created.structured_content["project"]
                    pid = p["id"]
                    for source_id, filename in zip(("sheet_1", "sheet_2"), bundle, strict=True):
                        original = await tool("cad_get_source", project_id=pid, source_id=source_id)
                        self.assertEqual(
                            [block.type for block in original.content], ["text", "resource_link"]
                        )
                        resource = await client.read_resource(original.content[1].uri)
                        self.assertEqual(
                            base64.b64decode(resource.contents[0].blob), bundle[filename]
                        )
                        (root / filename).unlink()  # Previews must use the preserved copy.

                    for source_id, page, count, filename, orientation in [
                        ("sheet_1", 1, 2, "plate.pdf", "landscape"),
                        ("sheet_1", 2, 2, "plate.pdf", "portrait"),
                        ("sheet_2", 1, 1, "detail.pdf", "square"),
                    ]:
                        preview = await tool(
                            "cad_get_source_page", project_id=pid, source_id=source_id, page=page
                        )
                        info, image = preview.content
                        self.assertIsInstance(image, ImageContent)
                        self.assertEqual(image.mime_type, "image/png")
                        meta = json.loads(info.text)
                        self.assertEqual(
                            (meta["source_id"], meta["page"], meta["page_count"]),
                            (source_id, page, count),
                        )
                        self.assertEqual(meta["original_name"], filename)
                        self.assertEqual(
                            meta["sha256"], hashlib.sha256(bundle[filename]).hexdigest()
                        )
                        png = base64.b64decode(image.data, validate=True)
                        self.assertEqual(len(png), meta["png_bytes"])
                        self.assertLessEqual(len(png), limits["max_png_bytes"])
                        with Image.open(BytesIO(png)) as decoded:
                            self.assertEqual(decoded.format, "PNG")
                            w, h = decoded.size
                            decoded.load()
                            self.assertIsNotNone(
                                decoded.convert("L").point(lambda x: 255 - x).getbbox()
                            )
                        self.assertEqual((w, h), (meta["width_px"], meta["height_px"]))
                        self.assertLessEqual(max(w, h), limits["max_edge_px"])
                        self.assertEqual(
                            "landscape" if w > h else "portrait" if w < h else "square", orientation
                        )

                    await rejected(
                        "cad_get_source_page",
                        "out of range",
                        project_id=pid,
                        source_id="sheet_1",
                        page=3,
                    )
                    await rejected(
                        "cad_get_source_page",
                        "out of range",
                        project_id=pid,
                        source_id="sheet_2",
                        page=2,
                    )
                    data["measurements"][3]["evidence"][0]["page"] = 2
                    await rejected(
                        "cad_submit_proposal",
                        "sheet_2.*out of range",
                        project_id=pid,
                        expected_revision=p["revision"],
                        proposal=data,
                    )
                    self.assertEqual(
                        (await tool("cad_get_project", project_id=pid)).structured_content[
                            "project"
                        ],
                        p,
                    )
                    data["measurements"][3]["evidence"][0]["page"] = 1
                    submitted = (
                        await tool(
                            "cad_submit_proposal",
                            project_id=pid,
                            expected_revision=p["revision"],
                            proposal=data,
                        )
                    ).structured_content
                    self.assertEqual(submitted["project"]["status"], "awaiting_input")
                    self.assertEqual(
                        submitted["pdf_page_citations"],
                        [
                            {"source_id": "sheet_1", "status": "checked", "page_count": 2},
                            {"source_id": "sheet_2", "status": "checked", "page_count": 1},
                        ],
                    )
                    review = (
                        await tool(
                            "cad_answer_questions",
                            project_id=pid,
                            answers={"thickness": {"value": 6, "unit": "mm"}},
                        )
                    ).structured_content["project"]
                    self.assertEqual(review["status"], "awaiting_review")
                    await rejected("cad_approve", "stale", project_id=pid, fingerprint="0" * 64)
                    self.assertFalse(
                        (await tool("cad_get_project", project_id=pid)).structured_content[
                            "project"
                        ]["tasks"]
                    )
                    done = (
                        await tool(
                            "cad_approve",
                            project_id=pid,
                            fingerprint=review["review_fingerprint"],
                        )
                    ).structured_content
                    self.assertEqual(done["project"]["status"], "completed")
                    artifacts = {a["kind"]: a for a in done["artifacts"]}

                    async def verified(kind):
                        artifact = artifacts[kind]
                        self.assertTrue(artifact["accepted"])
                        result = await client.read_resource(artifact["uri"])
                        blob = base64.b64decode(result.contents[0].blob)
                        self.assertEqual(hashlib.sha256(blob).hexdigest(), artifact["sha256"])
                        return blob

                    report = json.loads(await verified("validation_report"))
                    checks = {check["name"]: check["status"] for check in report["checks"]}
                    self.assertEqual(checks["glb_bounds"], "pass")
                    self.assertEqual(checks["stl_mesh"], "pass")
                    self.assertTrue(all(status == "pass" for status in checks.values()))
                    self.assertTrue((await verified("glb")).startswith(b"glTF\x02\x00\x00\x00"))
                    self.assertTrue((await verified("step")).startswith(b"ISO-10303-21;"))
                    self.assertGreater(len(await verified("stl")), 84)
                    usage = (await tool("cad_get_usage", project_id=pid)).structured_content
                    self.assertEqual(usage["model_calls"], [])

            asyncio.run(scenario())

    def test_stdio_roundtrip_resume_and_legacy_client(self):
        from mcp import Client, StdioServerParameters

        with tempfile.TemporaryDirectory() as root:
            server = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-m",
                    "cad_generate.mcp_server",
                    "--workspace",
                    root,
                    "--input-root",
                    str(REPO),
                ],
                cwd=REPO,
            )

            async def scenario():
                async with Client(server, read_timeout_seconds=30) as client:
                    result = await client.call_tool(
                        "cad_create_project",
                        {
                            "drawing_paths": [str(DRAWING)],
                            "request": "Protocol integration fixture",
                        },
                    )
                    self.assertFalse(result.is_error, result.content)
                    p = result.structured_content["project"]
                    result = await client.call_tool(
                        "cad_submit_proposal",
                        {
                            "project_id": p["id"],
                            "expected_revision": p["revision"],
                            "proposal": proposal(),
                        },
                    )
                    self.assertFalse(result.is_error, result.content)
                    self.assertEqual(
                        result.structured_content["project"]["status"], "awaiting_input"
                    )
                # A fresh process using the classic initialize handshake must read and resume
                # exactly the same persisted state. Existing desktop hosts use this protocol.
                async with Client(server, mode="legacy", read_timeout_seconds=30) as client:
                    result = await client.call_tool(
                        "cad_answer_questions",
                        {
                            "project_id": p["id"],
                            "answers": {"thickness": {"value": 6, "unit": "mm"}},
                        },
                    )
                    self.assertFalse(result.is_error, result.content)
                    self.assertEqual(
                        result.structured_content["project"]["status"], "awaiting_review"
                    )
                    self.assertTrue(result.structured_content["project"]["review_fingerprint"])
                    result = await client.call_tool("cad_get_usage", {"project_id": p["id"]})
                    self.assertEqual(result.structured_content["model_calls"], [])

            asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
