"""MCP stdio server for agent-assisted drawing reconstruction."""

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import (
    CallToolResult,
    ImageContent,
    ResourceLink,
    TextContent,
    ToolAnnotations,
)
from pydantic import Field

from .mcp_service import WORKFLOW, CADService

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
OUTPUT = Literal["step", "stl", "glb", "dxf", "cadquery_script", "model_spec"]


def create_server(workspace=".cad-generate", input_roots=None):
    service = CADService(workspace, input_roots or [Path.cwd()])
    server = MCPServer("cad-generate", version="0.1.0", instructions=WORKFLOW, log_level="WARNING")

    def call(function, *args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (ValueError, OSError, KeyError, RuntimeError) as exc:
            raise ToolError(str(exc)) from None

    @server.tool(annotations=READ)
    def cad_get_capabilities() -> dict[str, Any]:
        """Read workflow instructions, installed backend limits and the DrawingProposal JSON schema."""
        return call(service.capabilities)

    @server.tool(annotations=WRITE)
    def cad_create_project(
        drawing_paths: Annotated[list[str], Field(min_length=1, max_length=8)],
        request: Annotated[str, Field(min_length=1, max_length=16000)],
        outputs: list[OUTPUT] | None = None,
    ) -> dict[str, Any]:
        """Import drawing files under configured input roots. Await the connected agent's interpretation; no provider API is called."""
        return call(service.create_project, drawing_paths, request, outputs)

    @server.tool(annotations=READ)
    def cad_list_projects() -> dict[str, Any]:
        """List local project IDs, statuses and interpreter modes."""
        return call(service.list_projects)

    @server.tool(annotations=READ)
    def cad_get_project(project_id: str) -> dict[str, Any]:
        """Read the proposal, measurements, questions, current review fingerprint, checks and artifact links."""
        return call(service.get_project, project_id)

    @server.tool(annotations=READ, structured_output=False)
    def cad_get_source(project_id: str, source_id: str) -> CallToolResult:
        """Return a copied source drawing as native MCP image content, or a PDF resource link. Sheet IDs are sheet_1, sheet_2, etc."""
        content, mime_type, source = call(service.source, project_id, source_id)
        uri = f"cad://projects/{project_id}/sources/{source_id}"
        metadata = {
            "source_id": source_id,
            "sha256": source.sha256,
            "bytes": len(content),
            "uri": uri,
        }
        blocks = [TextContent(type="text", text=json.dumps(metadata))]
        if mime_type.startswith("image/") and len(content) <= 4 * 1024**2:
            blocks.append(
                ImageContent(
                    type="image", data=base64.b64encode(content).decode(), mimeType=mime_type
                )
            )
        else:
            blocks.append(
                ResourceLink(
                    type="resource_link", uri=uri, name=source.original_name, mimeType=mime_type
                )
            )
        return CallToolResult(content=blocks)

    @server.tool(annotations=READ, structured_output=False)
    def cad_get_source_page(
        project_id: str, source_id: str, page: Annotated[int, Field(strict=True, ge=1)]
    ) -> CallToolResult:
        """Render exactly one 1-based page of a managed PDF as native PNG image content. Metadata identifies the source, requested page, and total pages."""
        preview, source = call(service.source_page, project_id, source_id, page)
        metadata = {
            "source_id": source.id,
            "page": page,
            "page_count": preview.count,
            "original_name": source.original_name,
            "sha256": source.sha256,
            "uri": f"cad://projects/{project_id}/sources/{source_id}",
            "width_px": preview.width,
            "height_px": preview.height,
            "png_bytes": len(preview.png),
        }
        return CallToolResult(
            content=[
                TextContent(type="text", text=json.dumps(metadata)),
                ImageContent(
                    type="image", data=base64.b64encode(preview.png).decode(), mimeType="image/png"
                ),
            ]
        )

    @server.tool(annotations=WRITE)
    def cad_submit_proposal(
        project_id: str,
        expected_revision: Annotated[int, Field(ge=0)],
        proposal: Annotated[
            dict[str, Any],
            Field(
                description="DrawingProposal JSON object. Read its full schema using cad_get_capabilities or cad://schemas/drawing-proposal. Unknown dimensions must stay null/unknown."
            ),
        ],
    ) -> dict[str, Any]:
        """Submit the agent's interpretation, or a geometry-only repair. Validates source evidence and preserves review gates; never auto-approves."""
        return call(service.submit_proposal, project_id, proposal, expected_revision)

    @server.tool(annotations=WRITE)
    def cad_answer_questions(project_id: str, answers: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Record user-provided numeric answers: {measurement_key_or_question_id: {value: number, unit: mm|cm|m|in}}. Partial answers are allowed."""
        return call(service.answer, project_id, answers)

    @server.tool(annotations=WRITE)
    def cad_choose_intent(project_id: str, question: str, choice: str) -> dict[str, Any]:
        """Record a user's choice for a pending purpose/representation question. May request a fresh external-agent interpretation."""
        return call(service.choose, project_id, question, choice)

    @server.tool(annotations=WRITE)
    def cad_approve(project_id: str, fingerprint: str) -> dict[str, Any]:
        """After authorization of the exact displayed fingerprint, approve the proposal and generate/validate CAD. Test fixtures may simulate review."""
        return call(service.approve, project_id, fingerprint)

    @server.tool(annotations=WRITE)
    def cad_run_project(project_id: str) -> dict[str, Any]:
        """Resume an external-agent project and verify stored outputs. Stops at questions/review and never calls a model provider."""
        return call(service.run, project_id)

    @server.tool(annotations=WRITE)
    def cad_revise_measurement(
        project_id: str, measurement: str, value: float, unit: Literal["mm", "cm", "m", "in"]
    ) -> dict[str, Any]:
        """Record an explicit user correction, invalidate affected work and require a new review fingerprint."""
        return call(service.revise, project_id, measurement, value, unit)

    @server.tool(annotations=READ)
    def cad_read_artifact(
        project_id: str,
        artifact_id: str,
        offset: Annotated[int, Field(ge=0)] = 0,
        length: Annotated[int, Field(ge=1, le=262144)] = 65536,
    ) -> dict[str, Any]:
        """Read a checksummed artifact as bounded base64 chunks. Use current artifact IDs from cad_get_project; paths/URLs are not accepted."""
        return call(service.artifact_chunk, project_id, artifact_id, offset, length)

    @server.tool(annotations=READ)
    def cad_get_events(
        project_id: str, after_sequence: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        """Read a bounded page of project events, including proposal provenance, answers, approvals and retained outcome links."""
        return call(service.events, project_id, after_sequence, limit)

    @server.tool(annotations=READ)
    def cad_get_usage(project_id: str) -> dict[str, Any]:
        """Read execution budget and provider-call history. MCP external-agent workflows do not make provider calls."""
        return call(service.usage, project_id)

    @server.resource("cad://workflow", mime_type="text/plain")
    def workflow() -> str:
        return WORKFLOW

    @server.resource("cad://schemas/drawing-proposal", mime_type="application/json")
    def proposal_schema() -> str:
        from .runtime.models import DrawingProposal

        return json.dumps(DrawingProposal.model_json_schema())

    @server.resource("cad://projects/{project_id}", mime_type="application/json")
    def project_resource(project_id: str) -> str:
        return json.dumps(call(service.get_project, project_id))

    @server.resource(
        "cad://projects/{project_id}/sources/{source_id}", mime_type="application/octet-stream"
    )
    def source_resource(project_id: str, source_id: str) -> bytes:
        content, _, _ = call(service.source, project_id, source_id)
        return content

    @server.resource(
        "cad://projects/{project_id}/artifacts/{artifact_id}", mime_type="application/octet-stream"
    )
    def artifact_resource(project_id: str, artifact_id: str) -> bytes:
        content, _ = call(service.artifact, project_id, artifact_id)
        if len(content) > 4 * 1024**2:
            raise ToolError("Artifact exceeds inline resource limit; use cad_read_artifact chunks")
        return content

    @server.prompt()
    def reconstruct_drawing(request: str) -> str:
        """Guide an agent through evidence-backed reconstruction and explicit review."""
        return WORKFLOW + "\nUser request: " + request

    return server


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Local stdio MCP server for reviewed CAD generation"
    )
    parser.add_argument("--workspace", type=Path, default=Path(".cad-generate"))
    parser.add_argument(
        "--input-root",
        type=Path,
        action="append",
        help="Allowed drawing directory; repeat to add roots (default: current directory)",
    )
    parser.add_argument(
        "--print-config",
        choices=("codex", "mcp-json"),
        help="Print a launch configuration for this environment and exit",
    )
    args = parser.parse_args(argv)
    if args.print_config:
        command_args = [
            "-m",
            "cad_generate.mcp_server",
            "--workspace",
            str(args.workspace.resolve()),
        ]
        for root in args.input_root or [Path.cwd()]:
            command_args.extend(["--input-root", str(root.resolve())])
        if args.print_config == "codex":
            print("[mcp_servers.cad_generate]")
            print("command = " + json.dumps(sys.executable))
            print("args = " + json.dumps(command_args))
            print("cwd = " + json.dumps(str(Path.cwd())))
            print("startup_timeout_sec = 20\ntool_timeout_sec = 180")
        else:
            print(
                json.dumps(
                    {
                        "mcpServers": {
                            "cad_generate": {
                                "command": sys.executable,
                                "args": command_args,
                                "cwd": str(Path.cwd()),
                            }
                        }
                    },
                    indent=2,
                )
            )
        return
    create_server(args.workspace, args.input_root).run(transport="stdio")


if __name__ == "__main__":
    main()
