# CAD MCP server

The local stdio MCP server exposes the existing durable runtime to a connected
agent. The agent reads the drawing and supplies an interpretation; the backend
keeps project state, asks for unresolved facts, enforces proposal review, generates
CAD and validates exports. **This mode requires neither `OPENAI_API_KEY` nor
`CAD_MODEL_VISION`.** The connected agent uses its host's model/account.

This differs from the direct API `ingest` path: that path sends drawings to a
separate configured model provider. MCP projects set `interpreter=external_agent`
and pause with `awaiting_interpretation` until a proposal is submitted. MCP tools
cannot run provider-backed projects or silently switch to a provider. Their model
call history stays empty; the runtime does not track the host agent's token usage.

## Install and connect

```bash
uv sync --locked --extra cad --extra mcp
uv run --locked --extra cad --extra mcp cad-generate-mcp \
  --workspace .cad-generate --input-root .
```

The process waits for MCP messages on stdin. Stdout carries the protocol; logs go
to stderr. A client normally launches this process itself. There is no HTTP port,
public deployment, OAuth or multi-user authorization in this increment.

Print a configuration containing the correct absolute paths for this environment:

```bash
uv run --locked --extra cad --extra mcp cad-generate-mcp \
  --workspace .cad-generate --input-root . --print-config codex

uv run --locked --extra cad --extra mcp cad-generate-mcp \
  --workspace .cad-generate --input-root . --print-config mcp-json
```

The first command prints a `[mcp_servers.cad_generate]` TOML entry for Codex. The
second prints a conventional `mcpServers` JSON entry. Both use this environment's
Python executable directly, so launch does not download packages. Do not resolve
the `.venv/bin/python` symlink to the underlying system Python: that loses the
virtual environment and its installed packages.

Add the printed entry to a supported local client's configuration, then refresh
or start a new client session as that client requires. For Codex, another option
is the documented `codex mcp add NAME -- COMMAND ARGS...` command with the printed
executable and arguments. [OpenAI MCP setup documentation](https://learn.chatgpt.com/docs/extend/mcp)
describes local configuration and client restart controls. The generated entry
sets a 180-second tool timeout for native generation and validation.

Printing a configuration does not install it. The current coding session has no
arbitrary MCP attach/reload tool, so creating this server cannot add its tools to
the session's existing native tool catalog. We can exercise it here through a real
SDK stdio connection from a sub-agent; native chat-tool attachment needs a host
that launches the configured server in a refreshed session.

This development checkout has a local, project-scoped `.codex/config.toml` entry
for `cad_generate`. It contains absolute paths and is ignored by Git. Regenerate
it after moving the checkout; other checkouts should install their own printed
configuration. No global Codex configuration is changed.

`--input-root` may be repeated. Relative drawing paths resolve under those roots;
absolute paths must also belong to a configured root. Input files are restricted
to PNG, JPEG, WebP and PDF. Imports reject hidden paths, paths outside the roots,
symlink escapes and files inside the output workspace. Sources are copied into
the managed project workspace and checksummed. Limits remain 8 sources and
16 MiB total. This is a trusted local interface, not a filesystem sandbox.

To enable PDF page previews, install Poppler's `pdfinfo` and `pdftoppm` (commonly
packaged as `poppler-utils`) and put them on the MCP server's `PATH`. Previews
also require a Unix host with CPU, address space and file-size limits. Check
`cad_get_capabilities` → `pdf_page_preview.available` for backend discovery.
Poppler is optional: raster drawings, original PDF resources, and proposal
submission still work without these executables.

## Agent workflow

1. Call `cad_get_capabilities` for the proposal schema, workflow and current
   geometry limits. Create a project with `cad_create_project`, passing
   drawing paths, the user's request and optional explicit output formats.
   For an external-agent project uploaded in the [browser workbench](ui.md),
   connect to the same `--workspace` and use `cad_get_project` with the ID shown
   in the browser instead of importing the files again. Keep its explicit output
   formats; the user can refresh and approve the proposal in the workbench.
2. Each input file gets its own source ID (`sheet_1`, `sheet_2`, etc.). Call
   `cad_get_source` for raster drawings up to 4 MiB, which return native MCP
   image content. PDFs and larger files still return a link to the managed
   original. For a PDF without host PDF attachment support, call
   `cad_get_source_page` with `project_id`, `source_id` and `page: 1` to receive
   a native PNG and the total page count, then request other relevant pages one
   at a time. Repeat for each PDF. The host must be able to use MCP image content.
3. Assess the drawing and call `cad_submit_proposal` with its `DrawingProposal`
   object and the project's current `revision`. Observed/derived facts need source
   evidence. Missing/conflicting measurements remain `null`/`unknown`. The server
   rejects model-supplied `confirmed` measurements and stale project revisions.
4. Ask the user any returned questions. Submit numeric answers through
   `cad_answer_questions`, or intent choices through `cad_choose_intent`. A choice
   made before geometry was proposed can return to `awaiting_interpretation`;
   submit another proposal that respects the recorded answer.
5. Present the proposal, current measurements, source evidence and limitations.
   After authorization, call `cad_approve` with the exact `review_fingerprint`.
   Submission alone never authorizes generation. Approval starts native generation
   and independent validation. Synthetic integration tests can simulate user
   answers and approval for their fixed test fixtures.
6. Inspect the project status and required check results. Retrieve the validation
   report and current artifacts using their resource URIs or `cad_read_artifact`.
   A failed project may have candidate files; their metadata says `accepted=false`.

The `reconstruct_drawing` MCP prompt and `cad://workflow` resource carry these
instructions. They guide an agent; the fingerprint is an explicit acknowledgement,
not an authenticated proof that a human reviewed the model. Human approval policy
must also be enforced by the host application.

Example numeric answer arguments:

```json
{
  "project_id": "PROJECT_ID",
  "answers": {
    "thickness": {"value": 6, "unit": "mm"}
  }
}
```

Partial numeric answers are supported, with all answers in a call applied
atomically. Units are `mm`, `cm`, `m` or `in`.

### PDF pages and evidence

`cad_get_source_page` returns two content blocks: JSON text metadata and one
native `image/png`. The text gives `source_id`, `page`, `page_count`, original
filename and URI, `sha256` of the **original PDF**, and the PNG dimensions and
byte count. Previews come from the project's checksummed copy, not the import
path. They do not replace the original, change project state or become CAD
artifacts. Page numbers are 1-based positions within the specific PDF, not
printed sheet labels and not indices across the entire input bundle.

Use both `Evidence.source_id` and `Evidence.page` for a PDF citation. For example,
`{"source_id":"sheet_2","page":3,"region":[0.12,0.4,0.2,0.1],"note":"Hole diameter callout"}`
cites physical page 3 of the second imported file. Write `page` explicitly for
PDFs; the schema otherwise defaults to 1. Optional regions use normalized
`[x,y,width,height]` boxes; for a PNG preview, the origin is its top-left corner
after rendering the PDF's crop box and page rotation. The original source hashes
and proposal citations are part of the existing review fingerprint.

MCP submission checks the cited page numbers when Poppler can obtain a page
count; a known out-of-range citation leaves the project unchanged. The submit
response reports `pdf_page_citations` per cited PDF source: `checked` with page
count, or `deferred` with a reason when the backend is unavailable or inspection
fails (for example, encryption or a process limit). This result is returned on
submission, not persisted as a second evidence record. Deferred citations need
manual verification against the original; a checked page number is not a check
of the cited region, callout, measurement, or cross-sheet consistency. The direct
API path still sends entire PDFs to the configured provider; it does not use these
MCP previews or page-count checks.

For corrections, use `cad_revise_measurement`; it invalidates consumers and requires
another review. For a geometry repair, submit a replacement proposal with the
latest revision. It must preserve current intent and measurement keys/values/units.
PDF page checks cover both the replacement proposal and the existing effective
measurement evidence, which geometry-only repairs cannot overwrite. If previously
deferred measurement evidence proves out of range, verify the original PDFs and
submit corrected evidence in a new project.
Use the current measured values, including confirmed answers. Previous task
outcomes and files remain in the event history/workspace; current task state is
replanned. The global task budget does not reset. Provider-based `repair` is
disabled for external-agent projects.

## Tools and resources

| Tool | Purpose |
| --- | --- |
| `cad_get_capabilities` | Read schemas, backend limits and instructions |
| `cad_create_project` | Copy drawing sources and request external interpretation |
| `cad_list_projects` | List local projects and statuses |
| `cad_get_project` | Read proposal, questions, checks, artifacts and next action |
| `cad_get_source` | Return a source image or file resource link |
| `cad_get_source_page` | Read one numbered PDF page as PNG with source and page metadata |
| `cad_submit_proposal` | Validate an interpretation or geometry-only revision |
| `cad_answer_questions` | Record numeric user answers |
| `cad_choose_intent` | Record a pending intent choice |
| `cad_approve` | Approve an exact fingerprint and generate/validate CAD |
| `cad_run_project` | Resume or recheck a saved external-agent project |
| `cad_revise_measurement` | Correct a measurement and invalidate affected work |
| `cad_read_artifact` | Fetch binary/JSON outputs in checksummed base64 chunks |
| `cad_get_events` | Read paginated audit history |
| `cad_get_usage` | Read task budgets and model-call history |

Read-only tools advertise the MCP read-only annotation. Mutation tools advertise
local writes. All use the same runtime contracts and locks as the CLI.

Resources are `cad://workflow`, `cad://schemas/drawing-proposal`,
`cad://projects/{project_id}`, `cad://projects/{project_id}/sources/{source_id}` and
`cad://projects/{project_id}/artifacts/{artifact_id}`. Artifact resources inline up
to 4 MiB; larger files use `cad_read_artifact` chunks of at most 256 KiB. Only IDs
belonging to current project artifacts are accepted, never arbitrary file paths.
Chunk and whole-file SHA-256 values let a client verify reconstructed downloads.
Original/historical outcome links are retained in events.

## A real client connection

The server uses the [official MCP Python SDK](https://py.sdk.modelcontextprotocol.io/servers/),
with the SDK version locked in `uv.lock`. A local client can launch it like this:

```python
import asyncio
import sys
from pathlib import Path
from mcp import Client, StdioServerParameters


async def main():
    root = Path.cwd()
    server = StdioServerParameters(
        command=sys.executable,  # run this script with the project's .venv Python
        args=[
            "-m",
            "cad_generate.mcp_server",
            "--workspace",
            str(root / ".cad-generate"),
            "--input-root",
            str(root),
        ],
        cwd=root,
    )
    async with Client(server, read_timeout_seconds=180) as client:
        print([tool.name for tool in (await client.list_tools()).tools])
        result = await client.call_tool("cad_list_projects", {})
        print(result.structured_content)


asyncio.run(main())
```

This is an actual subprocess and JSON-RPC connection, not a call to runtime
functions. The [SDK stdio client documentation](https://py.sdk.modelcontextprotocol.io/client/transports/)
describes its lifecycle. The server supports both current discovery and the
classic initialize handshake used by existing desktop hosts.

## Verification and limits

```bash
uv sync --locked --extra cad --extra evaluation --extra mcp
uv run --locked --extra cad --extra evaluation --extra mcp \
  python -m unittest discover -s tests -v
```

Tests cover no-provider external interpretation, source integrity/path boundaries,
stale revisions/approvals, numeric answers, intent replanning, resources, native
image responses, real geometry and chunked artifact retrieval. A stdio test
disconnects and reconnects with a legacy client to resume persisted questions.
Another stdio test reads native PNGs from two synthetic PDFs (one multi-page),
submits a manually authored proposal, exercises the fingerprint gate and retrieves
checksummed STEP, STL and GLB from the actual CAD worker. This does not measure
vision accuracy. A separate sub-agent integration run reads a raster drawing
through MCP and authors its own proposal; that is a workflow demonstration, not
a blind benchmark.

Previews render one page per call with a maximum edge of 1600 pixels and a 4 MiB
PNG limit (before base64). Each Poppler invocation is bounded to 3 CPU seconds,
6 seconds wall time and 768 MiB address space, with capped output/diagnostics.
One preview can use two invocations (up to 12 seconds in Poppler). Submission can
inspect up to eight cited PDFs sequentially under the project lock (up to 48
seconds in Poppler). Allow time for these checks in client timeouts and avoid
parallel preview batches; process limits are per invocation, not server-wide.
Missing renderers, encrypted or unreadable PDFs, and out-of-range pages return
tool errors; some imperfect PDFs may still render if Poppler can recover them.
The limits guard resource usage, not filesystem/network access. Keep the
interface local, use trusted PDFs and keep Poppler up to date; this is not a PDF
sandbox. Dense detail can be unreadable after downscaling; check the original
rather than guessing. There is no OCR, text extraction, automatic cross-sheet
reconciliation, zoom/tiling, or industrial certification.

MCP does not extend geometry coverage: the first backend still supports one solid
made from axis-aligned boxes and Z cylinders, not arbitrary complex geometry.
DXF is a mechanical section, not full drawing digitization. See
[drawing-to-cad.md](drawing-to-cad.md) for geometry, printability and worker
isolation limits. Sampled validation does not establish drawing comprehension.
