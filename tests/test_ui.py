import base64
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from cad_generate.models_api import OpenAIInterpreter
from cad_generate.runtime.engine import Orchestrator
from cad_generate.runtime.models import Answer, DrawingProposal
from cad_generate.ui_server import BODY_LIMIT, FILES, UPLOAD_LIMIT, WorkbenchServer

DEMO = FILES / "demo"
IMAGE = (DEMO / "mounting_plate.png").read_bytes()
PROPOSAL = (DEMO / "mounting_plate.proposal.json").read_text()
HAS_CAD = bool(importlib.util.find_spec("cadquery"))
HAS_PIL = bool(importlib.util.find_spec("PIL"))
UPLOAD_OUTPUTS = ["step", "stl", "glb", "dxf", "cadquery_script", "model_spec"]


def encoded(name, content=IMAGE):
    return {"name": name, "data": base64.b64encode(content).decode()}


def upload_payload(files, *, interpreter="external_agent", prompt="Rebuild"):
    return {"prompt": prompt, "files": files, "interpreter": interpreter}


def completed_response(proposal):
    return {
        "status": "completed",
        "usage": {"output_tokens": 12},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": proposal}]}],
    }


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"OPENAI_API_KEY": "", "CAD_MODEL_VISION": ""})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name)
        self.transport = None
        self.server = WorkbenchServer(
            self.workspace,
            0,
            interpreter_factory=lambda: OpenAIInterpreter(transport=self.transport),
        )
        listener = threading.Thread(target=self.server.serve_forever, daemon=True)
        listener.start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            listener.join(timeout=3)

        self.addCleanup(stop)

    def http(
        self, method, path, data=None, headers=None, *, raw=None, timeout=45, credentials=True
    ):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=timeout)
        supplied = {"Host": self.server.host_header}
        if method == "POST" and credentials:
            supplied.update(
                {
                    "Origin": self.server.origin,
                    "X-CAD-Workbench": "1",
                    "Content-Type": "application/json",
                }
            )
        supplied.update(headers or {})
        try:
            connection.request(
                method, path, json.dumps(data).encode() if data is not None else raw, supplied
            )
            response = connection.getresponse()
            content = response.read()
            return response.status, response.headers, content
        finally:
            connection.close()

    def api(self, method, path, body=None, status=200, **kwargs):
        code, headers, result = self.http(method, path, body, **kwargs)
        response = json.loads(result)
        self.assertEqual(code, status, response)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        return response

    def sample_review(self):
        sample = self.api("POST", "/api/sample", {}, 201)
        self.assertEqual(sample["mode"], "pre-authored")
        self.assertEqual(sample["artifacts"], [])
        self.assertEqual(sample["questions"][0]["measurement_key"], "thickness")
        path = f"/api/projects/{sample['id']}"
        original = f"{path}/sources/sheet_1/original"
        code, headers, data = self.http("GET", original)
        self.assertEqual((code, data), (200, IMAGE))
        self.assertIn('attachment; filename="mounting_plate.png"', headers["Content-Disposition"])
        self.assertEqual(
            self.http("GET", f"{path}/sources/sheet_1/preview")[1]["Content-Type"], "image/png"
        )
        reviewed = self.api(
            "POST",
            f"{path}/answer",
            {
                "question_id": sample["questions"][0]["id"],
                "value": 6,
                "unit": "mm",
            },
        )
        self.assertEqual(reviewed["status"], "awaiting_review")
        self.assertEqual(len(reviewed["proposal"]["design"]["features"]), 5)
        return path, reviewed

    def test_loopback_headers_and_request_limits(self):
        status, headers, page = self.http("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Try sample", page)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.http("GET", "/model-viewer.min.js")[0], 200)
        for path in ("/../pyproject.toml", "/ui_assets/demo/mounting_plate.png", "/.env"):
            self.api("GET", path, status=404)
        self.api("GET", "/api/projects", status=403, headers={"Host": "rebound.invalid"})
        _, denied_headers, _ = self.http("POST", "/api/sample", {}, headers={"Origin": "null"})
        self.assertIsNone(denied_headers.get("Access-Control-Allow-Origin"))
        self.api("POST", "/api/sample", {}, 403, headers={"Origin": "https://untrusted.invalid"})
        self.api("POST", "/api/sample", {}, 403, credentials=False)
        self.api("POST", "/api/sample", {}, 403, headers={"X-CAD-Workbench": "no"})
        self.api("POST", "/api/sample", {}, 415, headers={"Content-Type": "text/plain"})
        self.api(
            "POST", "/api/sample", status=400, headers={"Transfer-Encoding": "chunked"}, raw=b""
        )
        self.api(
            "POST",
            "/api/upload",
            status=413,
            raw=b"",
            headers={"Content-Length": str(BODY_LIMIT + 1)},
        )
        self.api("POST", "/api/sample", status=400, raw=b'{"a":1,"a":2}')
        self.api("POST", "/api/sample", status=400, raw=b'{"value":NaN}')
        self.assertEqual(self.api("GET", "/api/projects")["projects"], [])

    @unittest.skipUnless(HAS_CAD, "CadQuery extra is required")
    def test_offline_review_current_downloads_and_revision(self):
        path, review = self.sample_review()
        old_fingerprint = review["review_fingerprint"]
        self.api("POST", f"{path}/approve", {"fingerprint": "f" * 64}, 409)
        self.api("GET", f"{path}/artifacts/{'1' * 64}/preview", status=404)
        result = self.api("POST", f"{path}/approve", {"fingerprint": old_fingerprint})
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["accepted_fingerprint"], old_fingerprint)
        artifacts = {a["kind"]: a for a in result["artifacts"]}
        self.assertTrue(
            {"step", "stl", "glb", "cadquery_script", "validation_report"} <= artifacts.keys()
        )
        for a in artifacts.values():
            code, headers, content = self.http("GET", f"{path}/artifacts/{a['id']}/download")
            self.assertEqual(code, 200)
            self.assertIn("attachment", headers["Content-Disposition"])
            self.assertTrue(content)
        glb = f"{path}/artifacts/{artifacts['glb']['id']}/preview"
        code, headers, content = self.http("GET", glb)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "model/gltf-binary")
        self.assertEqual(content[:4], b"glTF")
        correction = {"key": "length", "value": 82, "unit": "mm", "revision": result["revision"]}
        self.api("POST", f"{path}/revise", {**correction, "revision": review["revision"]}, 409)
        changed = self.api("POST", f"{path}/revise", correction)
        self.assertEqual(changed["status"], "awaiting_review")
        self.assertNotEqual(changed["review_fingerprint"], old_fingerprint)
        self.assertEqual(changed["artifacts"], [])
        self.assertIsNone(changed["accepted_fingerprint"])
        self.api("GET", glb, status=404)
        self.api("GET", f"{path}/artifacts/{artifacts['step']['id']}/download", status=404)
        self.api("POST", f"{path}/approve", {"fingerprint": old_fingerprint}, 409)
        result = self.api("POST", f"{path}/approve", {"fingerprint": changed["review_fingerprint"]})
        self.assertEqual(result["status"], "completed")
        self.api("GET", glb, status=404)
        record = next(
            a
            for t in self.server.app.store.get(result["id"]).tasks.values()
            if t.outcome
            for a in t.outcome.artifacts
            if a.kind == "glb"
        )
        self.server.app.store.path(record.path).write_bytes(b"tampered")
        self.api("GET", f"{path}/artifacts/{record.id}/download", status=409)

    def test_revision_rechecks_under_runtime_lock(self):
        path, review = self.sample_review()
        # Simulate CLI/MCP committing after the UI has fetched its snapshot but before
        # the UI runtime takes its lock. Only the external correction may survive.
        original = Orchestrator.revise

        def racing_revise(runtime, project_id, key, answer, **kwargs):
            with Orchestrator(self.workspace) as external:
                original(external, project_id, "width", Answer(value=52, unit="mm"))
            return original(runtime, project_id, key, answer, **kwargs)

        with patch.object(Orchestrator, "revise", racing_revise):
            self.api(
                "POST",
                f"{path}/revise",
                {
                    "key": "length",
                    "value": 81,
                    "unit": "mm",
                    "revision": review["revision"],
                },
                422,
            )
        current = self.api("GET", path)
        values = {m["key"]: m["value"] for m in current["measurements"]}
        self.assertEqual((values["length"], values["width"]), (80, 52))

    @unittest.skipUnless(HAS_PIL, "image intake needs Pillow (CAD extra)")
    def test_upload_validation_and_order(self):
        upload = "/api/upload"
        for bad in (
            [],
            [encoded("a.png")] * 9,
            [encoded("../x.png")],
            [encoded("x.pdf", b"bad")],
            [encoded("x.png", b"bad")],
            [encoded("x.jpg")],
            [{"name": "x.png", "data": "😬"}],
            [encoded("x.svg")],
            [{"name": "x.png", "path": "/etc/passwd"}],
        ):
            with self.subTest(kind=str(bad)[:50]):
                self.api("POST", upload, upload_payload(bad), 400)
        payload = upload_payload([encoded("a.png")])
        self.api("POST", upload, {**payload, "interpreter": "pre-authored"}, 400)
        self.api("POST", upload, {**payload, "interpreter": []}, 400)
        self.api("POST", upload, {"prompt": "Rebuild", "files": payload["files"]}, 400)
        self.api("POST", upload, {**payload, "outputs": UPLOAD_OUTPUTS[:-1]}, 400)
        with patch("cad_generate.ui_server.UPLOAD_LIMIT", len(IMAGE) * 2 - 1):
            self.api("POST", upload, upload_payload([encoded("a.png")] * 2), 413)
        self.assertEqual(self.api("GET", "/api/projects")["projects"], [])
        project = self.api(
            "POST",
            upload,
            upload_payload([encoded("z.png"), encoded("a.png")], interpreter="provider"),
            201,
        )
        self.assertEqual(
            [(s["id"], s["name"]) for s in project["sources"]],
            [("sheet_1", "z.png"), ("sheet_2", "a.png")],
        )
        self.assertEqual(project["status"], "created")
        self.assertEqual(project["mode"], "provider")
        self.assertEqual(project["intent"]["outputs"], UPLOAD_OUTPUTS)
        self.assertIsNone(project["proposal"])
        path = f"/api/projects/{project['id']}"
        self.api("POST", f"{path}/run", {"consent": False}, 403)
        self.api("POST", f"{path}/run", {"consent": True}, 503)
        source = self.server.app.store.get(project["id"]).sources[0]
        with self.server.app.store.path(source.path).open("ab") as stream:
            stream.truncate(UPLOAD_LIMIT + 1)
        self.api("GET", f"{path}/sources/sheet_1/original", status=409)

    @unittest.skipUnless(HAS_PIL, "image intake needs Pillow (CAD extra)")
    def test_agent_upload_handoff_and_review_gate(self):
        def unexpected_provider():
            self.fail("External-agent upload must not initialize the provider")

        self.server.app.interpreter_factory = unexpected_provider
        with patch.dict(os.environ, {"OPENAI_API_KEY": "dummy", "CAD_MODEL_VISION": "mock-model"}):
            project = self.api("POST", "/api/upload", upload_payload([encoded("user.png")]), 201)
        self.assertEqual(project["mode"], "external_agent")
        self.assertEqual(project["status"], "awaiting_interpretation")
        self.assertEqual(project["intent"]["outputs"], UPLOAD_OUTPUTS)
        self.assertIsNone(project["proposal"])
        self.assertIsNone(project["review_fingerprint"])
        self.assertEqual(project["artifacts"], [])
        path = f"/api/projects/{project['id']}"
        self.assertEqual(self.http("GET", f"{path}/sources/sheet_1/original")[2], IMAGE)
        self.api("POST", f"{path}/approve", {"fingerprint": "f" * 64}, 409)

        proposal = json.loads(PROPOSAL)
        # An external client uses the same durable runtime as the MCP submission tool.
        with Orchestrator(self.workspace) as external:
            for outputs in (
                [fmt for fmt in UPLOAD_OUTPUTS if fmt != "dxf"],
                [*UPLOAD_OUTPUTS, "obj"],
            ):
                with self.subTest(outputs=outputs):
                    proposal["intent"]["outputs"] = outputs
                    with self.assertRaisesRegex(
                        ValueError, "changed explicitly requested deliverables"
                    ):
                        external.submit_proposal(
                            project["id"],
                            DrawingProposal.model_validate(proposal),
                            project["revision"],
                        )
            self.assertIsNone(self.api("GET", path)["proposal"])
            proposal["intent"]["outputs"] = UPLOAD_OUTPUTS
            external.submit_proposal(
                project["id"], DrawingProposal.model_validate(proposal), project["revision"]
            )

        current = self.api("GET", path)
        review = self.api(
            "POST",
            f"{path}/answer",
            {"question_id": current["questions"][0]["id"], "value": 6, "unit": "mm"},
        )
        self.assertEqual(review["status"], "awaiting_review")
        self.assertIsNone(review["accepted_fingerprint"])
        self.assertEqual(review["artifacts"], [])
        self.assertEqual(review["tasks"], [])
        self.api("GET", f"{path}/artifacts/{'1' * 64}/download", status=404)
        if HAS_CAD:
            fingerprint = review["review_fingerprint"]
            result = self.api("POST", f"{path}/approve", {"fingerprint": fingerprint})
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["accepted_fingerprint"], fingerprint)
            exports = {a["kind"]: a["id"] for a in self.api("GET", path)["artifacts"]}
            for kind in ("glb", "stl", "step", "dxf"):
                with self.subTest(kind=kind):
                    status, headers, content = self.http(
                        "GET", f"{path}/artifacts/{exports[kind]}/download"
                    )
                    self.assertEqual(status, 200)
                    self.assertIn("attachment", headers["Content-Disposition"])
                    self.assertTrue(content)

    @unittest.skipUnless(HAS_PIL, "mock provider image intake needs Pillow (CAD extra)")
    def test_durable_mock_provider_failure_retry_and_intent_choice(self):
        entered, release = threading.Event(), threading.Event()
        requests = []
        proposal = json.loads(PROPOSAL)
        proposal["intent"]["outputs"] = UPLOAD_OUTPUTS
        clarification = {
            **proposal,
            "design": None,
            "measurements": [],
            "intent_questions": [
                {
                    "target": "purpose",
                    "prompt": "How will this model be used?",
                    "choices": ["engineering", "printing"],
                },
            ],
        }

        def mock_transport(body):
            requests.append(body)
            if len(requests) == 1:
                entered.set()
                if not release.wait(timeout=6):
                    raise AssertionError("Mock provider was not released")
                raise RuntimeError("secret-provider-payload")
            if len(requests) == 2:
                return completed_response(json.dumps(clarification))
            return completed_response(json.dumps(proposal))

        self.transport = mock_transport
        with patch.dict(os.environ, {"OPENAI_API_KEY": "dummy", "CAD_MODEL_VISION": "mock-model"}):
            project = self.api(
                "POST",
                "/api/upload",
                upload_payload(
                    [encoded("user.png")], interpreter="provider", prompt="Interpret this part"
                ),
                201,
            )
            self.assertEqual(requests, [])
            path = f"/api/projects/{project['id']}"
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.api, "POST", f"{path}/run", {"consent": True}, 502)
                try:
                    self.assertTrue(entered.wait(timeout=4))
                    self.assertEqual(self.api("GET", path, timeout=1)["id"], project["id"])
                    self.assertTrue(self.api("GET", "/api/projects", timeout=1)["provider_enabled"])
                    self.api("POST", "/api/sample", {}, 409, timeout=1)
                finally:
                    release.set()
                error = future.result(timeout=5)
            self.assertEqual(error["project_id"], project["id"])
            self.assertNotIn("secret-provider-payload", json.dumps(error))
            self.assertIsNone(self.api("GET", path)["proposal"])
            current = self.api("POST", f"{path}/run", {"consent": True})
            q = current["questions"][0]
            self.assertEqual(q["intent_target"], "purpose")
            choice = {"question_id": q["id"], "choice": "engineering", "consent": False}
            self.api("POST", f"{path}/choose", choice, 403)
            self.assertEqual(len(requests), 2)
            current = self.api("POST", f"{path}/choose", {**choice, "consent": True})
            self.assertEqual(current["questions"][0]["measurement_key"], "thickness")
            self.assertEqual(requests[0]["model"], "mock-model")
            attached = requests[0]["input"][0]["content"][-1]["image_url"]
            self.assertEqual(base64.b64decode(attached.split(",", 1)[1]), IMAGE)

    @unittest.skipUnless(HAS_PIL, "Pillow is used to create the PDF test fixture")
    def test_pdf_preview(self):
        from PIL import Image

        pdf = BytesIO()
        Image.new("RGB", (320, 160), "white").save(
            pdf, "PDF", save_all=True, append_images=[Image.new("RGB", (160, 320), "white")]
        )
        cover = BytesIO()
        Image.new("RGB", (240, 160), "white").save(cover, "PDF")
        originals = {"sheets.pdf": pdf.getvalue(), "cover.pdf": cover.getvalue()}
        for order in (["sheets.pdf", "cover.pdf"], ["cover.pdf", "sheets.pdf"]):
            with self.subTest(order=order):
                project = self.api(
                    "POST",
                    "/api/upload",
                    upload_payload([encoded(name, originals[name]) for name in order]),
                    201,
                )
                self.assertEqual(project["status"], "awaiting_interpretation")
                self.assertEqual(
                    [(s["id"], s["name"]) for s in project["sources"]],
                    list(zip(("sheet_1", "sheet_2"), order)),
                )
                for sheet in project["sources"]:
                    source = f"/api/projects/{project['id']}/sources/{sheet['id']}"
                    self.assertEqual(
                        self.http("GET", f"{source}/original")[2], originals[sheet["name"]]
                    )
        source = f"/api/projects/{project['id']}/sources/sheet_2"
        if self.server.app.poppler:
            status, headers, preview = self.http("GET", f"{source}/preview/2")
            self.assertEqual(status, 200)
            self.assertEqual(headers["X-PDF-Pages"], "2")
            with Image.open(BytesIO(preview)) as rendered:
                self.assertGreater(rendered.height, rendered.width)
            self.api("GET", f"{source}/preview/3", status=422)
        else:
            self.api("GET", f"{source}/preview/1", status=404)
