# cad-generate

Resumable orchestration for reconstructing editable models from drawings.

The [MCP server](docs/mcp.md) lets a connected agent interpret drawings and submit
proposals to the same runtime, without a separate model API key. It exposes source
images, questions, review, CAD generation and checksummed artifact retrieval:

```bash
uv sync --locked --extra cad --extra mcp
uv run --locked --extra cad --extra mcp cad-generate-mcp --print-config codex
```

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
mechanical parts. Buildings, surfaces, assemblies and arbitrary 2D drawing tracing
need additional backends. See the guide for scope, budgets and validation limits.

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
