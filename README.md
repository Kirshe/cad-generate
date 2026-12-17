# cad-generate

Resumable orchestration for reconstructing editable models from drawings.

The [local browser workbench](docs/ui.md) lets you upload one image or multiple
PDFs, hand the project to a connected MCP agent, review its proposal, and download
GLB, STL, STEP, and DXF after approval and validation:

```bash
uv run --locked --extra cad cad-generate-ui --workspace .cad-generate
```

Open the printed loopback URL (normally `http://127.0.0.1:8765/`). Select
**Try sample** for an offline mounting plate, or upload your own drawings and
connect MCP to the same workspace. The sample uses a pre-authored proposal;
it does not test vision.

The [MCP server](docs/mcp.md) lets a connected agent interpret drawings and submit
proposals to the same runtime, without a separate model API key. It exposes source
images, individual PDF pages as PNGs using optional Poppler, questions, review, CAD
generation and checksummed artifact retrieval. The MCP host needs image support,
not PDF attachment support:

```bash
uv sync --locked --extra cad --extra mcp
uv run --locked --extra cad --extra mcp cad-generate-mcp --print-config codex
```

For PDF page previews, put `pdfinfo` and `pdftoppm` (typically `poppler-utils`) on
the server's `PATH` on a Unix host with process limits. Original PDF retrieval,
raster handling and proposal-only workflows do not require Poppler. See the
[MCP guide](docs/mcp.md) for 1-based page citations and preview limits.

The [drawing-to-CAD flow](docs/drawing-to-cad.md) connects vision API intake,
measurement/intent questions and an explicit review step to a real CadQuery
backend. Supported mechanical parts produce **STEP, STL, GLB, editable Python**,
specifications and validation reports. Optional DXF is a mechanical XY section.

Try the complete CAD flow with a manually authored interpretation, without API
credentials:

```bash
uv sync --locked --extra cad
uv run --locked --extra cad cad-generate ingest \
  evaluation/seed-v1/inputs/c-8ca9cf9d2d69/drawing.png \
  --request "Reconstruct this mounting plate" \
  --proposal examples/mounting_plate.proposal.json
```

Answer the missing thickness, inspect the proposal, then use the displayed
`approve` command to generate and validate CAD. For live interpretation, set
`OPENAI_API_KEY` and `CAD_MODEL_VISION` in the environment and omit `--proposal`.
The live API path has transport tests; its drawing accuracy has not been measured.

The first geometry backend supports box/cylinder additions and cuts for simple
mechanical parts. PDF previews do not perform OCR or reconcile sheets, and passing
geometry checks does not certify an engineering design. Buildings, surfaces,
assemblies and arbitrary 2D drawing tracing need additional backends. See the guide
for scope, budgets and validation limits, and the [roadmap](docs/roadmap.md) for
future milestones.

The [orchestration foundation](docs/runtime.md) supports persistent projects,
typed task plans, capability routing, restart/resume, validation gates and revision
history. Its original scripted examples still produce specification JSON:

```bash
uv sync --locked
uv run --locked cad-generate run examples/mechanical.json
uv run --locked cad-generate answer PROJECT_ID thickness 6 --unit mm
```

The run command pauses with exit code 3. Replace `PROJECT_ID` with the printed ID.

The [evaluation seed](evaluation/README.md) contains 50 cases: 30 pinned public
drawing/STEP pairs and 20 original scenarios for geometry and clarification.

```bash
uv sync --locked --extra evaluation
uv run --locked --extra evaluation cad-generate eval verify --geometry
```

For a fresh checkout, follow the evaluation README to generate original artifacts
and fetch the local public subset first. The evaluation preparation tools are
separate from the runtime; full evaluation-set candidate scoring is not implemented.
