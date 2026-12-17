"""Loopback browser workbench over the existing durable drawing runtime."""

import argparse
import base64
import binascii
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from .models_api import ModelBudgetExceeded, OpenAIInterpreter
from .pdf_preview import Poppler
from .runtime.drawing_flow import parameters, review_fingerprint
from .runtime.engine import Orchestrator
from .runtime.models import UNIT_MM, Answer, DrawingProposal, ProjectStatus
from .runtime.store import ProjectBusy, ProjectStore

LOG = logging.getLogger(__name__)
FILES = files("cad_generate") / "ui_assets"
UPLOAD_LIMIT = 16 * 1024**2
ARTIFACT_LIMIT = 64 * 1024**2  # Matches the CAD worker's per-file export limit.
# Per-file base64 padding and the JSON envelope (including an escaped request).
BODY_LIMIT = ((UPLOAD_LIMIT + 2) // 3) * 4 + 128 * 1024
SMALL_BODY_LIMIT = 16 * 1024
IMAGE_PIXELS = 32_000_000
SOCKET_TIMEOUT = 15
SAMPLE_PROMPT = "Reconstruct the sample mounting plate from the supplied drawing."
_UPLOAD_OUTPUTS = ("step", "stl", "glb", "dxf", "cadquery_script", "model_spec")
HEX_ID = r"[a-f0-9]{32}"
SOURCE_ID = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}"
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/model-viewer.min.js": ("vendor/model-viewer.min.js", "text/javascript; charset=utf-8"),
}
SOURCE_TYPES = {
    ".png": ("image/png", "PNG"),
    ".jpg": ("image/jpeg", "JPEG"),
    ".jpeg": ("image/jpeg", "JPEG"),
    ".webp": ("image/webp", "WEBP"),
    ".pdf": ("application/pdf", None),
}
ARTIFACT_TYPES = {
    "step": "model/step",
    "stl": "model/stl",
    "glb": "model/gltf-binary",
    "cadquery_script": "application/octet-stream",
    "validation_report": "application/json",
    "model_spec": "application/json",
    "dxf": "application/dxf",
}


class RequestError(Exception):
    def __init__(self, status, message, *, project_id=None):
        super().__init__(message)
        self.status, self.project_id = status, project_id


class ProviderFailure(Exception):
    pass


def provider_enabled():
    return all(os.environ.get(key, "").strip() for key in ("OPENAI_API_KEY", "CAD_MODEL_VISION"))


class ConsentedInterpreter:
    def __init__(self, factory, consent):
        self.factory, self.consent = factory, consent

    def interpret(self, project, store, **kwargs):
        if not self.consent:
            raise RequestError(403, "Confirm that the request and drawings may be sent to OpenAI.")
        if not provider_enabled():
            raise RequestError(503, "OpenAI interpretation is not configured on this server.")
        try:
            return self.factory().interpret(project, store, **kwargs)
        except ModelBudgetExceeded:
            raise
        except Exception as exc:  # provider details may include secrets or document contents
            raise ProviderFailure from exc


def require(condition, message, status=400):
    if not condition:
        raise RequestError(status, message)


def fields(value, *keys):
    require(isinstance(value, dict) and set(value) == set(keys), "Unexpected request fields.")


def source_type(name):
    return SOURCE_TYPES.get(Path(name).suffix.lower(), ("application/octet-stream", None))[0]


def safe_attachment(name):
    # Only ASCII filename characters; do not put persisted or uploaded raw text in a header.
    name = re.sub(r"[^a-zA-Z0-9_.-]", "_", name).strip(".")[:120]
    return f'attachment; filename="{name or "download"}"'


def _validated_files(items, root):
    require(isinstance(items, list) and 1 <= len(items) <= 8, "Choose 1–8 drawing files.")
    paths = []
    remaining = UPLOAD_LIMIT
    for index, item in enumerate(items):
        fields(item, "name", "data")
        name, encoded = item["name"], item["data"]
        require(
            isinstance(name, str)
            and 1 <= len(name.encode("utf-8", errors="surrogatepass")) <= 180
            and name == Path(name).name
            and not any(c in name for c in "\\/:\x00")
            and name.isprintable()
            and not name.startswith("."),
            "Each upload must have a simple filename.",
        )
        suffix = Path(name).suffix.lower()
        require(suffix in SOURCE_TYPES, "Upload PNG, JPEG, WebP or PDF drawings only.")
        require(isinstance(encoded, str) and encoded, "Drawing file data is missing.")
        require(len(encoded) <= ((remaining + 2) // 3) * 4, "Upload exceeds 16 MiB.", 413)
        try:
            content = base64.b64decode(encoded, validate=True)
        except ValueError, binascii.Error:
            raise RequestError(400, "Drawing file data is not valid base64.") from None
        require(bool(content), "Drawing files cannot be empty.")
        remaining -= len(content)
        require(remaining >= 0, "Upload exceeds 16 MiB.", 413)
        _check_drawing(content, suffix)
        folder = root / str(index)
        folder.mkdir()
        path = folder / name
        path.write_bytes(content)
        paths.append(path)
    return paths


def _check_drawing(content, suffix):
    if suffix == ".pdf":
        require(
            re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[\r\n]", content) is not None
            and content.rstrip().endswith(b"%%EOF"),
            "PDF header or end marker is invalid.",
        )
        return
    from PIL import Image

    try:
        with Image.open(BytesIO(content), formats=[SOURCE_TYPES[suffix][1]]) as image:
            require(image.width * image.height <= IMAGE_PIXELS, "Image exceeds 32 megapixels.")
            require(not getattr(image, "is_animated", False), "Upload still images only.")
            image.verify()
    except OSError, SyntaxError, ValueError, Image.DecompressionBombError:
        raise RequestError(400, "Image is invalid or does not match its file extension.") from None


def accepted_artifacts(project):
    if (
        project.status != ProjectStatus.COMPLETED
        or not project.drawing_proposal
        or not project.approved_fingerprint
        or project.approved_fingerprint != review_fingerprint(project)
    ):
        return []
    return [
        a
        for state in project.tasks.values()
        if state.status == "succeeded" and state.outcome
        for a in state.outcome.artifacts
        if a.kind in ARTIFACT_TYPES
    ]


def project_summary(project):
    return {
        "id": project.id,
        "title": project.intent.description,
        "status": project.status,
        "updated_at": project.updated_at,
        "revision": project.revision,
    }


class Workbench:
    def __init__(self, workspace, *, interpreter_factory=OpenAIInterpreter):
        self.store = ProjectStore(workspace)
        self.interpreter_factory = interpreter_factory
        self.mutations = threading.Lock()
        self.pdf_slots = threading.BoundedSemaphore(2)
        self.poppler = Poppler.discover()

    def get(self, project_id):
        try:
            project = self.store.get(project_id)
        except KeyError:
            raise RequestError(404, "Drawing project not found.") from None
        require(project.drawing_request, "Drawing project not found.", 404)
        return project

    def detail(self, project):
        proposal = project.drawing_proposal
        accepted = accepted_artifacts(project)
        return {
            **project_summary(project),
            "request": project.drawing_request.prompt,
            "mode": (
                "pre-authored"
                if project.drawing_request.prompt == SAMPLE_PROMPT
                and project.drawing_request.interpreter == "external_agent"
                and proposal is not None
                and any(
                    e.kind == "drawing.proposal_imported" for e in self.store.events(project.id)
                )
                else project.drawing_request.interpreter
            ),
            "intent": project.intent.model_dump(mode="json"),
            "proposal": {
                "summary": proposal.summary,
                "design": proposal.design.model_dump(mode="json") if proposal.design else None,
                "limitations": proposal.limitations,
                "unsupported_reason": proposal.unsupported_reason,
            }
            if proposal
            else None,
            "sources": [
                {
                    "id": s.id,
                    "name": s.original_name,
                    "size_bytes": s.size_bytes,
                    "media_type": source_type(s.path),
                }
                for s in project.sources
            ],
            "measurements": [m.model_dump(mode="json") for m in project.measurements.values()],
            "questions": [q.model_dump(mode="json") for q in project.pending_questions],
            "review_fingerprint": project.review_fingerprint
            if project.status == ProjectStatus.AWAITING_REVIEW
            else None,
            "accepted_fingerprint": project.approved_fingerprint if accepted else None,
            "artifacts": [{"id": a.id, "kind": a.kind, "name": a.name} for a in accepted],
            "tasks": [
                {
                    "id": key,
                    "status": state.status,
                    "attempts": state.attempts,
                    "checks": [c.model_dump(mode="json") for c in state.outcome.checks]
                    if state.outcome
                    else [],
                }
                for key, state in project.tasks.items()
            ],
            "can_revise": bool(proposal and proposal.design and not project.pending_questions)
            and project.status
            in {
                ProjectStatus.AWAITING_REVIEW,
                ProjectStatus.COMPLETED,
                ProjectStatus.FAILED,
            },
        }

    def sample(self, runtime):
        proposal = DrawingProposal.model_validate_json(
            (FILES / "demo" / "mounting_plate.proposal.json").read_bytes()
        )
        with TemporaryDirectory(prefix="cad-sample-") as directory:
            drawing = Path(directory) / "mounting_plate.png"
            drawing.write_bytes((FILES / "demo" / "mounting_plate.png").read_bytes())
            project = runtime.create_drawing(
                [drawing], SAMPLE_PROMPT, proposal=proposal, interpreter="external_agent"
            )
        return runtime.run(project.id)

    def upload(self, runtime, body):
        fields(body, "prompt", "files", "interpreter")
        interpreter = body["interpreter"]
        require(
            interpreter in ("external_agent", "provider"),
            "Choose a supported interpretation method.",
        )
        prompt = body["prompt"]
        require(
            isinstance(prompt, str)
            and 1 <= len(prompt.strip()) <= 16000
            and all(c.isprintable() or c in "\n\r\t" for c in prompt),
            "Write a CAD request of 1–16,000 characters.",
        )
        with TemporaryDirectory(prefix="cad-upload-") as directory:
            paths = _validated_files(body["files"], Path(directory))
            project = runtime.create_drawing(
                paths, prompt.strip(), interpreter=interpreter, outputs=list(_UPLOAD_OUTPUTS)
            )
        return runtime.run(project.id) if interpreter == "external_agent" else project

    @staticmethod
    def dimension(project, key, value, unit):
        require(isinstance(key, str) and key in project.measurements, "Unknown measurement.")
        require(
            type(value) in (int, float) and isinstance(unit, str) and unit in UNIT_MM,
            "Supply a number and a valid unit.",
        )
        try:
            answer = Answer(value=value, unit=unit)
        except ValueError, OverflowError:
            raise RequestError(400, "Supply a finite measurement value.") from None
        m = project.measurements[key]
        converted = answer.value * UNIT_MM[unit] / UNIT_MM[m.unit]
        require(math.isfinite(converted), "Supply a finite measurement value.")
        require(
            m.minimum is None or converted >= m.minimum,
            f"Minimum: {m.minimum:g} {m.unit}." if m.minimum is not None else "",
        )
        require(
            m.maximum is None or converted <= m.maximum,
            f"Maximum: {m.maximum:g} {m.unit}." if m.maximum is not None else "",
        )
        return answer

    def mutate(self, project_id, action, body):
        if not self.mutations.acquire(blocking=False):
            raise RequestError(409, "A workbench operation is in progress. Refresh and try again.")
        try:
            consent = body.get("consent") is True
            interpreter = ConsentedInterpreter(self.interpreter_factory, consent)
            with Orchestrator(self.store.root, interpreter=interpreter) as runtime:
                if action == "sample":
                    fields(body)
                    return self.sample(runtime)
                if action == "upload":
                    return self.upload(runtime, body)
                project = self.get(project_id)
                return self._change(runtime, project, action, body)
        except ProjectBusy:
            raise RequestError(
                409, "This project is already executing. Refresh and try again."
            ) from None
        except ProviderFailure:
            raise RequestError(
                502,
                "OpenAI interpretation failed. Your drawings are saved; you can retry if the budget allows.",
                project_id=project_id,
            ) from None
        except ValueError:
            message = (
                "Approval was not recorded or CAD could not continue. Refresh and review the current fingerprint."
                if action == "approve"
                else "The operation could not finish. Refresh the project and check its current values and status."
            )
            raise RequestError(
                409 if action == "approve" else 422, message, project_id=project_id
            ) from None
        finally:
            self.mutations.release()

    def _change(self, runtime, project, action, body):
        project_id = project.id
        if action == "run":
            fields(body, "consent")
            return runtime.run(project_id)
        if action == "approve":
            fields(body, "fingerprint")
            fingerprint = body["fingerprint"]
            require(
                isinstance(fingerprint, str) and re.fullmatch(r"[a-f0-9]{64}", fingerprint),
                "Supply the displayed review fingerprint.",
            )
            return runtime.approve(project_id, fingerprint)
        if action == "revise":
            fields(body, "key", "value", "unit", "revision")
            require(
                type(body["revision"]) is int and body["revision"] == project.revision,
                "The project changed. Refresh before saving a correction.",
                409,
            )
            key = body["key"]
            require(
                project.drawing_proposal
                and project.drawing_proposal.design
                and not project.pending_questions
                and isinstance(key, str)
                and project.status
                in {ProjectStatus.AWAITING_REVIEW, ProjectStatus.COMPLETED, ProjectStatus.FAILED}
                and key in project.drawing_proposal.design.references(),
                "Only dimensions used by the current reviewed design may be corrected.",
                409,
            )
            answer = self.dimension(project, key, body["value"], body["unit"])
            proposed = {**parameters(project), key: answer.value * UNIT_MM[answer.unit]}
            try:
                project.drawing_proposal.design.resolve(proposed)
            except ValueError:
                raise RequestError(
                    422, "The corrected value is not compatible with the feature plan."
                ) from None
            return runtime.revise(project_id, key, answer, expected_revision=body["revision"])
        if action == "choose":
            fields(body, "question_id", "choice", "consent")
        else:
            fields(body, "question_id", "value", "unit")
        q = next((q for q in project.pending_questions if q.id == body["question_id"]), None)
        require(q is not None, "This question is no longer pending. Refresh the project.", 409)
        if action == "choose":
            require(
                q.intent_target and body["choice"] in q.choices, "Select a listed intent choice."
            )
            if (
                project.drawing_request.interpreter == "provider"
                and not project.drawing_proposal.design
                and len(project.pending_questions) == 1
            ):
                require(
                    body["consent"] is True, "Confirm that drawings may be sent to OpenAI.", 403
                )
                require(
                    provider_enabled(),
                    "OpenAI interpretation is not configured on this server.",
                    503,
                )
            return runtime.choose(project_id, q.id, body["choice"])
        return runtime.answer(
            project_id,
            {q.id: self.dimension(project, q.measurement_key, body["value"], body["unit"])},
        )

    def source(self, project, source_id, mode, page):
        record = next((s for s in project.sources if s.id == source_id), None)
        require(record, "Source not found.", 404)
        require(record.size_bytes <= UPLOAD_LIMIT, "Source exceeds the browser file limit.", 413)
        with self.store.path(record.path).open("rb") as stream:
            content = stream.read(record.size_bytes + 1)
        require(
            len(content) == record.size_bytes
            and hashlib.sha256(content).hexdigest() == record.sha256,
            "Source contents could not be verified.",
            409,
        )
        media_type = source_type(record.path)
        if mode == "original":
            return content, "application/octet-stream", safe_attachment(record.original_name), {}
        if media_type == "application/pdf":
            require(self.poppler, "PDF preview requires optional Poppler tools.", 404)
            require(self.pdf_slots.acquire(blocking=False), "PDF preview is busy. Try again.", 409)
            try:
                preview = self.poppler.page(content, page)
            except ValueError:
                raise RequestError(
                    422, "Could not render this PDF page within preview limits."
                ) from None
            finally:
                self.pdf_slots.release()
            return preview.png, "image/png", None, {"X-PDF-Pages": str(preview.count)}
        require(media_type.startswith("image/") and page == 1, "Preview not available.", 404)
        return content, media_type, None, {}

    def artifact(self, project, artifact_id, inline):
        record = next((a for a in accepted_artifacts(project) if a.id == artifact_id), None)
        require(
            record and (not inline or record.kind == "glb"),
            "Artifact is not part of the current accepted result.",
            404,
        )
        with self.store.path(record.path).open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            require(size <= ARTIFACT_LIMIT, "Artifact exceeds the browser file limit.", 413)
            content = stream.read(size + 1)
        require(
            len(content) == size and hashlib.sha256(content).hexdigest() == record.sha256,
            "Artifact contents could not be verified.",
            409,
        )
        current = self.get(project.id)
        require(
            current.revision == project.revision, "Project changed. Refresh and try again.", 409
        )
        return (
            content,
            ARTIFACT_TYPES[record.kind],
            None if inline else safe_attachment(record.name),
            {},
        )


class WorkbenchServer(ThreadingHTTPServer):
    def __init__(self, workspace, port=8765, *, interpreter_factory=OpenAIInterpreter):
        self.app = Workbench(workspace, interpreter_factory=interpreter_factory)
        super().__init__(("127.0.0.1", port), WorkbenchHandler)
        self.host_header = f"127.0.0.1:{self.server_port}"
        self.origin = "http://" + self.host_header


class WorkbenchHandler(BaseHTTPRequestHandler):
    server_version = "cad-generate-ui"
    sys_version = ""
    timeout = SOCKET_TIMEOUT

    def log_message(self, *_args):
        pass  # URLs and incoming request strings do not belong in logs.

    def _send(self, status, content, media_type, disposition=None, headers=None):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            # The bundled viewer eagerly initializes its embedded mesh decoder. This allows
            # WebAssembly compilation, not JavaScript eval or remote scripts.
            "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
            "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        if disposition:
            self.send_header("Content-Disposition", disposition)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(content)

    def _json(self, status, value):
        self._send(
            status,
            json.dumps(value, ensure_ascii=True, allow_nan=False).encode(),
            "application/json; charset=utf-8",
        )

    def send_error(self, code, message=None, explain=None):
        self._json(code, {"error": "Unsupported or malformed HTTP request."})

    def _body(self, limit):
        require(
            not self.headers.get_all("Transfer-Encoding"), "Transfer encoding is not supported."
        )
        require(
            self.headers.get_all("Content-Type") == ["application/json"],
            "Use application/json.",
            415,
        )
        lengths = self.headers.get_all("Content-Length", [])
        require(
            len(lengths) == 1 and re.fullmatch(r"[0-9]{1,10}", lengths[0]),
            "A single Content-Length is required.",
            411,
        )
        length = int(lengths[0])
        require(0 < length <= limit, "Request body is empty or too large.", 413)
        deadline = time.monotonic() + SOCKET_TIMEOUT
        content = bytearray()
        while len(content) < length:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "Upload timed out.", 408)
            self.connection.settimeout(remaining)
            data = self.rfile.read1(min(length - len(content), 64 * 1024))
            require(data, "Request body was cut short.")
            content.extend(data)
        self.connection.settimeout(SOCKET_TIMEOUT)

        def unique_keys(items):
            result = dict(items)
            if len(result) != len(items):
                raise ValueError("Duplicate JSON keys")
            return result

        def reject_constant(_value):
            raise ValueError("Non-finite JSON constant")

        try:
            value = json.loads(
                content.decode("utf-8"),
                object_pairs_hook=unique_keys,
                parse_constant=reject_constant,
            )
        except ValueError, RecursionError:
            raise RequestError(400, "Malformed JSON body.") from None
        require(isinstance(value, dict), "Send a JSON object.")
        return value

    def _dispatch(self, method):
        try:
            require(
                self.headers.get_all("Host") == [self.server.host_header],
                "Use the numeric loopback URL printed by the workbench.",
                403,
            )
            if method == "POST":
                require(
                    self.headers.get_all("Origin") == [self.server.origin]
                    and self.headers.get_all("X-CAD-Workbench") == ["1"],
                    "Only this workbench page may change projects.",
                    403,
                )
                self._post()
            else:
                self._get()
        except RequestError as exc:
            error = {"error": str(exc)}
            if exc.project_id:
                error["project_id"] = exc.project_id
            self._json(exc.status, error)
        except TimeoutError:
            self.connection.settimeout(SOCKET_TIMEOUT)
            self._json(408, {"error": "Request timed out."})
        except BrokenPipeError, ConnectionResetError:
            pass
        except Exception as exc:  # noqa: BLE001 -- do not expose operational details over HTTP
            LOG.warning("Workbench request failed (%s)", type(exc).__name__)
            self._json(500, {"error": "The workbench could not complete this request."})

    def _post(self):
        app = self.server.app
        project_id = None
        if self.path in ("/api/sample", "/api/upload"):
            action = self.path.rsplit("/", 1)[1]
        else:
            match = re.fullmatch(
                rf"/api/projects/({HEX_ID})/(run|answer|choose|revise|approve)", self.path
            )
            require(match, "Not found.", 404)
            project_id, action = match.groups()
        body = self._body(BODY_LIMIT if action == "upload" else SMALL_BODY_LIMIT)
        project = app.mutate(project_id, action, body)
        self._json(201 if action in ("sample", "upload") else 200, app.detail(project))

    def _get(self):
        app = self.server.app
        if self.path in STATIC:
            name, media_type = STATIC[self.path]
            self._send(200, (FILES / name).read_bytes(), media_type)
            return
        if self.path == "/api/projects":
            self._json(
                200,
                {
                    "provider_enabled": provider_enabled(),
                    "pdf_preview": bool(app.poppler),
                    "projects": [
                        project_summary(p)
                        for p in reversed(app.store.list_projects())
                        if p.drawing_request
                    ],
                },
            )
            return
        match = re.fullmatch(rf"/api/projects/({HEX_ID})(/[^?]*)?", self.path)
        require(match, "Not found.", 404)
        project = app.get(match[1])
        suffix = match[2]
        if suffix is None:
            self._json(200, app.detail(project))
            return
        if match := re.fullmatch(
            rf"/sources/({SOURCE_ID})/(original|preview)(?:/([1-9][0-9]{{0,8}}))?", suffix
        ):
            self._send(200, *app.source(project, match[1], match[2], int(match[3] or 1)))
            return
        if match := re.fullmatch(r"/artifacts/([a-f0-9]{64})/(download|preview)", suffix):
            self._send(200, *app.artifact(project, match[1], match[2] == "preview"))
            return
        raise RequestError(404, "Not found.")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")


def main():
    parser = argparse.ArgumentParser(description="Run the local drawing-to-CAD browser workbench.")
    parser.add_argument("--workspace", type=Path, default=Path(".cad-generate"))
    parser.add_argument(
        "--port", type=int, default=8765, help="Loopback port (0 picks a free port)."
    )
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be 0–65535")
    try:
        server = WorkbenchServer(args.workspace, args.port)
    except OSError as exc:
        parser.exit(1, f"Could not start the workbench: {exc.strerror or type(exc).__name__}\n")
    with server:
        print(f"CAD workbench: {server.origin}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
