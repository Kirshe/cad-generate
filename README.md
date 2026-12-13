# cad-generate

**Turn a drawing into an editable CAD model — with the agent's reasoning kept as an audit trail, not a
black box.**

Give it a mechanical drawing (PNG, scan, photo of a printout). It asks the questions the drawing does
not answer — thickness, material, tolerances, which holes are threaded — waits for a human to answer,
shows the interpretation it intends to build for review, and only then emits geometry: **STEP, STL,
GLB** and **editable CadQuery Python** that you can modify in your own toolchain.

Built for shops where a part has to be remade from a drawing: fabrication, repair, small-batch
manufacturing, and anyone who has ever re-modelled a 30-year-old component because the drawing was all
that survived.

## Why it is built this way

Reconstruction is not one model call. The valuable part is what happens around the model:

- **Resumable orchestration.** Every run is a checkpointed graph in SQLite. Stop, restart, answer a
  question an hour later — the run resumes where it paused instead of starting over.
- **Review before geometry.** The interpretation is an artefact you approve, with the questions and
  answers attached. Nothing is generated from a guess that was never shown to anyone.
- **Validation as a gate, not a report.** Geometry checks must pass before artefacts are accepted; a
  failed check stops the run. Artefacts are checksum-verified on retrieval, so a modified file is
  rejected rather than silently used.
- **An agent can drive it.** The [MCP server](docs/mcp.md) exposes source images, questions, review,
  generation and checksummed artefact retrieval, so a connected agent submits proposals to the same
  runtime — no separate model API key needed.

## Work with me

This is also available as a fixed-scope engagement if you would rather not run it yourself:

- **Drawing-to-CAD pilot** — up to five drawings of simple mechanical parts, delivered as STEP plus
  editable CadQuery Python, with a validation report and one revision round.
- **Batch conversion** — a set of drawings you need modelled to a consistent convention, with the
  interpretation questions batched rather than asked one part at a time.
- **Something adjacent** — semantic search over technical manuals with page-level citations, or an
  agent that reads your drawings and answers questions about them.

Scope, price and limits are agreed in writing before any work starts, and the honest answer to "can it
do my drawings?" is part of the conversation. Write to **saurabhshirke0055@gmail.com** with the kind of
part and roughly how many drawings.

## Scope and limits, stated plainly

The first geometry backend supports box/cylinder additions and cuts for simple mechanical parts.
Buildings, surfaces, assemblies and arbitrary 2D drawing tracing need additional backends. The live
vision path has transport tests; its drawing accuracy has not been measured. There is a 50-case
evaluation seed (30 pinned public drawing/STEP pairs, 20 original scenarios), and full evaluation-set
candidate scoring is not implemented. Do not read "it ran" as "it is correct" — that is why the
validation gate and the human review step exist.

## Quick start

The [MCP server](docs/mcp.md) lets a connected agent interpret drawings and submit proposals to the
same runtime, without a separate model API key. It exposes source images, questions, review, CAD
generation and checksummed artifact retrieval:

```bash
uv sync --locked --extra cad --extra mcp
uv run --locked --extra cad --extra mcp cad-generate-mcp --print-config codex
```

The [drawing-to-CAD flow](docs/drawing-to-cad.md) connects vision API intake, measurement and intent
questions and an explicit review step to a real CadQuery backend. Supported mechanical parts produce
**STEP, STL, GLB, editable Python**, specifications and validation reports. Optional DXF is a mechanical
XY section.

Try the complete CAD flow with a manually authored interpretation, without API credentials:

```bash
uv sync --locked --extra cad
uv run --locked --extra cad cad-generate ingest \
  evaluation/seed-v1/inputs/c-8ca9cf9d2d69/drawing.png \
  --request "Reconstruct this mounting plate" \
  --proposal examples/mounting_plate.proposal.json
```

Answer the missing thickness, inspect the proposal, then use the displayed `approve` command to generate
and validate CAD. For live interpretation, set `OPENAI_API_KEY` and `CAD_MODEL_VISION` in the environment
and omit `--proposal`.

## Orchestration and evaluation

The [orchestration foundation](docs/runtime.md) supports persistent projects, typed task plans,
capability routing, restart/resume, validation gates and revision history. Its original scripted
examples still produce specification JSON:

```bash
uv sync --locked
uv run --locked cad-generate run examples/mechanical.json
uv run --locked cad-generate answer PROJECT_ID thickness 6 --unit mm
```

The run command pauses with exit code 3. Replace `PROJECT_ID` with the printed ID.

The [evaluation seed](evaluation/README.md) contains 50 cases: 30 pinned public drawing/STEP pairs and
20 original scenarios for geometry and clarification.

```bash
uv sync --locked --extra evaluation
uv run --locked --extra evaluation cad-generate eval verify --geometry
```

For a fresh checkout, follow the evaluation README to generate original artifacts and fetch the local
public subset first. The evaluation preparation tools are separate from the runtime; full
evaluation-set candidate scoring is not implemented.

## Licence

**AGPL-3.0** — see [LICENSE](LICENSE). Use it, change it, self-host it, offer it as a service, as long
as anyone who uses your modified version over a network can get the source.

If AGPL does not fit — internal policy bans it, you need to embed it in a closed product, or you want to
host it without publishing your changes — a commercial licence is available. See
[COMMERCIAL.md](COMMERCIAL.md).
