# Drawing-to-CAD product roadmap

The product should turn source drawings into **reviewable reconstruction proposals**
and then into CAD deliverables. The person reviewing the proposal remains in charge
of dimensions, conflicting revisions, and whether a result is fit for its intended
use. Geometry that passes software checks is not automatically fit to manufacture.

## First milestone: single-image and multi-PDF agent workflows

Use the existing resumable runtime, not a second orchestration stack. Keep the
roles separate: an agent interprets the drawings; the runtime records evidence,
clarifications and approval; the geometry worker builds from the reviewed plan;
the validator checks the exports independently. MCP is the local agent interface;
direct-provider intake remains available via the CLI.

Acceptance criteria:

- The existing single-image workflow still works. An MCP host without a PDF
  viewer can inspect pages from multiple managed PDFs as images and cite a
  source ID and one-based page number. The original files remain accessible.
- Invalid page requests and unavailable rendering produce explicit errors and do
  not change project state. Missing dimensions and proposal approval remain gates.
- A credential-free integration test reads synthetic drawings over MCP, submits a
  fixture proposal and produces validated CAD and GLB through the actual workers.
  This proves integration, not automated drawing interpretation quality.

## Next: measure interpretation quality before widening scope

Extend the [evaluation set](../evaluation/README.md) with multi-page, mixed-unit,
and conflicting-revision cases. Score provenance, dimensions, unsupported-feature
reporting, and validated geometry separately. Record false acceptances and cases
where the agent correctly asks rather than guesses. Use evidence from missed cases
to prioritize revision selection, cross-view consistency checks, and targeted crops
for small callouts.

Add geometry features one at a time, with matching compiler and validator support.
Candidate features include arbitrary-axis bores and extruded non-rectangular
profiles. Treat assemblies and annotated 2D DXF as separate backends; the current
DXF section is not a reconstructed engineering sheet.

## Product handoff tracks

| Use case | Deliverable today | What still needs validation |
| --- | --- | --- |
| Visual review | GLB plus the reviewed proposal and validation report | A local review interface with page evidence, geometry preview, and export links |
| 3D printing | STL in millimetres for slicer import | Printer- and material-specific checks for tolerance, wall thickness, manufacturability, and print tests |
| Industrial CAD | STEP geometry and the editable CadQuery program for supported parts | Exchange tests with target CAD tools, tolerances and drawing requirements, revision control, and domain-expert sign-off |

Prioritize the local review interface after the agent intake is usable. It should
show the source evidence and pending questions before approval and clearly separate
candidate files from accepted exports. Preview the validated project GLB, not the
evaluation reference GLBs: the existing reference exporter retains millimetre
coordinate magnitudes, whereas glTF expects metres. Fix and verify reference
scale separately before using those files in viewer or scoring tests. See the
[drawing-to-CAD guide](drawing-to-cad.md) for current format and validation limits.
