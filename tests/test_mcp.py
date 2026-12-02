import asyncio
import base64
import functools
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cad_generate.mcp_service import CADService
from cad_generate.runtime import Orchestrator

REPO = Path(__file__).resolve().parents[1]
DRAWING = REPO / "evaluation/seed-v1/inputs/c-8ca9cf9d2d69/drawing.png"
FIXTURE = REPO / "examples/mounting_plate.proposal.json"
HAS_MCP = importlib.util.find_spec("mcp") is not None
HAS_CAD = importlib.util.find_spec("cadquery") is not None


def proposal(complete=False):
    value = json.loads(FIXTURE.read_text())
    if complete:
        value["measurements"][2].update(value=6, status="observed")
    return value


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
        self.assertEqual(len(tools), 14)
        self.assertTrue(tools["cad_get_project"].annotations.read_only_hint)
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
