# Local browser workbench

The workbench runs against the same persistent drawing projects, review gate,
CadQuery generator and validation checks as the CLI and MCP server. Use it on
the computer that runs the server, with a recent browser and WebGL 2.

```bash
uv sync --locked --extra cad
uv run --locked --extra cad cad-generate-ui --workspace .cad-generate
```

Open the printed URL, normally `http://127.0.0.1:8765/`. If the port is in use,
pass `--port 0` for a free port or choose an explicit one. Use the printed numeric
address, not `localhost`. Press Ctrl-C in the terminal to stop the server. Pass
the same `--workspace` on restart to reopen projects or to access them from the
CLI or MCP server. Use **Refresh projects** after actions in another client.
The browser lists drawing projects, not the CLI's legacy specification-only jobs.

**Local only.** The process binds to IPv4 loopback and checks the exact Host,
same-origin writes, and bounded request bodies. It has no user accounts and
assumes you trust local processes and the workspace directory. Do not expose it
with a reverse proxy, SSH forwarded port, or public listener. You do not need a
CDN connection to use the workbench, sample, or generated GLB viewer.

## Try the offline mounting plate

1. Click **Try sample**. This creates a project with the matching
   [mounting plate drawing](../evaluation/seed-v1/inputs/c-8ca9cf9d2d69/drawing.png)
   and a [pre-authored interpretation](../examples/mounting_plate.proposal.json).
   It does not run vision or substitute that interpretation into another project.
2. The thickness is absent on the drawing. Enter **6 mm** and submit the answer.
3. Review the evidence, measured dimensions, ordered feature plan and limitations.
   Click **Approve & generate** to approve only the displayed fingerprint.
4. After validation, drag the GLB preview to orbit; scroll or pinch to zoom. The
   sample should show approximately **80 × 6 × 50 mm** in the viewer's X, Y, Z
   axes (glTF is Y-up). The engineering drawing describes an 80 × 50 mm plan
   with a 6 mm thickness; the CadQuery coordinate system is Z-up. GLB uses
   metres; STEP describes its units and STL coordinates are exported in mm.
5. Download STEP, STL, GLB, the DXF XY section, editable CadQuery Python, the model
   specification, and the validation report. A measurement correction generates a
   new review fingerprint and revokes the old preview and download links, even
   though the workspace retains execution history.

A passed geometry check is not a certification of load capacity, tolerances for
manufacturing, or printability. The current backend supports simple mechanical
parts made from additions and cuts of boxes and cylinders, not general drawing
tracing, buildings, assemblies, or surfaces. Read the
[drawing-to-CAD guide](drawing-to-cad.md) for scope and model budgets.

## Use your own drawings

1. In **New project**, choose 1–8 PNG, JPEG, WebP, or PDF files, with a combined
   maximum of **16 MiB**. Raster inputs must be still images of at most 32
   megapixels. Confirm the listed order, describe what to reconstruct, and
   choose an interpretation method. Saving only uploads to the local workspace.
2. With the default **external agent** method, connect an [MCP host](mcp.md#install-and-connect)
   to the **same workspace**. Give the connected agent the project ID shown in
   the workbench and ask it to inspect the existing project's sheets and submit
   a proposal, not create a duplicate. For example: “Use `cad_get_project` for
   this ID, inspect the source drawings, and submit a proposal for browser
   review. Do not approve it.” The proposal must preserve the requested formats:
   GLB, STL, STEP, DXF, CadQuery Python, and the model specification. The browser
   does not launch an agent or send these projects to OpenAI.
3. Click **Refresh projects** after the agent submits. Use the source selector
   and citation links to review the drawings, answer outstanding questions, then
   check the dimensions, feature plan, and limitations. Click **Approve & generate**
   to explicitly approve the displayed fingerprint. Download the accepted files
   once validation passes. DXF contains the XY section at mid-height, not the
   original drawing or a dimensioned engineering sheet.

For PDF page previews in the browser or through MCP, install `pdfinfo` and
`pdftoppm` (typically `poppler-utils`). Previews render individual pages locally;
originals remain downloadable without Poppler. Click a citation to show its
source, page, and region when available. Previewing a PDF does not perform OCR
or reconcile sheets.

### Direct OpenAI interpretation

Alternatively, start the workbench with `OPENAI_API_KEY` and `CAD_MODEL_VISION`
(a vision-capable Responses API model ID) in its environment. Choose **OpenAI**
when creating the project. The browser shows whether the provider is configured
but never receives the credentials. After saving, consent to sending the drawings
and request to OpenAI, then click **Interpret with OpenAI**. If clarification
requires a new provider call, confirm again. A failure leaves the saved project
and sources available for retry within its model-call and token budgets.

Provider transport is exercised without real drawings or credentials in tests.
Neither the offline sample nor a fixture proposal measures vision accuracy.

## Developer checks

```bash
uv run --locked --extra cad python -m unittest discover -s tests -p test_ui.py -v
```

The optional browser smoke test needs Node, Playwright and Chromium (developer
tools, not installed by the workbench). With `playwright` resolvable by Node,
or `PLAYWRIGHT_MODULE` pointing to its installed package directory, run against
a separate disposable workspace:

```bash
uv run --locked --extra cad cad-generate-ui --workspace "$(mktemp -d)" --port 8765
# In a second terminal; CHROMIUM_EXECUTABLE is optional for Playwright-managed Chromium.
CHROMIUM_EXECUTABLE="$(command -v chromium)" node tests/ui_browser_smoke.mjs http://127.0.0.1:8765/
```

The smoke test checks GLB dimensions, orbit and zoom, revocation of old downloads
after a correction, and no external page requests.

To verify browser uploads with real generation, install the MCP extra and
Poppler. In both terminals, set `WORKSPACE` to the same absolute path to a
disposable workspace. Start the workbench with:

```bash
uv sync --locked --extra cad --extra mcp
uv run --locked --extra cad --extra mcp cad-generate-ui --workspace "$WORKSPACE" --port 8765
```

Run the browser acceptance flow:

```bash
CHROMIUM_EXECUTABLE="$(command -v chromium)" CAD_PYTHON="$PWD/.venv/bin/python" \
  node tests/ui_browser_smoke.mjs http://127.0.0.1:8765/ --acceptance "$WORKSPACE"
```

It uploads one PNG and a separate project with two PDFs, submits authored proposals
through real stdio MCP, and explicitly approves both in the browser. It then
downloads and parses all eight GLB, STL, STEP and DXF files. This verifies the
handoff, approval gate, and exports, not automated vision accuracy.

The vendored [viewer provenance and licenses](../src/cad_generate/ui_assets/vendor/README.md)
are shipped in the wheel together with the browser assets and sample sources.
