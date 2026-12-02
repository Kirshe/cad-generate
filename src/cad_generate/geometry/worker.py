"""Trusted native worker entrypoint; never accepts arbitrary Python to execute."""

import json
import resource
import runpy
import sys
from pathlib import Path


def main():
    resource.setrlimit(resource.RLIMIT_CPU, (45, 45))
    resource.setrlimit(resource.RLIMIT_AS, (8 * 1024**3, 8 * 1024**3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024**2, 64 * 1024**2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    request = json.loads(Path(sys.argv[1]).read_bytes())
    output = Path(sys.argv[2])
    from .spec import Design, compile_script

    design = Design.model_validate_json(json.dumps(request["design"]))
    features = design.resolve(request["parameters"])
    if request["action"] == "generate":
        import cadquery as cq

        script = compile_script(design, request["parameters"])
        path = output / "model.py"
        path.write_text(script)
        # The script is compiled here from our templates, not supplied by a model or caller.
        model = runpy.run_path(str(path))["result"]
        cq.exporters.export(model, str(output / "model.step"))
        if "stl" in request["outputs"]:
            cq.exporters.export(
                model, str(output / "model.stl"), tolerance=0.01, angularTolerance=0.05
            )
        if "glb" in request["outputs"]:
            # CadQuery's exporter writes the supplied numeric coordinates. glTF units are metres.
            cq.Assembly().add(model.val().scale(0.001), name="part").export(
                str(output / "model.glb"), tolerance=0.00001, angularTolerance=0.05
            )
        if "dxf" in request["outputs"]:
            from .validation import envelope

            low, high = envelope(features)
            cq.exporters.exportDXF(
                model.section((low[2] + high[2]) / 2), str(output / "section_xy.dxf")
            )
        report = {"worker": "cadquery", "version": cq.__version__, "geometry_generated": True}
    elif request["action"] == "validate":
        from .validation import validate_exports

        report = validate_exports(output, features, request["outputs"])
    else:
        raise ValueError("Unknown worker action")
    (output / "report.json").write_text(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    main()
