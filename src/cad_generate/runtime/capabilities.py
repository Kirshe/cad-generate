"""Registered, typed tools. Only validator capabilities may emit acceptance checks."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from .models import Check, Outcome, Project, Record, Task, WorkPlan
from .store import ProjectStore


class UnsupportedCapability(ValueError):
    pass


class RetryableTaskError(RuntimeError):
    """A transient tool failure which may be retried within the attempt budget."""


@dataclass(frozen=True)
class TaskContext:
    project: Project
    task: Task
    store: ProjectStore
    input_hash: str

    def measurement(self, key):
        if key not in self.task.measurements:
            raise ValueError(f"Task {self.task.id} did not declare measurement {key}")
        return self.project.measurements[key]

    def dependency_artifacts(self, task_id):
        if task_id not in self.task.dependencies:
            raise ValueError(f"Task {self.task.id} did not declare dependency {task_id}")
        result = self.project.tasks[task_id].outcome
        if result is None:
            raise ValueError(f"Dependency {task_id} has no result")
        return result.artifacts

    def emit(self, name, kind, value):
        return self.store.write_artifact(
            self.project.id, self.task.id, self.input_hash, name, kind, value
        )

    def emit_blob(self, name, kind, content):
        return self.store.write_blob(
            self.project.id, self.task.id, self.input_hash, name, kind, content
        )


@dataclass(frozen=True)
class Capability:
    name: str
    version: str
    arguments: type[BaseModel]
    handler: Callable[[TaskContext, BaseModel], Outcome]
    kind: Literal["tool", "validator"] = "tool"
    checks: tuple[str, ...] = ()
    dependency_arguments: tuple[str, ...] = ()
    artifact_kinds: tuple[str, ...] = ()


class CapabilityRegistry:
    def __init__(self):
        self._capabilities: dict[str, Capability] = {}

    def register(self, capability: Capability):
        if capability.name in self._capabilities:
            raise ValueError(f"Duplicate capability: {capability.name}")
        if capability.kind != "validator" and capability.checks:
            raise ValueError("Only validators may declare acceptance checks")
        self._capabilities[capability.name] = capability

    def get(self, name):
        try:
            return self._capabilities[name]
        except KeyError as exc:
            raise UnsupportedCapability(f"Unavailable capability: {name}") from exc

    def describe(self):
        return [
            {
                "name": c.name,
                "version": c.version,
                "kind": c.kind,
                "checks": list(c.checks),
                "artifact_kinds": list(c.artifact_kinds),
                "arguments_schema": c.arguments.model_json_schema(),
            }
            for c in self._capabilities.values()
        ]

    def validate_plan(self, plan: WorkPlan, project: Project):
        tasks = {task.id: task for task in plan.tasks}
        for task in plan.tasks:
            capability = self.get(task.capability)
            if task.capability_version != capability.version:
                raise UnsupportedCapability(
                    f"Capability version mismatch: {task.capability} requires {task.capability_version}, installed {capability.version}"
                )
            arguments = capability.arguments.model_validate(task.arguments)
            for field in capability.dependency_arguments:
                if getattr(arguments, field) not in task.dependencies:
                    raise ValueError(
                        f"Argument {field} on {task.id} must reference a declared dependency"
                    )
            unknown = set(task.measurements) - project.measurements.keys()
            if unknown:
                raise ValueError(f"Unknown measurements on {task.id}: {sorted(unknown)}")
        available_outputs = {
            kind for task in plan.tasks for kind in self.get(task.capability).artifact_kinds
        }
        if set(project.intent.outputs) - available_outputs:
            raise UnsupportedCapability("The plan cannot produce every requested deliverable")
        for requirement in plan.required_checks:
            capability = self.get(tasks[requirement.task_id].capability)
            if capability.kind != "validator" or requirement.name not in capability.checks:
                raise ValueError(
                    f"Check {requirement.name} is not provided by validator {requirement.task_id}"
                )
        consumed = {key for task in plan.tasks for key in task.measurements}
        required = {m.key for m in project.measurements.values() if m.required}
        if required - consumed:
            raise ValueError("The plan omits required project measurements")
        validating_tasks = {check.task_id for check in plan.required_checks}
        validated = {
            key for task in plan.tasks if task.id in validating_tasks for key in task.measurements
        }
        if required - validated:
            raise ValueError(
                "Required project measurements must be declared by a required validator"
            )

    def execute(self, context: TaskContext):
        capability = self.get(context.task.capability)
        arguments = capability.arguments.model_validate(context.task.arguments)
        outcome = capability.handler(context, arguments)
        if not isinstance(outcome, Outcome):
            raise TypeError("Capability must return a typed Outcome")
        names = [check.name for check in outcome.checks]
        if len(set(names)) != len(names):
            raise ValueError("Duplicate check results")
        if outcome.checks and capability.kind != "validator":
            raise ValueError("Non-validator capabilities cannot supply acceptance checks")
        if set(names) - set(capability.checks):
            raise ValueError("Capability emitted undeclared acceptance checks")
        for artifact in outcome.artifacts:
            if artifact.kind not in capability.artifact_kinds:
                raise ValueError("Capability emitted an undeclared artifact kind")
            if artifact.task_id != context.task.id or artifact.input_hash != context.input_hash:
                raise ValueError("Artifact does not belong to the current task inputs")
            self._verify_artifact(context, artifact)
        return outcome

    @staticmethod
    def _verify_artifact(context, artifact):
        expected = (
            f"projects/{context.project.id}/artifacts/{context.task.id}/{context.input_hash}/"
        )
        if not artifact.path.startswith(expected):
            raise ValueError("Artifact belongs to another project or task")
        context.store.read_blob(artifact)


class EmptyArguments(Record):
    pass


class SpecArguments(Record):
    representation: Literal["part", "drawing_2d", "building"]


class ValidationArguments(Record):
    specification_task: str = Field(min_length=1)


def inventory(context: TaskContext, arguments: EmptyArguments) -> Outcome:
    artifact = context.emit(
        "inventory.json",
        "source_inventory",
        {
            "sources": [source.model_dump(mode="json") for source in context.project.sources],
            "interpretation": "not_performed",
        },
    )
    return Outcome(
        artifacts=[artifact],
        summary="Inventoried immutable source copies; no OCR or image interpretation performed.",
    )


def prepare_specification(context: TaskContext, arguments: SpecArguments) -> Outcome:
    # This is the scripted-interpreter boundary. It serializes supplied facts;
    # it deliberately does not claim to infer geometry from source images.
    values = {}
    for key in context.task.measurements:
        measurement = context.measurement(key)
        values[key] = {
            "value": measurement.value,
            "unit": measurement.unit,
            "status": measurement.status,
            "revision": measurement.revision,
            "evidence": [e.model_dump(mode="json") for e in measurement.evidence],
        }
    artifact = context.emit(
        "specification.json",
        "model_spec",
        {
            "schema_version": 1,
            "representation": arguments.representation,
            "intent": context.project.intent.model_dump(mode="json"),
            "measurements": values,
            "geometry_generated": False,
            "interpreter": "scripted",
        },
    )
    return Outcome(
        artifacts=[artifact],
        summary=f"Prepared {arguments.representation} specification from supplied measurements; geometry is not generated.",
    )


def validate_specification(context: TaskContext, arguments: ValidationArguments) -> Outcome:
    artifacts = context.dependency_artifacts(arguments.specification_task)
    candidates = [artifact for artifact in artifacts if artifact.kind == "model_spec"]
    if len(candidates) != 1:
        raise ValueError("Expected exactly one specification artifact")
    value = context.store.read_artifact(candidates[0])
    expected = {
        key: {
            "value": context.measurement(key).value,
            "unit": context.measurement(key).unit,
            "status": context.measurement(key).status,
            "revision": context.measurement(key).revision,
            "evidence": [e.model_dump(mode="json") for e in context.measurement(key).evidence],
        }
        for key in context.task.measurements
    }
    resolved = all(
        context.measurement(key).usable(context.project.intent.fidelity)
        for key in context.task.measurements
    )
    matches = value.get("measurements") == expected
    representation_matches = value.get("representation") == context.project.intent.representation
    checks = [
        Check(
            name="measurements_resolved",
            status="pass" if resolved else "fail",
            message="Required measurements are resolved for the requested fidelity."
            if resolved
            else "Some required measurements remain unresolved.",
        ),
        Check(
            name="specification_matches",
            status="pass" if matches and representation_matches else "fail",
            message="Specification agrees with the stored measurements and representation."
            if matches and representation_matches
            else "Specification changed measurements or representation.",
            expected=expected,
            observed=value.get("measurements"),
        ),
    ]
    report = context.emit(
        "validation.json",
        "validation_report",
        {
            "scope": "specification_contract_only",
            "geometry_validated": False,
            "checks": [check.model_dump(mode="json") for check in checks],
        },
    )
    return Outcome(
        artifacts=[report],
        checks=checks,
        summary="Audited the serialized specification against authoritative stored facts.",
    )


def default_registry() -> CapabilityRegistry:
    registry = CapabilityRegistry()
    registry.register(
        Capability(
            "documents.inventory",
            "1",
            EmptyArguments,
            inventory,
            artifact_kinds=("source_inventory",),
        )
    )
    for name in ("mechanical.prepare_spec", "drawings.prepare_spec", "buildings.prepare_spec"):
        registry.register(
            Capability(
                name, "1", SpecArguments, prepare_specification, artifact_kinds=("model_spec",)
            )
        )
    registry.register(
        Capability(
            "specification.validate",
            "1",
            ValidationArguments,
            validate_specification,
            kind="validator",
            checks=("measurements_resolved", "specification_matches"),
            dependency_arguments=("specification_task",),
            artifact_kinds=("validation_report",),
        )
    )
    from .mechanical import register_mechanical

    register_mechanical(registry)
    return registry
