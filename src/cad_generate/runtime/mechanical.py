"""Mechanical specification, native export and independent geometry acceptance tools."""

import json

from ..geometry.runner import run_worker
from .capabilities import Capability, TaskContext, UnsupportedCapability
from .drawing_flow import parameters, review_fingerprint
from .models import Check, Outcome, Record, RequiredCheck, Task, WorkPlan

FILES = {
    "model.py": "cadquery_script",
    "model.step": "step",
    "model.stl": "stl",
    "model.glb": "glb",
    "section_xy.dxf": "dxf",
    "report.json": "worker_report",
}


class MechanicalArguments(Record):
    pass


class ExportArguments(Record):
    specification_task: str


class GeometryValidationArguments(Record):
    specification_task: str
    model_task: str


def prepare(context: TaskContext, arguments):
    project = context.project
    if project.approved_fingerprint != review_fingerprint(project):
        raise ValueError("Mechanical specification has not been reviewed")
    spec = {
        "schema_version": 1,
        "design": project.drawing_proposal.design.model_dump(mode="json"),
        "parameters_mm": parameters(project),
        "review_fingerprint": project.approved_fingerprint,
        "measurements": {
            k: context.measurement(k).model_dump(mode="json") for k in context.task.measurements
        },
        "outputs": project.intent.outputs,
        "geometry_generated": False,
    }
    return Outcome(
        artifacts=[context.emit("specification.json", "model_spec", spec)],
        summary="Prepared the reviewed parametric construction specification.",
    )


def specification(context, task_id):
    candidates = [a for a in context.dependency_artifacts(task_id) if a.kind == "model_spec"]
    if len(candidates) != 1:
        raise ValueError("Expected exactly one mechanical specification")
    return context.store.read_artifact(candidates[0])


def export(context, arguments):
    spec = specification(context, arguments.specification_task)
    outputs = run_worker(
        {
            "action": "generate",
            "design": spec["design"],
            "parameters": spec["parameters_mm"],
            "outputs": spec["outputs"],
        }
    )
    return Outcome(
        artifacts=[
            context.emit_blob(name, FILES[name], content)
            for name, content in sorted(outputs.items())
        ],
        summary="Generated an editable CadQuery script and native/mesh exports in a bounded subprocess.",
    )


def validate(context, arguments):
    spec = specification(context, arguments.specification_task)
    project = context.project
    matches = (
        project.approved_fingerprint == review_fingerprint(project)
        and spec["design"] == project.drawing_proposal.design.model_dump(mode="json")
        and spec["parameters_mm"] == parameters(project)
        and spec["review_fingerprint"] == project.approved_fingerprint
        and spec["outputs"] == project.intent.outputs
        and spec["measurements"]
        == {k: context.measurement(k).model_dump(mode="json") for k in context.task.measurements}
    )
    artifacts = context.dependency_artifacts(arguments.model_task)
    inputs = {
        a.name: context.store.read_blob(a)
        for a in artifacts
        if a.name in FILES and a.name != "report.json"
    }
    # Validation reads the authoritative design, not executable output or tool self-reports.
    result = run_worker(
        {
            "action": "validate",
            "design": project.drawing_proposal.design.model_dump(mode="json"),
            "parameters": parameters(project),
            "outputs": project.intent.outputs,
        },
        inputs,
    )
    report = json.loads(result["report.json"])
    checks = [
        Check(
            name="reviewed_spec_matches",
            status="pass" if matches else "fail",
            message="Specification agrees with the exact reviewed proposal and measurements.",
        )
    ]
    checks.extend(Check.model_validate(c) for c in report["checks"])
    report["checks"] = [c.model_dump(mode="json") for c in checks]
    return Outcome(
        artifacts=[context.emit("geometry_validation.json", "validation_report", report)],
        checks=checks,
        summary="Reimported STEP and inspected exported meshes against the reviewed feature plan.",
    )


def register_mechanical(registry):
    registry.register(
        Capability(
            "mechanical.reviewed_spec",
            "1",
            MechanicalArguments,
            prepare,
            artifact_kinds=("model_spec",),
        )
    )
    registry.register(
        Capability(
            "mechanical.export",
            "1",
            ExportArguments,
            export,
            dependency_arguments=("specification_task",),
            artifact_kinds=tuple(FILES.values()),
        )
    )
    registry.register(
        Capability(
            "mechanical.validate_geometry",
            "1",
            GeometryValidationArguments,
            validate,
            kind="validator",
            dependency_arguments=("specification_task", "model_task"),
            artifact_kinds=("validation_report",),
            checks=(
                "reviewed_spec_matches",
                "brep_valid",
                "bounds_match",
                "feature_probes",
                "stl_mesh",
                "glb_bounds",
                "dxf_section",
            ),
        )
    )


def mechanical_plan(project, registry):
    if project.intent.representation != "part" or not project.drawing_proposal.design:
        raise UnsupportedCapability(
            "The native mechanical backend needs a supported part feature plan"
        )
    keys = sorted(project.drawing_proposal.design.references())
    checks = ["reviewed_spec_matches", "brep_valid", "bounds_match", "feature_probes"]
    checks.extend(
        name
        for kind, name in (("stl", "stl_mesh"), ("glb", "glb_bounds"), ("dxf", "dxf_section"))
        if kind in project.intent.outputs
    )

    def task(**kwargs):
        return Task(**kwargs, capability_version=registry.get(kwargs["capability"]).version)

    return WorkPlan(
        rationale="Generate and independently inspect a single mechanical solid from the reviewed parametric feature plan.",
        tasks=[
            task(id="inventory", capability="documents.inventory"),
            task(
                id="specification",
                capability="mechanical.reviewed_spec",
                dependencies=["inventory"],
                measurements=keys,
            ),
            task(
                id="model",
                capability="mechanical.export",
                dependencies=["specification"],
                measurements=keys,
                arguments={"specification_task": "specification"},
            ),
            task(
                id="geometry_validation",
                capability="mechanical.validate_geometry",
                dependencies=["specification", "model"],
                measurements=keys,
                arguments={"specification_task": "specification", "model_task": "model"},
            ),
        ],
        required_checks=[
            RequiredCheck(task_id="geometry_validation", name=name) for name in checks
        ],
    )
