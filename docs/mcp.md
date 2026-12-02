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

## Agent workflow

1. Call `cad_get_capabilities` for the proposal schema, workflow and current
   geometry limits. Create a project with `cad_create_project`, passing drawing
   paths, the user's request and optional explicit output formats.
2. Call `cad_get_source` for each sheet. Raster drawings up to 4 MiB return native
   MCP image content. PDFs and larger files return a resource link; interpreting
   PDF pages depends on the host's file/vision support. Managed source bytes are
   also available through the source resource template.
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
atomically. Units are `mm`, `cm`, `m` or `in`. Evidence sheet IDs are `sheet_1`,
`sheet_2`, etc. Evidence regions use normalized `[x,y,width,height]` boxes.

For corrections, use `cad_revise_measurement`; it invalidates consumers and requires
another review. For a geometry repair, submit a replacement proposal with the
latest revision. It must preserve current intent and measurement keys/values/units.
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
        args=["-m", "cad_generate.mcp_server",
              "--workspace", str(root / ".cad-generate"),
              "--input-root", str(root)],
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
The fixed automated fixture is manually interpreted; it does not measure vision
accuracy. A separate sub-agent integration run reads the drawing through MCP and
authors its own proposal; that is a workflow demonstration, not a blind benchmark.

The managed coding command sandbox in this development environment blocks event
loop thread wakeups used by the SDK, which can stall stdio and synchronous handler
calls. The local MCP protocol tests are run with approved execution outside that
command sandbox. The standard server needs no polling/heartbeat workaround.

MCP does not extend geometry coverage: the first backend still supports one solid
made from axis-aligned boxes and Z cylinders. DXF is a mechanical section, not
full drawing digitization. See [drawing-to-cad.md](drawing-to-cad.md) for geometry,
printability and worker isolation limits. The MCP interface does not turn sampled
validation into proof that a drawing was understood correctly.
