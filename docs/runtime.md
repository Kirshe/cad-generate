# Orchestration foundation

This document describes the original scripted foundation. The subsequent
[drawing-to-CAD flow](drawing-to-cad.md) adds a direct vision API adapter,
fingerprinted proposal review, binary artifacts and a mechanical CAD backend.
The limitations below concerning absent image/CAD capabilities apply to the
original scripted jobs, not the new `ingest` flow.
The [MCP interface](mcp.md) adds external-agent interpretation and the
`awaiting_interpretation` state while retaining the same project execution loop.

The first increment implements a local, durable workflow runtime with **scripted
planning and manually supplied measurements**. It does not make model API calls,
interpret drawing pixels, reconstruct linework, generate geometry, or execute
generated Python. Completed demo jobs deliver `model_spec` JSON, not CAD files.
The existing evaluation tools separately generate reference CAD models.

Three registered routes prepare specifications for parts, 2D drawings and
buildings. Routing currently follows explicit intent in a job JSON. An eventual
vision/interpreter adapter will supply facts and propose intent; a live planner
can implement the existing `Planner` interface.

## Quickstart

From the repository root:

```bash
uv sync --locked
uv run --locked cad-generate run examples/mechanical.json
```

This copies the example source into the local workspace, inventories it, selects
the mechanical specification route and pauses for the missing plate thickness.
Exit code **3** means input is required. Copy the printed project ID, then replace
`PROJECT_ID` below with it:

```bash
uv run --locked cad-generate answer PROJECT_ID thickness 6 --unit mm
uv run --locked cad-generate show PROJECT_ID
uv run --locked cad-generate events PROJECT_ID
```

The answer command can run in a new process. SQLite application state and
LangGraph checkpoints retain the question and completed task results.

An explicit correction retains the previous artifacts and rebuilds only consumers
of the changed measurement and their downstream tasks:

```bash
uv run --locked cad-generate revise PROJECT_ID thickness 8 --unit mm
```

Other example routes:

```bash
uv run --locked cad-generate run examples/floorplan.json
uv run --locked cad-generate answer PROJECT_ID ceiling_height 2.7 --unit m
uv run --locked cad-generate run examples/drawing_2d.json
```

Use the floor-plan project's ID for its answer. The floor-plan example has no
room/wall recognition or 3D modeling yet; it demonstrates a distinct building
route with a different measurement question. The 2D example requires no questions.
Their source measurements were manually transcribed for offline development.

`create JOB.json` saves a project without starting it. `run PROJECT_ID` continues
an existing project. `projects` lists local projects; `capabilities` prints the
installed tools and argument schemas. Global options go before the subcommand:

```bash
uv run --locked cad-generate --workspace /tmp/cad-projects --json run examples/drawing_2d.json
```

Default state lives in `.cad-generate/`, which is ignored by Git. Job source paths
are relative to the job file. All source bytes are copied into the workspace, so
moving or deleting the original does not break a project. Generated JSON artifacts
are content addressed and can be inspected at the paths printed by `show`.

Exit codes: `0` successful command, `1` failed or exhausted workflow, `2` invalid
input/configuration or a busy project, `3` awaiting answers, `4` unsupported request.
`show` and `create` return 0 even if the displayed project is incomplete.

## Contracts and control flow

`runtime/models.py` defines strict, versioned Pydantic records for intent, sources,
evidence, numeric length measurements, work plans, tasks, questions, artifacts and
checks. Unknown values are explicit. Measurements retain original units, bounds,
source references, confirmation status and revision. User answers convert units
before validating the measurement bounds. Assumptions require confirmation for
documented/verified fidelity; illustrative jobs may retain declared assumptions.

The fixed LangGraph control loop is:

```text
prepare -> execute one ready task -> prepare
        -> persist questions -> interrupt -> resume -> prepare
        -> enforce required checks -> completed / failed / unsupported / exhausted
```

The dynamic `WorkPlan` is application data, not generated Python or graph code.
Before execution, the capability registry checks its DAG, dependency references,
capability availability and versions, typed arguments and validator coverage.
Requested deliverables must be declared by the planned capabilities and actually
present before completion; a planner cannot substitute JSON for a requested STEP.
The executor enforces per-task and total attempt budgets. Only explicitly
retryable errors are retried; successful tasks are retained. A validator tool may
run successfully while reporting a failed check: required checks still prevent
project completion. Missing and `unverified` required checks also block completion.

Only capabilities registered as validators can return acceptance checks. A
modeling tool cannot declare its own output accepted. The current validator reads
the specification artifact and compares its contents to authoritative stored
measurements; this establishes **specification consistency only**, not geometric
correctness or print readiness.

## Persistence and recovery

- `projects.sqlite` contains current project snapshots and an append-only event
  history, including initial state, answers, corrections, plans and outcome links.
- `checkpoints.sqlite` contains LangGraph control-flow checkpoints.
- `projects/<id>/sources/` contains checksummed copies of source files.
- `projects/<id>/artifacts/` retains content-addressed outputs grouped by task and
  input fingerprint. Fingerprints include capability version, arguments, source
  identities, declared measurements and dependency artifact hashes.
- A POSIX file lock prevents two local executors from running the same project.
  The OS releases it when a process dies. Different projects have separate locks.

Project state and its events commit in one transaction. Answers commit before
graph resume, so `run PROJECT_ID` can recover if the process dies in between.
Application records are authoritative when checkpoint and tool-commit boundaries
differ. A completed task whose outcome is stored is skipped on replay. An
interrupted tool without a committed outcome may execute again; there is no
exactly-once guarantee for external side effects. Capability handlers must be
idempotent, and interrupted attempts count against budgets. Unreferenced output
files can remain after an interrupted attempt.

Source and artifact checksums are verified when executing/resuming. Artifacts
produced by validators are checked like other outputs. A completed project's
files are rechecked when `run` is called again; `show` only displays stored state.
LangSmith tracing is disabled around workflow execution; the scripted runtime
requires no credentials or network connections.

## Extension points and present limits

Implement `Planner.plan(project, registry) -> WorkPlan` to add a live planner.
Register a `Capability` with a version, typed arguments and a handler returning
`Outcome` to add a tool. Every consumed measurement and artifact-producing task
must be declared as an input/dependency so corrections invalidate the right work.

The registry contains trusted Python handlers. It is not a sandbox for arbitrary
generated code. A CadQuery worker adapter must introduce execution isolation,
resource/time limits and independent geometry validators before generated code
is connected. Native CAD and building backends should have separate worker
environments and explicit output/validation contracts.

This is a single-host, sequential, POSIX development runtime. Distributed worker
ownership, dynamic replanning, OCR, image interpretation, semantic geometry
schemas, native CAD exports, multi-sheet reconciliation, web/API access and
multi-user authorization are subsequent increments. Requested STEP/STL/GLB/DXF
exports or assembly/surface routes currently return an explicit unsupported state.
Only specification JSON is an implemented workflow deliverable.

## Verification

```bash
uv run --locked python -m unittest discover -s tests -v
uv run --locked ruff check src/cad_generate/runtime src/cad_generate/cli.py tests/test_runtime.py
```

Runtime integration tests cover the three routes, cross-process question resume,
partial and invalid answers, answer-commit recovery, correction invalidation,
failed/unverified acceptance checks, budgets, bounded retries, source/artifact
corruption, project locking, plan validation and absence of network connections.
The evaluation-set tests run alongside them; no model API is called.
