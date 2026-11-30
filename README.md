# cad-generate

Resumable orchestration for reconstructing editable models from drawings.

The [orchestration foundation](docs/runtime.md) now supports persistent projects,
typed task plans, capability-based routing, measurement questions, restart/resume,
bounded retries, validation gates and revision history. The current offline
examples produce **model-specification JSON** from supplied measurements; live
image interpretation and CAD-generation backends are the next increments.

```bash
uv sync --locked
uv run --locked cad-generate run examples/mechanical.json
uv run --locked cad-generate answer PROJECT_ID thickness 6 --unit mm
```

The run command pauses with exit code 3. Replace `PROJECT_ID` with the printed
ID. See the runtime guide for building/2D examples, architecture and current limits.

The [evaluation seed](evaluation/README.md) contains 50 cases: 30 pinned public
drawing/STEP pairs and 20 original scenarios for geometry and clarification.

```bash
uv sync --locked --extra evaluation
uv run --locked --extra evaluation cad-generate eval verify --geometry
```

For a fresh checkout, follow the evaluation README to generate original artifacts
and fetch the local public subset first. The evaluation preparation tools are
separate from the runtime; candidate-model scoring and live CAD generation are
not implemented yet.
