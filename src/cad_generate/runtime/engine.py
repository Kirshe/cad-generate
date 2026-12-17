"""A durable LangGraph control loop over transactional application state."""

import hashlib
import sqlite3
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from .capabilities import (
    CapabilityRegistry,
    RetryableTaskError,
    TaskContext,
    UnsupportedCapability,
    default_registry,
)
from .models import (
    UNIT_MM,
    Answer,
    Job,
    Measurement,
    Project,
    ProjectStatus,
    Question,
    QuestionRound,
    TaskState,
    new_id,
)
from .planner import Planner, ScriptedPlanner
from .store import ProjectStore, canonical


class GraphState(TypedDict):
    project_id: str
    next: str


class Orchestrator:
    def __init__(
        self,
        root: Path | str = ".cad-generate",
        *,
        registry: CapabilityRegistry | None = None,
        planner: Planner | None = None,
        interpreter=None,
    ):
        self.store = ProjectStore(root)
        self.registry = registry or default_registry()
        self.planner = planner or ScriptedPlanner()
        self.interpreter = interpreter
        self._checkpoints = sqlite3.connect(
            self.store.root / "checkpoints.sqlite", check_same_thread=False
        )
        graph = StateGraph(GraphState)
        graph.add_node("prepare", self._prepare)
        graph.add_node("execute", self._execute)
        graph.add_node("await_answers", self._await_answers)
        graph.add_edge(START, "prepare")
        graph.add_conditional_edges(
            "prepare",
            lambda state: state["next"],
            {"execute": "execute", "ask": "await_answers", "end": END},
        )
        graph.add_edge("execute", "prepare")
        graph.add_edge("await_answers", "prepare")
        self.graph = graph.compile(checkpointer=SqliteSaver(self._checkpoints))

    def close(self):
        self._checkpoints.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def create(self, job: Job, *, base_dir: Path | None = None) -> Project:
        return self.store.create(job, base_dir)

    def run(self, project_id: str) -> Project:
        with self.store.lock(project_id):
            return self._drive(project_id)

    def create_drawing(self, paths, prompt, **kwargs):
        from .drawing_flow import DrawingFlow

        return DrawingFlow(self).create(paths, prompt, **kwargs)

    def approve(self, project_id, fingerprint):
        from .drawing_flow import DrawingFlow

        return DrawingFlow(self).approve(project_id, fingerprint)

    def submit_proposal(self, project_id, proposal, expected_revision, *, validate_evidence=None):
        from .drawing_flow import DrawingFlow
        from .models import DrawingProposal

        if not isinstance(proposal, DrawingProposal):
            raise TypeError("Supply a typed DrawingProposal")
        return DrawingFlow(self).submit(
            project_id, proposal, expected_revision, validate_evidence=validate_evidence
        )

    def choose(self, project_id, question_id, choice):
        from .drawing_flow import DrawingFlow

        return DrawingFlow(self).choose(project_id, question_id, choice)

    def repair(self, project_id, feedback=None):
        from .drawing_flow import DrawingFlow

        return DrawingFlow(self).repair(project_id, feedback)

    def _drive(self, project_id):
        project = self.store.get(project_id)
        if project.status in (
            ProjectStatus.COMPLETED,
            ProjectStatus.FAILED,
            ProjectStatus.BUDGET_EXHAUSTED,
            ProjectStatus.UNSUPPORTED,
        ):
            if project.status == ProjectStatus.COMPLETED:
                try:
                    self.store.verify_files(project)
                except (ValueError, OSError) as exc:
                    return self._fail(project_id, str(exc))
            return project
        if project.drawing_request:
            from .drawing_flow import DrawingFlow

            blocked = DrawingFlow(self).preflight(project)
            if blocked is not None:
                return blocked
            project = self.store.get(project_id)
        config = {
            "configurable": {"thread_id": project_id},
            "recursion_limit": project.budget.max_task_attempts * 4 + 30,
        }
        snapshot = self.graph.get_state(config)
        paused = any(task.interrupts for task in snapshot.tasks)
        if project.pending_questions:
            return project
        if paused:
            # Answers are committed before resuming the graph. A process death
            # between those operations is recoverable by calling run again.
            input_ = Command(resume={"round_id": project.question_rounds[-1].id})
        elif snapshot.next:
            input_ = None  # Resume a checkpoint whose next node has not committed.
        else:
            input_ = {"project_id": project_id, "next": "end"}
        with tracing_context(enabled=False):
            self.graph.invoke(input_, config)
        return self.store.get(project_id)

    def answer(self, project_id: str, answers: dict[str, Answer]) -> Project:
        if not answers:
            raise ValueError("Supply at least one answer")
        if any(not isinstance(answer, Answer) for answer in answers.values()):
            raise TypeError("Answers must be typed Answer records")
        with self.store.lock(project_id):

            def apply(project):
                if project.status != ProjectStatus.AWAITING_INPUT:
                    raise ValueError("Project is not awaiting input")
                pending = {q.id: q for q in project.pending_questions}
                if set(answers) - pending.keys():
                    raise ValueError("Unknown or already answered question")
                measurements = dict(project.measurements)
                for question_id, answer in answers.items():
                    key = pending[question_id].measurement_key
                    if key is None:
                        raise ValueError("Use choose to answer intent questions")
                    measurements[key] = self._confirmed(measurements[key], answer)
                rounds = [
                    round_.model_copy(
                        update={
                            "questions": [
                                q.model_copy(update={"answer": answers[q.id]})
                                if q.id in answers
                                else q
                                for q in round_.questions
                            ]
                        }
                    )
                    for round_ in project.question_rounds
                ]
                return project.model_copy(
                    update={"measurements": measurements, "question_rounds": rounds}
                )

            self.store.update(
                project_id,
                "questions.answered",
                apply,
                {
                    "question_ids": sorted(answers),
                    "answers": {
                        key: value.model_dump(mode="json") for key, value in answers.items()
                    },
                },
            )
            return self._drive(project_id)

    def revise(
        self, project_id: str, key: str, answer: Answer, *, expected_revision: int | None = None
    ) -> Project:
        """An explicit user correction; preserve history and invalidate dependents."""
        with self.store.lock(project_id):

            def apply(project):
                if expected_revision is not None and project.revision != expected_revision:
                    raise ValueError("Project revision is stale; read the project before revising")
                if project.pending_questions:
                    raise ValueError("Answer pending questions before revising measurements")
                if key not in project.measurements:
                    raise ValueError(f"Unknown measurement: {key}")
                measurements = dict(project.measurements)
                measurements[key] = self._confirmed(measurements[key], answer)
                invalid = (
                    {task.id for task in project.plan.tasks if key in task.measurements}
                    if project.plan
                    else set()
                )
                while project.plan:
                    downstream = {
                        task.id for task in project.plan.tasks if set(task.dependencies) & invalid
                    }
                    if downstream <= invalid:
                        break
                    invalid |= downstream
                states = {
                    task_id: TaskState() if task_id in invalid else state
                    for task_id, state in project.tasks.items()
                }
                return project.model_copy(
                    update={
                        "measurements": measurements,
                        "tasks": states,
                        "status": ProjectStatus.RUNNING,
                        "error": None,
                    }
                )

            previous = self.store.get(project_id).measurements.get(key)
            self.store.update(
                project_id,
                "measurement.revised",
                apply,
                {
                    "key": key,
                    "answer": answer.model_dump(mode="json"),
                    "previous": previous.model_dump(mode="json") if previous else None,
                },
            )
            return self._drive(project_id)

    @staticmethod
    def _confirmed(measurement: Measurement, answer: Answer) -> Measurement:
        value = answer.value * UNIT_MM[answer.unit] / UNIT_MM[measurement.unit]
        return Measurement.model_validate(
            {
                **measurement.model_dump(),
                "value": value,
                "status": "confirmed",
                "revision": measurement.revision + 1,
                "note": "Explicit user confirmation or correction",
            }
        )

    def _fail(self, project_id, message, status=ProjectStatus.FAILED):
        return self.store.update(
            project_id,
            "project." + status.value,
            lambda p: p.model_copy(update={"status": status, "error": message}),
            {"message": message},
        )

    def _prepare(self, state: GraphState):
        project_id = state["project_id"]
        project = self.store.get(project_id)
        if project.status in (
            ProjectStatus.FAILED,
            ProjectStatus.BUDGET_EXHAUSTED,
            ProjectStatus.UNSUPPORTED,
        ):
            return {"next": "end"}
        try:
            self.store.verify_files(project)
            if project.plan is None:
                plan = self.planner.plan(project, self.registry)
                self.registry.validate_plan(plan, project)
                project = self.store.update(
                    project_id,
                    "plan.created",
                    lambda p: p.model_copy(
                        update={
                            "plan": plan,
                            "tasks": {task.id: TaskState() for task in plan.tasks},
                            "status": ProjectStatus.RUNNING,
                        }
                    ),
                    {"plan": plan.model_dump(mode="json")},
                )
            else:
                self.registry.validate_plan(project.plan, project)
        except UnsupportedCapability as exc:
            self._fail(project_id, str(exc), ProjectStatus.UNSUPPORTED)
            return {"next": "end"}
        except (ValueError, OSError) as exc:
            self._fail(project_id, str(exc))
            return {"next": "end"}
        failed = [key for key, task in project.tasks.items() if task.status == "failed"]
        if failed:
            self._fail(project_id, f"Failed task(s): {', '.join(failed)}")
            return {"next": "end"}
        if project.pending_questions:
            return {"next": "ask"}
        if all(task.status == "succeeded" for task in project.tasks.values()):
            produced = {
                artifact.kind
                for task in project.tasks.values()
                for artifact in task.outcome.artifacts
            }
            if set(project.intent.outputs) - produced:
                self._fail(project_id, "Required deliverable was not produced")
                return {"next": "end"}
            for requirement in project.plan.required_checks:
                result = project.tasks[requirement.task_id].outcome
                checks = {check.name: check for check in result.checks}
                if requirement.name not in checks or checks[requirement.name].status != "pass":
                    self._fail(
                        project_id,
                        f"Required check did not pass: {requirement.task_id}/{requirement.name}",
                    )
                    return {"next": "end"}
            self.store.update(
                project_id,
                "project.completed",
                lambda p: p.model_copy(update={"status": ProjectStatus.COMPLETED, "error": None}),
            )
            return {"next": "end"}
        if project.total_attempts >= project.budget.max_task_attempts:
            self._fail(
                project_id, "Total task attempt budget exhausted", ProjectStatus.BUDGET_EXHAUSTED
            )
            return {"next": "end"}
        task = self._ready(project)
        if task is None:
            self._fail(project_id, "No executable task; plan is blocked")
            return {"next": "end"}
        unresolved = [
            project.measurements[key]
            for key in task.measurements
            if not project.measurements[key].usable(project.intent.fidelity)
        ]
        if unresolved:
            questions = [
                Question(
                    id=new_id(),
                    measurement_key=m.key,
                    task_id=task.id,
                    prompt=f"Confirm {m.label} in {m.unit}."
                    + (
                        f" The proposed value is {m.value:g} {m.unit}."
                        if m.value is not None
                        else " This measurement is missing."
                    ),
                    reason="missing" if m.value is None else "assumption_requires_confirmation",
                    evidence=m.evidence,
                )
                for m in unresolved
            ]
            round_ = QuestionRound(id=new_id(), questions=questions)
            self.store.update(
                project_id,
                "questions.created",
                lambda p: p.model_copy(
                    update={
                        "question_rounds": [*p.question_rounds, round_],
                        "status": ProjectStatus.AWAITING_INPUT,
                    }
                ),
                {"round": round_.model_dump(mode="json")},
            )
            return {"next": "ask"}
        return {"next": "execute"}

    @staticmethod
    def _ready(project):
        for task in project.plan.tasks:
            if project.tasks[task.id].status in ("pending", "running") and all(
                project.tasks[key].status == "succeeded" for key in task.dependencies
            ):
                return task
        return None

    def _await_answers(self, state: GraphState):
        project = self.store.get(state["project_id"])
        round_ = project.question_rounds[-1]
        response = interrupt(
            {
                "project_id": project.id,
                "round_id": round_.id,
                "questions": [q.model_dump(mode="json") for q in round_.questions],
            }
        )
        project = self.store.get(project.id)
        if response != {"round_id": round_.id} or project.pending_questions:
            raise ValueError("Question round has not been answered")
        self.store.update(
            project.id,
            "questions.resumed",
            lambda p: p.model_copy(update={"status": ProjectStatus.RUNNING}),
        )
        return {"next": "execute"}

    def _execute(self, state: GraphState):
        project = self.store.get(state["project_id"])
        task = self._ready(project)
        if task is None:
            return {}
        # A checkpoint can replay execute after the previous tool committed in
        # application state. The next ready task may differ, so repeat preflight.
        try:
            self.store.verify_files(project)
            self.registry.validate_plan(project.plan, project)
        except UnsupportedCapability as exc:
            self._fail(project.id, str(exc), ProjectStatus.UNSUPPORTED)
            return {}
        except (ValueError, OSError) as exc:
            self._fail(project.id, str(exc))
            return {}
        if project.total_attempts >= project.budget.max_task_attempts or any(
            not project.measurements[key].usable(project.intent.fidelity)
            for key in task.measurements
        ):
            return {}  # prepare records the budget stop or creates questions.
        previous = project.tasks[task.id]
        if previous.attempts >= task.max_attempts:
            self._fail(project.id, f"Task {task.id} exhausted its attempt budget")
            return {}
        capability = self.registry.get(task.capability)
        inputs = {
            "task": task.model_dump(mode="json"),
            "capability_version": capability.version,
            "intent": project.intent.model_dump(mode="json"),
            "drawing_proposal": project.drawing_proposal.model_dump(mode="json")
            if project.drawing_proposal
            else None,
            "measurements": {
                key: project.measurements[key].model_dump(mode="json") for key in task.measurements
            },
            "sources": [source.model_dump(mode="json") for source in project.sources],
            "dependencies": {
                key: [a.sha256 for a in project.tasks[key].outcome.artifacts]
                for key in task.dependencies
            },
        }
        input_hash = hashlib.sha256(canonical(inputs).encode()).hexdigest()
        claimed = TaskState(status="running", attempts=previous.attempts + 1, input_hash=input_hash)
        project = self.store.update(
            project.id,
            "task.started",
            lambda p: p.model_copy(
                update={
                    "tasks": {**p.tasks, task.id: claimed},
                    "total_attempts": p.total_attempts + 1,
                    "status": ProjectStatus.RUNNING,
                }
            ),
            {"task_id": task.id, "attempt": claimed.attempts, "input_hash": input_hash},
        )
        try:
            outcome = self.registry.execute(TaskContext(project, task, self.store, input_hash))
        except Exception as exc:  # noqa: BLE001 -- persist failures at the trusted tool boundary
            retry = isinstance(exc, RetryableTaskError) and claimed.attempts < task.max_attempts
            result = claimed.model_copy(
                update={
                    "status": "pending" if retry else "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            self.store.update(
                project.id,
                "task.retry" if retry else "task.failed",
                lambda p: p.model_copy(update={"tasks": {**p.tasks, task.id: result}}),
                {"task_id": task.id, "error": result.error},
            )
        else:
            result = claimed.model_copy(update={"status": "succeeded", "outcome": outcome})
            self.store.update(
                project.id,
                "task.completed",
                lambda p: p.model_copy(update={"tasks": {**p.tasks, task.id: result}}),
                {"task_id": task.id, "outcome": outcome.model_dump(mode="json")},
            )
        return {}
