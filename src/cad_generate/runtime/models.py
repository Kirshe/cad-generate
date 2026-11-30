"""Versioned contracts shared by planners, the executor and capabilities."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, JsonValue, model_validator


def new_id() -> str:
    return uuid4().hex


def now() -> str:
    return datetime.now(UTC).isoformat()


Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")]
Unit = Literal["mm", "cm", "m", "in"]
UNIT_MM = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4}


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class ProjectStatus(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    AWAITING_INPUT = "awaiting_input"
    FAILED = "failed"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNSUPPORTED = "unsupported"
    COMPLETED = "completed"


class Intent(Record):
    description: str = Field(min_length=1)
    domain: Literal["mechanical", "aerospace", "marine", "building", "real_estate", "general"]
    representation: Literal["part", "drawing_2d", "building", "assembly", "surface"]
    purpose: Literal["digitization", "visualization", "engineering", "printing"]
    fidelity: Literal["illustrative", "documented", "verified"] = "documented"
    outputs: list[str] = Field(default_factory=lambda: ["model_spec"], min_length=1)


class Evidence(Record):
    source_id: Identifier
    page: int = Field(default=1, ge=1)
    region: tuple[FiniteFloat, FiniteFloat, FiniteFloat, FiniteFloat] | None = None
    note: str = ""

    @model_validator(mode="after")
    def check_region(self):
        if self.region:
            x, y, width, height = self.region
            if min(x, y) < 0 or min(width, height) <= 0 or x + width > 1 or y + height > 1:
                raise ValueError("Evidence region must be a normalized x/y/width/height box")
        return self


class Measurement(Record):
    key: Identifier
    label: str
    value: FiniteFloat | None = None
    unit: Unit = "mm"
    status: Literal["unknown", "observed", "derived", "assumed", "confirmed"] = "unknown"
    required: bool = True
    minimum: FiniteFloat | None = None
    maximum: FiniteFloat | None = None
    tolerance: FiniteFloat = Field(default=0.05, ge=0)
    evidence: list[Evidence] = Field(default_factory=list)
    note: str = ""
    revision: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def check_value(self):
        if (self.value is None) != (self.status == "unknown"):
            raise ValueError(
                "Unknown measurements need a null value; known measurements need a value"
            )
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Measurement minimum exceeds maximum")
        if self.value is not None:
            if self.minimum is not None and self.value < self.minimum:
                raise ValueError(f"{self.key} must be at least {self.minimum} {self.unit}")
            if self.maximum is not None and self.value > self.maximum:
                raise ValueError(f"{self.key} must be at most {self.maximum} {self.unit}")
        return self

    def usable(self, fidelity: str) -> bool:
        return self.value is not None and (self.status != "assumed" or fidelity == "illustrative")


class Answer(Record):
    value: FiniteFloat
    unit: Unit


class SourceInput(Record):
    id: Identifier
    path: str
    revision: str | None = None


class SourceDocument(Record):
    id: Identifier
    original_name: str
    revision: str | None = None
    path: str
    sha256: str
    size_bytes: int = Field(ge=0)


class Budget(Record):
    max_task_attempts: int = Field(default=20, ge=1, le=1000)


class Job(Record):
    schema_version: Literal[1] = 1
    intent: Intent
    sources: list[SourceInput] = Field(default_factory=list)
    measurements: list[Measurement] = Field(default_factory=list)
    budget: Budget = Field(default_factory=Budget)

    @model_validator(mode="after")
    def unique_inputs(self):
        for values, label in (
            ([s.id for s in self.sources], "source"),
            ([m.key for m in self.measurements], "measurement"),
        ):
            if len(set(values)) != len(values):
                raise ValueError(f"Duplicate {label} identifier")
        source_ids = {s.id for s in self.sources}
        for measurement in self.measurements:
            if any(e.source_id not in source_ids for e in measurement.evidence):
                raise ValueError(f"Unknown evidence source for {measurement.key}")
        return self


class Task(Record):
    id: Identifier
    capability: str
    capability_version: str = "1"
    dependencies: list[Identifier] = Field(default_factory=list)
    measurements: list[Identifier] = Field(default_factory=list)
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    max_attempts: int = Field(default=2, ge=1, le=10)


class RequiredCheck(Record):
    task_id: Identifier
    name: Identifier


class WorkPlan(Record):
    version: int = Field(default=1, ge=1)
    rationale: str
    tasks: list[Task] = Field(min_length=1)
    required_checks: list[RequiredCheck] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_graph(self):
        ids = [task.id for task in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate task identifier")
        resolved: set[str] = set()
        remaining = {task.id: task for task in self.tasks}
        for task in self.tasks:
            if len(set(task.dependencies)) != len(task.dependencies) or len(
                set(task.measurements)
            ) != len(task.measurements):
                raise ValueError(f"Duplicate dependency or measurement on {task.id}")
            if set(task.dependencies) - set(ids):
                raise ValueError(f"Unknown dependency on {task.id}")
        while remaining:
            ready = [key for key, task in remaining.items() if set(task.dependencies) <= resolved]
            if not ready:
                raise ValueError("Work plan contains a dependency cycle")
            for key in ready:
                resolved.add(key)
                del remaining[key]
        keys = [(check.task_id, check.name) for check in self.required_checks]
        if len(set(keys)) != len(keys) or any(key[0] not in ids for key in keys):
            raise ValueError("Required checks must be unique and reference existing tasks")
        return self


class Artifact(Record):
    id: str
    task_id: Identifier
    name: str
    kind: str
    path: str
    sha256: str
    input_hash: str


class Check(Record):
    name: Identifier
    status: Literal["pass", "fail", "unverified"]
    message: str
    expected: JsonValue = None
    observed: JsonValue = None


class Outcome(Record):
    artifacts: list[Artifact] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    summary: str = ""


class TaskState(Record):
    status: Literal["pending", "running", "succeeded", "failed"] = "pending"
    attempts: int = 0
    input_hash: str | None = None
    outcome: Outcome | None = None
    error: str | None = None


class Question(Record):
    id: str
    measurement_key: Identifier
    task_id: Identifier
    prompt: str
    reason: Literal["missing", "assumption_requires_confirmation"]
    evidence: list[Evidence] = Field(default_factory=list)
    answer: Answer | None = None


class QuestionRound(Record):
    id: str
    questions: list[Question] = Field(min_length=1)


class Project(Record):
    schema_version: Literal[1] = 1
    id: str
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)
    revision: int = 0
    status: ProjectStatus = ProjectStatus.CREATED
    intent: Intent
    sources: list[SourceDocument] = Field(default_factory=list)
    measurements: dict[str, Measurement] = Field(default_factory=dict)
    budget: Budget = Field(default_factory=Budget)
    total_attempts: int = 0
    plan: WorkPlan | None = None
    tasks: dict[str, TaskState] = Field(default_factory=dict)
    question_rounds: list[QuestionRound] = Field(default_factory=list)
    error: str | None = None

    @property
    def pending_questions(self) -> list[Question]:
        return [
            question
            for round_ in self.question_rounds
            for question in round_.questions
            if question.answer is None
        ]


class Event(Record):
    sequence: int
    project_id: str
    kind: str
    at: str
    payload: dict[str, JsonValue]
