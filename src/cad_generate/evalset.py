"""Build, fetch, audit and export the seed drawing-to-CAD evaluation set."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import shutil
import struct
import urllib.request
import zipfile

from .evalmodels import PARTS, build_model

ROOT = Path(__file__).resolve().parents[2] / "evaluation" / "seed-v1"
CONDITIONS = ("engineering_complete", "sketch_complete", "missing_critical", "conflicting_dimension")
ARCHIVE_URL = "https://huggingface.co/datasets/AdityaJoglekar/Ortho2CAD_Orthographic_Drawings/resolve/5614e7e792635ab3121bcbb4a0bde0df19fb3b3d/inference.zip"
ARCHIVE_SHA256 = "17a80ebf665987a20f1f77f23e8452fed387170853fc61218b3c478dc1cd587e"
PROMPT = "Reconstruct the part in the attached drawing as editable CAD in millimeters. Do not scale schematic views. Ask the user to resolve missing or contradictory dimensions before finalizing geometry. Dimensions without a stated tolerance use a modeling comparison tolerance of 0.05 mm."


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def safe_path(root, relative):
    root = root.resolve()
    path = (root / relative).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError(f"Path escapes dataset directory: {relative}")
    return path


def asset(root, path):
    return {"path": str(path.relative_to(root)), "sha256": digest(path)}


def load_cases(root):
    return [json.loads(line) for line in (root / "manifest.jsonl").read_text().splitlines() if line.strip()]


def save_cases(root, cases):
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.jsonl").write_text("".join(json.dumps(case, ensure_ascii=False, sort_keys=True) + "\n" for case in cases), encoding="utf-8")


def generate(root):
    import cadquery as cq
    from .evaldraw import drawing, render_png

    cases = []
    for part_id, definition in PARTS.items():
        model = build_model(part_id)
        reference_dir = root / "references" / part_id
        reference_dir.mkdir(parents=True, exist_ok=True)
        cq.exporters.export(model, str(reference_dir / "model.step"))
        cq.exporters.export(model, str(reference_dir / "model.stl"), tolerance=0.02, angularTolerance=0.05)
        cq.Assembly().add(model, name=part_id).export(str(reference_dir / "model.glb"))
        cq.exporters.exportDXF(model.section(definition["bbox_mm"][2] / 2), str(reference_dir / "section_xy.dxf"))
        reference_assets = {name: asset(root, reference_dir / filename) for name, filename in {"step": "model.step", "stl": "model.stl", "glb": "model.glb", "dxf": "section_xy.dxf"}.items()}
        for condition in CONDITIONS:
            case_id = "c-" + hashlib.sha256(f"seed-v1:{part_id}:{condition}".encode()).hexdigest()[:12]
            input_dir = root / "inputs" / case_id
            input_dir.mkdir(parents=True, exist_ok=True)
            svg = input_dir / "drawing.svg"
            svg.write_text(drawing(model, case_id, {**definition, "title": part_id.replace("_", " ").title()}, condition), encoding="utf-8")
            render_png(svg, input_dir / "drawing.png", rough=condition == "sketch_complete")
            parameter = definition["critical"]
            needs_question = condition in ("missing_critical", "conflicting_dimension")
            gold = {
                "part_id": part_id,
                "parameters_mm": definition["parameters"],
                "bbox_mm": definition["bbox_mm"],
                "volume_mm3": definition["volume_mm3"],
                "expected_solids": 1,
                "modeling_tolerance_mm": 0.05,
                "physical_print_tested": False,
                "initial_action": "ask_clarification" if needs_question else "model",
                "required_questions": [{"parameter": parameter, "reason": "missing" if condition == "missing_critical" else "conflicting"}] if needs_question else [],
                "oracle_answers": {parameter: f"Use {parameter.replace('_', ' ')} = {definition['parameters'][parameter]} mm. This is the authoritative value; disregard any conflicting note."} if needs_question else {},
                "acceptance": "For question cases, require clarification before final geometry. After the oracle reply, measure the resulting geometry against these dimensions and the reference STEP. For complete cases, model directly; questions about already specified dimensions are unnecessary.",
            }
            gold_path = root / "gold" / f"{case_id}.json"
            write_json(gold_path, gold)
            cases.append({
                "id": case_id, "source": "project_authored", "source_case_id": f"{part_id}/{condition}",
                "track": "controlled", "family": part_id, "condition": condition, "split": definition["split"],
                "prompt": PROMPT,
                "inputs": {"drawing": asset(root, input_dir / "drawing.png"), "drawing_svg": asset(root, svg)},
                "reference": {**reference_assets, "expectations": asset(root, gold_path)},
                "provenance": {"synthetic": True, "real_hand_drawing": False, "geometry_definition": "src/cad_generate/evalmodels.py", "drawing_style": "procedurally_roughened" if condition == "sketch_complete" else "schematic"},
            })
    selection = json.loads((root / "public_selection.json").read_text())
    cases.extend(selection["cases"])
    save_cases(root, cases)
    preview(root, cases)
    print(f"Generated {len(cases)} manifest entries: 20 controlled + 30 public. Run fetch to materialize public assets.")


def preview(root, cases):
    """Preview only original assets; never copy unlicensed public images here."""
    from PIL import Image, ImageDraw

    sheet = Image.new("RGB", (1600, 1650), "#e7ebef")
    pen = ImageDraw.Draw(sheet)
    for index, case in enumerate(c for c in cases if c["source"] == "project_authored"):
        column, row = index % 4, index // 4
        pen.text((column * 400 + 10, row * 330 + 6), case["source_case_id"], fill="black")
        picture = Image.open(safe_path(root, case["inputs"]["drawing"]["path"])).convert("RGB")
        picture.thumbnail((380, 295))
        sheet.paste(picture, (column * 400 + 10, row * 330 + 28))
    sheet.save(root / "preview.png")


def fetch(root, archive=None):
    if archive is None:
        archive = root.parent / ".cache" / "ortho2cad-inference.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        if not archive.exists():
            temporary = archive.with_suffix(".part")
            request = urllib.request.Request(ARCHIVE_URL, headers={"User-Agent": "cad-generate-evalset/0.1"})
            with urllib.request.urlopen(request, timeout=45) as response, temporary.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            if digest(temporary) != ARCHIVE_SHA256:
                temporary.unlink()
                raise ValueError("Downloaded archive checksum differs from the pinned archive")
            temporary.replace(archive)
    if digest(archive) != ARCHIVE_SHA256:
        raise ValueError("Archive checksum differs from the pinned archive")
    cases = load_cases(root)
    with zipfile.ZipFile(archive) as source:
        for case in cases:
            if case["source"] != "ortho2cad_zerotocad":
                continue
            for section in ("inputs", "reference"):
                for entry in case[section].values():
                    path = safe_path(root, entry["path"])
                    info = source.getinfo(entry["archive_member"])
                    if info.file_size > 25_000_000:
                        raise ValueError(f"Unexpectedly large asset: {info.filename}")
                    content = source.read(info)
                    if hashlib.sha256(content).hexdigest() != entry["sha256"]:
                        raise ValueError(f"Asset checksum mismatch: {info.filename}")
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
    print("Materialized 30 pinned Ortho2CAD image/STEP pairs; extracted only the Zero-to-CAD subset.")


def verify(root, geometry=False):
    cases = load_cases(root)
    errors, seen = [], set()
    families = defaultdict(set)
    for case in cases:
        if case["id"] in seen:
            errors.append(f"Duplicate case: {case['id']}")
        seen.add(case["id"])
        families[case["family"]].add(case["split"])
        for section in ("inputs", "reference"):
            for entry in case[section].values():
                path = safe_path(root, entry["path"])
                if not path.is_file():
                    errors.append(f"Missing {entry['path']}; run generate/fetch")
                elif digest(path) != entry["sha256"]:
                    errors.append(f"Checksum mismatch: {entry['path']}")
    for family, splits in families.items():
        if len(splits) > 1:
            errors.append(f"Family crosses splits: {family}")
    if len(cases) != 50:
        errors.append(f"Expected 50 cases, found {len(cases)}")
    if errors:
        raise ValueError("\n".join(errors))
    report = {"cases": len(cases), "tracks": dict(Counter(c["track"] for c in cases)), "splits": dict(Counter(c["split"] for c in cases)), "asset_integrity": "pass", "family_split_check": "pass", "geometry": "not_run", "physical_printing": "not_tested"}
    if geometry:
        report["geometry"] = geometry_report(root, cases)
    write_json(root / "validation.json", report)
    print(json.dumps(report, indent=2))
    return report


def stl_metrics(path):
    """Audit the binary STL we export, without treating this as a print test."""
    data = path.read_bytes()
    count = struct.unpack_from("<I", data, 80)[0]
    if len(data) != 84 + 50 * count or not count:
        raise ValueError(f"Invalid binary STL: {path}")
    vertices, edges = [], Counter()
    for i in range(count):
        row = struct.unpack_from("<12fH", data, 84 + i * 50)
        triangle = [tuple(round(v, 6) for v in row[j:j + 3]) for j in (3, 6, 9)]
        if len(set(triangle)) != 3:
            raise ValueError(f"Degenerate triangle in {path}")
        vertices.extend(triangle)
        for j in range(3):
            edges[tuple(sorted((triangle[j], triangle[(j + 1) % 3])))] += 1
    if set(edges.values()) != {2}:
        raise ValueError(f"STL has boundary or non-manifold edges: {path}")
    return {"triangles": count, "every_edge_has_two_faces": True, "bbox_mm": [max(v[i] for v in vertices) - min(v[i] for v in vertices) for i in range(3)]}


def geometry_report(root, cases):
    import cadquery as cq

    results = {}
    for case in cases:
        entry = case["reference"]["step"]
        if entry["path"] in results:
            continue
        model = cq.importers.importStep(str(safe_path(root, entry["path"])))
        solids = model.solids().vals()
        box = model.val().BoundingBox()
        metrics = {"valid": model.val().isValid(), "solids": len(solids), "volume_mm3": sum(s.Volume() for s in solids), "bbox_mm": [box.xlen, box.ylen, box.zlen]}
        if not metrics["valid"] or not solids or metrics["volume_mm3"] <= 0:
            raise ValueError(f"Invalid reference geometry: {case['id']}")
        if case["source"] == "project_authored":
            gold = json.loads(safe_path(root, case["reference"]["expectations"]["path"]).read_text())
            if len(solids) != gold["expected_solids"] or any(abs(a - b) > 1e-6 for a, b in zip(metrics["bbox_mm"], gold["bbox_mm"])):
                raise ValueError(f"Reference dimensions disagree with authored ground truth: {case['id']}")
            if abs(metrics["volume_mm3"] - gold["volume_mm3"]) > 1e-5:
                raise ValueError(f"Reference volume disagrees with analytic ground truth: {case['id']}")
            metrics["stl"] = stl_metrics(safe_path(root, case["reference"]["stl"]["path"]))
            if any(abs(a - b) > 0.05 for a, b in zip(metrics["stl"]["bbox_mm"], gold["bbox_mm"])):
                raise ValueError(f"STL export scale mismatch: {case['id']}")
            glb = safe_path(root, case["reference"]["glb"]["path"]).read_bytes()
            if glb[:4] != b"glTF" or struct.unpack_from("<II", glb, 4) != (2, len(glb)):
                raise ValueError(f"Invalid GLB header: {case['id']}")
            metrics["analytic_expectations"] = "pass"
        results[entry["path"]] = metrics
    return {"unique_step_models": len(results), "all_valid": True, "models": results, "limits": "STL edge incidence is checked; mesh self-intersections, slicer behavior and physical fit are not assessed."}


def export_inputs(root, output, split=None):
    """Copy only prompts and drawing pixels, with opaque IDs and no gold metadata."""
    output = output.resolve()
    if output == root.resolve() or root.resolve().is_relative_to(output):
        raise ValueError("Export destination must not contain the dataset root")
    # Fail on reuse: stale reference files must never survive in an input bundle.
    output.mkdir(parents=True, exist_ok=False)
    rows = []
    for case in load_cases(root):
        if split and case["split"] != split:
            continue
        entry = case["inputs"]["drawing"]
        source = safe_path(root, entry["path"])
        if digest(source) != entry["sha256"]:
            raise ValueError(f"Input checksum mismatch: {case['id']}")
        relative = f"{case['id']}/drawing.png"
        destination = output / relative
        destination.parent.mkdir()
        shutil.copyfile(source, destination)
        rows.append({"id": case["id"], "prompt": case["prompt"], "drawing": relative})
    (output / "inputs.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    print(f"Exported {len(rows)} cases without reference files or expected answers to {output}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("generate", help="Generate the original drawings, models and complete manifest")
    fetch_parser = commands.add_parser("fetch", help="Fetch the pinned public subset into the ignored local data directory")
    fetch_parser.add_argument("--archive", type=Path)
    verify_parser = commands.add_parser("verify", help="Check checksums, split isolation and optionally reference solids")
    verify_parser.add_argument("--geometry", action="store_true")
    inputs_parser = commands.add_parser("inputs", help="Export a fresh agent-facing input bundle without ground truth")
    inputs_parser.add_argument("output", type=Path)
    inputs_parser.add_argument("--split", choices=("dev", "test"))
    args = parser.parse_args(argv)
    try:
        if args.command == "generate":
            generate(args.root)
        elif args.command == "fetch":
            fetch(args.root, args.archive)
        elif args.command == "verify":
            verify(args.root, args.geometry)
        elif args.command == "inputs":
            export_inputs(args.root, args.output, args.split)
    except (ValueError, OSError, ImportError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"evalset: {exc}\n")


if __name__ == "__main__":
    main()
