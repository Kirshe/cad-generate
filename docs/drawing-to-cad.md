# Drawing to reviewed CAD

This increment connects drawing intake to the durable runtime and a real mechanical
CAD backend. It uses a direct OpenAI Responses API adapter for image/PDF interpretation.
The runtime is available through the CLI and the [local browser workbench](ui.md).
The [MCP server](mcp.md) lets a connected agent supply its own interpretation
without a separate API key. The agent can pick up a project uploaded in the
workbench, then hand the proposal back to the browser for review and approval.

The implemented flow is:

```text
images/PDFs + request
  -> structured interpretation, evidence and parametric feature proposal
  -> intent choices and missing/conflicting measurement questions
  -> user reviews the exact proposal and measurements
  -> compiled editable CadQuery script + native worker
  -> STEP reimport, geometry probes and export checks
  -> completed or failed, with files and a validation report
```

The model proposes geometry using a small typed construction language: additions
and cuts of axis-aligned boxes and Z-axis cylinders. Our compiler writes the
CadQuery Python script. Arbitrary Python returned by a model is never executed.
Every primitive dimension references named measurements; linear expressions keep
hole positions, symmetry, wall thickness and other dependencies parametric.

This covers simple plates, bores, spacers, brackets, pockets and trays. It does not
cover general drawing reconstruction: angled features, fillets, freeform curves,
surface/assembly modeling and building geometry require additional backends.
Cut operations must preserve the outside envelope of the additive features.
The intake can classify broader requests and report these limits explicitly.
Sending several sheets to vision is supported; robust revision reconciliation
and large drawing archives are not implemented.

## Install and run without credentials

From the repository root:

```bash
uv sync --locked --extra cad
uv run --locked --extra cad cad-generate ingest \
  evaluation/seed-v1/inputs/c-8ca9cf9d2d69/drawing.png \
  --request "Reconstruct this mounting plate for engineering review" \
  --proposal examples/mounting_plate.proposal.json
```

`--proposal` imports a **manually authored offline fixture**. It tests the real
clarification, review, generation and validation flow, and does not test vision.
The command prints a project ID and asks for the missing thickness. Exit code 3
means a measurement, intent answer or review is needed. Replace `PROJECT_ID`:

```bash
uv run --locked --extra cad cad-generate answer PROJECT_ID thickness 6 --unit mm
uv run --locked --extra cad cad-generate show PROJECT_ID
```

Inspect the measurements, evidence, limitations and feature plan. The CLI prints
a generation command containing the current review fingerprint. Use that exact
fingerprint after inspection:

```bash
uv run --locked --extra cad cad-generate approve PROJECT_ID --fingerprint FINGERPRINT
```

This generates a CadQuery script, STEP, STL, GLB, specification, validation report
and (for this example) a DXF section. Paths are printed and retained under
`.cad-generate/projects/`. Parametric editing lives in the Python script; STEP
contains boundary geometry rather than the original CadQuery feature history.
STL coordinates use millimetres; GLB uses metres and glTF's Y-up convention.

**DXF currently means an XY section at mid-height of the mechanical part.** It
does not reproduce an engineering sheet's views, annotations or dimension lines.
Arbitrary drawing-to-DXF tracing is a separate, unimplemented backend.

## Live drawing interpretation

Supply `OPENAI_API_KEY` and `CAD_MODEL_VISION` through the process environment.
Choose an account-accessible model supporting image inputs and structured
Responses API output. No model is silently selected or substituted. Optionally
set `CAD_MODEL_REPAIR` for the repair role; it defaults to the vision model.
There is no automatic `.env` loader. Never commit credentials.

```bash
uv run --locked --extra cad cad-generate ingest drawing.png \
  --request "Reconstruct this part for 3D printing. Ask me about missing dimensions." \
  --outputs step stl glb cadquery_script model_spec
```

Pass multiple file arguments to supply related sheets. PNG, JPEG, WebP and PDF
inputs are accepted, up to 8 files and 16 MiB total. Source IDs are `sheet_1`,
`sheet_2`, etc. Originals are copied and checksummed before interpretation.
Drawing bytes and the request are sent to the configured model provider.
Calls set `store=false`; this is not a claim about account-level data retention.

The adapter uses [image/file inputs and the Responses API](https://developers.openai.com/api/reference/python/resources/responses/methods/create)
and [strict structured output](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=responses).
The transport is replaceable and the interpreter is injected into `Orchestrator`.
Tests use an in-process fake transport and real native geometry workers. A live
model run has not been verified in this development environment because no API
key is configured. Vision quality, cost and latency remain to be measured.

Typical follow-up commands:

```bash
uv run --locked --extra cad cad-generate choose PROJECT_ID purpose printing
uv run --locked --extra cad cad-generate answer PROJECT_ID thickness 6 --unit mm
uv run --locked --extra cad cad-generate show PROJECT_ID
uv run --locked --extra cad cad-generate usage PROJECT_ID
uv run --locked --extra cad cad-generate run PROJECT_ID
```

`choose` accepts the pending question ID or target (`purpose`/`representation`),
and one of its displayed choices. When intent must be resolved before geometry
can be proposed, intake runs again with the recorded answer within the same model
budget. The new proposal cannot override that answer. Unknown or conflicting measurements remain
explicitly unknown. Assumed measurements require confirmation for documented or
verified fidelity. User answers convert into the measurement's stored unit.
Evidence regions and extraction labels are model assertions to inspect during
review, not independently verified OCR or dimensional ground truth.

`--json` before the subcommand prints project state, including `review_fingerprint`
when ready for review. Global `--workspace PATH` also precedes the subcommand.
The original scripted `run examples/mechanical.json`, building and 2D examples
still produce specification JSON only; see [runtime.md](runtime.md).

## Corrections, repair and budgets

Correct a measurement explicitly:

```bash
uv run --locked --extra cad cad-generate revise PROJECT_ID thickness 8 --unit mm
```

This invalidates affected tasks, retains previous files/events and requires review
of the new fingerprint before regeneration. Inventory work is retained. A stale
fingerprint cannot approve revised measurements or geometry.

Request a model-assisted feature-plan repair:

```bash
uv run --locked --extra cad cad-generate repair PROJECT_ID \
  --feedback "The feature plan omitted a through-hole shown in the right view."
```

Without explicit feedback, repair receives recorded task errors/checks. It can
change the feature plan but cannot change intent or measured values/units. A
repaired proposal returns to review before any new CAD runs. This is a bounded,
user-driven repair loop; it does not automatically accept model-critic opinions.
If a dimension needs correction, use `revise` first. If the runtime cannot
interpret an unsupported feature, a repair may still return unsupported.

Default budgets are 4 model calls, 20,000 total output tokens, 8,000 output tokens
per call and 20 native/task attempts. Intake accepts `--max-model-calls` and
`--max-model-output-tokens`; programmatic `ModelConfig` controls per-call output
tokens and the HTTP timeout. These are call/token bounds, **not a dollar spend
cap**. Input-token usage is recorded; input bytes are bounded. Set account-level
spending controls for a monetary limit.

SQLite reserves the full per-call allowance before a request. Successful calls
with the same request hash are cached per project. Reported output-token usage
replaces the reservation after a known outcome; interrupted or uncertain calls
keep the full charge. Refusals, incomplete output, schema errors and network
failures do not become accepted proposals. Failed attempts count toward the call
limit. No automatic provider retries or fallback models are enabled. A response
committed before an intake-state crash can be reused on resume. A crash after a
remote response but before its local commit can cause a later duplicate request;
exactly-once external billing is not guaranteed.

`usage` shows call role, requested and returned model IDs, status and token usage.
Request hashes and parsed proposals are stored locally; credentials and raw HTTP
error bodies are excluded. Model call records live alongside project events in
`projects.sqlite`. They survive restarts and repairs; budgets do not reset.

## Validation and worker boundaries

Completion requires the requested artifacts and every required check to pass:

- Exact agreement between the specification and the approved measurements/plan.
- STEP reimport yielding one valid solid with positive volume.
- Outside bounds matching the analytic additive envelope.
- Sampled analytic material/void probes around each box/cylinder and throughout
  the envelope, compared against STEP point classification. This detects absent
  holes even when the outside dimensions are correct.
- For STL: nondegenerate triangles, two oppositely oriented incident faces per
  edge, positive signed volume, and scale/volume agreement with STEP.
- For GLB: embedded positions and scene transforms agree with STEP bounds in
  metres/Y-up coordinates.
- For DXF: a readable, nonempty section with no audit errors.

These checks establish agreement with the reviewed feature plan. They do not
prove the drawing interpretation, complete shape equivalence, structural fitness,
minimum wall thickness, printer tolerances, mesh self-intersection freedom or
physical print success. Candidate files remain available for inspection if a
validator fails; the project status remains failed.

Generation and validation use separate short-lived POSIX subprocesses and private
temporary directories. Each has a 60-second wall timeout, 45-second CPU limit,
8 GiB address-space limit and 64 MiB per-file limit. Native processes receive a
scrubbed environment without provider credentials. Source/artifact checksums
are checked on resume. The artifact store supports both JSON and binary files.

This is process/resource isolation for trusted compiled operations, **not a
security sandbox for arbitrary Python**. There is no container, network namespace
or filesystem jail. An arbitrary-code backend would need a stronger boundary.
The runtime remains local, sequential and single-host; authenticated service
endpoints and distributed workers are separate increments.

## Verification

```bash
uv sync --locked --extra cad --extra evaluation
uv run --locked --extra cad --extra evaluation python -m unittest discover -s tests -v
uv run --locked --extra cad --extra evaluation ruff check \
  src/cad_generate/geometry src/cad_generate/models_api.py \
  src/cad_generate/runtime src/cad_generate/cli.py tests/test_drawing_flow.py
```

The native acceptance tests compare a generated four-hole plate, annular spacer
and L bracket with their analytic volumes. The plate test
checks all export formats, rejects absent holes despite matching outside
bounds, and exercises correction/reapproval in a copied persistent project. Other
tests cover image request shape, intent questions, explicit deliverables, crash
recovery, failed/incomplete/refused responses, conservative budgets and tampering.
The 50-case evaluation set remains available; this is not a reported live-model
benchmark across that set.
