"""Drawing intake, explicit intent/measurement clarification and fingerprinted review."""

import hashlib
from pathlib import Path

from ..models_api import ModelBudgetExceeded, OpenAIInterpreter
from .models import (
    Budget,
    DrawingRequest,
    Intent,
    Job,
    ProjectStatus,
    Question,
    QuestionRound,
    SourceInput,
    new_id,
)
from .store import canonical

DEFAULT_OUTPUTS = ["step", "stl", "glb", "cadquery_script", "model_spec"]
CAD_OUTPUTS = set(DEFAULT_OUTPUTS) | {"dxf"}


def review_fingerprint(project):
    value = {
        "proposal": project.drawing_proposal.model_dump(mode="json"),
        "intent": project.intent.model_dump(mode="json"),
        "measurements": {k: m.model_dump(mode="json") for k, m in project.measurements.items()},
        "sources": [s.model_dump(mode="json") for s in project.sources],
    }
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def validate_proposal(proposal, sources, request, *, project=None):
    source_ids = {s.id for s in sources}
    if any(e.source_id not in source_ids for m in proposal.measurements for e in m.evidence):
        raise ValueError("Proposal cites an unknown source sheet")
    if request.outputs and set(proposal.intent.outputs) != set(request.outputs):
        raise ValueError("Proposal changed explicitly requested deliverables")
    if project:
        for round_ in project.question_rounds:
            for question in round_.questions:
                if (
                    question.intent_target
                    and question.answer is not None
                    and getattr(proposal.intent, question.intent_target) != question.answer
                ):
                    raise ValueError("Proposal changed a clarified intent answer")
    if any(
        not m.required
        for m in proposal.measurements
        if proposal.design and m.key in proposal.design.references()
    ):
        raise ValueError("Every measurement used by geometry must be required")


def parameters(project):
    from .models import UNIT_MM

    design = project.drawing_proposal.design
    return {
        key: project.measurements[key].value * UNIT_MM[project.measurements[key].unit]
        for key in sorted(design.references())
    }


class DrawingFlow:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store

    def create(
        self, paths, prompt, *, outputs=None, proposal=None, budget=None, interpreter="provider"
    ):
        if not 1 <= len(paths) <= 8:
            raise ValueError("Supply 1–8 drawing images/PDFs")
        request = DrawingRequest(prompt=prompt, outputs=outputs or [], interpreter=interpreter)
        if sum(Path(path).stat().st_size for path in paths) > 16 * 1024**2:
            raise ValueError("Drawing bundle exceeds the 16 MiB intake limit")
        sources = [
            SourceInput(id=f"sheet_{i + 1}", path=str(Path(path).resolve()))
            for i, path in enumerate(paths)
        ]
        if proposal:
            validate_proposal(proposal, sources, request)
        job = Job(
            intent=proposal.intent
            if proposal
            else Intent(
                description=prompt,
                domain="general",
                representation="part",
                purpose="engineering",
                outputs=outputs or DEFAULT_OUTPUTS,
            ),
            sources=sources,
            measurements=proposal.measurements if proposal else [],
            drawing_request=request,
            drawing_proposal=proposal,
            budget=budget or Budget(),
        )
        project = self.runtime.create(job)
        if proposal:
            self.store.update(
                project.id,
                "drawing.proposal_imported",
                lambda p: p,
                {"proposal": proposal.model_dump(mode="json"), "interpreter": "offline_import"},
            )
        return self.store.get(project.id)

    def preflight(self, project):
        """Runs under the project's lock. Return a blocked project or None to execute."""
        if not project.drawing_request:
            return None
        try:
            self.store.verify_files(project)
        except (ValueError, OSError) as exc:
            return self.runtime._fail(project.id, str(exc))
        if project.drawing_proposal is None:
            if project.drawing_request.interpreter == "external_agent":
                if project.status == ProjectStatus.AWAITING_INTERPRETATION:
                    return project
                return self.store.update(
                    project.id,
                    "drawing.interpretation_required",
                    lambda p: p.model_copy(
                        update={"status": ProjectStatus.AWAITING_INTERPRETATION}
                    ),
                )
            interpreter = self.runtime.interpreter or OpenAIInterpreter()
            try:
                proposal = interpreter.interpret(project, self.store)
            except ModelBudgetExceeded as exc:
                return self.runtime._fail(project.id, str(exc), ProjectStatus.BUDGET_EXHAUSTED)
            validate_proposal(proposal, project.sources, project.drawing_request, project=project)
            project = self.store.update(
                project.id,
                "drawing.interpreted",
                lambda p: p.model_copy(
                    update={
                        "drawing_proposal": proposal,
                        "intent": proposal.intent,
                        "measurements": {m.key: m for m in proposal.measurements},
                    }
                ),
                {"proposal": proposal.model_dump(mode="json")},
            )
        proposal = project.drawing_proposal
        validate_proposal(proposal, project.sources, project.drawing_request)
        if project.pending_questions:
            return project
        answered_intent = {
            q.intent_target
            for r in project.question_rounds
            for q in r.questions
            if q.intent_target and q.answer is not None
        }
        intent_questions = [
            Question(
                id=new_id(),
                task_id="review",
                prompt=q.prompt,
                reason="intent_ambiguous",
                intent_target=q.target,
                choices=q.choices,
            )
            for q in proposal.intent_questions
            if q.target not in answered_intent
        ]
        if intent_questions:
            return self._questions(project, intent_questions)
        if (
            proposal.unsupported_reason
            or proposal.design is None
            or project.intent.representation != "part"
        ):
            return self.runtime._fail(
                project.id,
                proposal.unsupported_reason
                or f"No native geometry backend for {project.intent.representation}",
                ProjectStatus.UNSUPPORTED,
            )
        if set(project.intent.outputs) - CAD_OUTPUTS:
            return self.runtime._fail(
                project.id, "Requested format has no installed exporter", ProjectStatus.UNSUPPORTED
            )
        questions = [
            Question(
                id=new_id(),
                task_id="review",
                measurement_key=m.key,
                prompt=f"Confirm {m.label} in {m.unit}. "
                + (
                    f"Proposed: {m.value:g}. "
                    if m.value is not None
                    else "Measurement is missing or conflicting. "
                )
                + m.note,
                reason="missing" if m.value is None else "assumption_requires_confirmation",
                evidence=m.evidence,
            )
            for m in project.measurements.values()
            if m.required and not m.usable(project.intent.fidelity)
        ]
        if questions:
            return self._questions(project, questions)
        proposal.design.resolve(parameters(project))
        if project.approved_fingerprint != review_fingerprint(project):
            if project.status == ProjectStatus.AWAITING_REVIEW:
                return project
            return self.store.update(
                project.id,
                "drawing.review_required",
                lambda p: p.model_copy(
                    update={
                        "status": ProjectStatus.AWAITING_REVIEW,
                        "review_fingerprint": review_fingerprint(p),
                    }
                ),
                {"fingerprint": review_fingerprint(project)},
            )
        return None

    def submit(self, project_id, proposal, expected_revision, *, validate_evidence=None):
        """Accept an external agent's interpretation; never treat it as user approval."""
        with self.store.lock(project_id):
            project = self.store.get(project_id)
            if (
                not project.drawing_request
                or project.drawing_request.interpreter != "external_agent"
            ):
                raise ValueError("External proposals require an external_agent drawing project")
            if expected_revision != project.revision:
                raise ValueError(
                    "Project revision is stale; read the current project before submitting"
                )
            if project.pending_questions:
                raise ValueError("Resolve pending questions before submitting a revised proposal")
            self.store.verify_files(project)
            validate_proposal(proposal, project.sources, project.drawing_request, project=project)
            previous = project.drawing_proposal
            if previous:
                locked = {k: (m.value, m.unit) for k, m in project.measurements.items()}
                proposed = {m.key: (m.value, m.unit) for m in proposal.measurements}
                if (
                    proposed != locked
                    or proposal.intent != project.intent
                    or proposal.intent_questions
                ):
                    raise ValueError(
                        "Revised proposals may change geometry only; use answer/revise for measurements"
                    )
            if validate_evidence is not None:
                validate_evidence(project)
            measurements = (
                project.measurements if previous else {m.key: m for m in proposal.measurements}
            )
            self.store.update(
                project_id,
                "drawing.proposal_submitted",
                lambda p: p.model_copy(
                    update={
                        "drawing_proposal": proposal,
                        "intent": proposal.intent,
                        "measurements": measurements,
                        "approved_fingerprint": None,
                        "review_fingerprint": None,
                        "plan": None,
                        "tasks": {},
                        "status": ProjectStatus.RUNNING,
                        "error": None,
                    }
                ),
                {
                    "actor": "external_agent",
                    "proposal": proposal.model_dump(mode="json"),
                    "previous_tasks": {
                        k: s.model_dump(mode="json") for k, s in project.tasks.items()
                    },
                },
            )
            return self.runtime._drive(project_id)

    def _questions(self, project, questions):
        round_ = QuestionRound(id=new_id(), questions=questions)
        return self.store.update(
            project.id,
            "questions.created",
            lambda p: p.model_copy(
                update={
                    "question_rounds": [*p.question_rounds, round_],
                    "status": ProjectStatus.AWAITING_INPUT,
                }
            ),
            {"round": round_.model_dump(mode="json")},
        )

    def approve(self, project_id, fingerprint):
        with self.store.lock(project_id):
            project = self.store.get(project_id)
            if project.status != ProjectStatus.AWAITING_REVIEW or project.pending_questions:
                raise ValueError("Resolve questions and inspect the proposal before approving")
            self.store.verify_files(project)
            expected = review_fingerprint(project)
            if fingerprint != expected:
                raise ValueError("Review fingerprint is stale; inspect the current proposal")
            project.drawing_proposal.design.resolve(parameters(project))
            self.store.update(
                project_id,
                "drawing.approved",
                lambda p: p.model_copy(
                    update={"approved_fingerprint": expected, "status": ProjectStatus.RUNNING}
                ),
                {"fingerprint": expected},
            )
            return self.runtime._drive(project_id)

    def choose(self, project_id, question_id, choice):
        with self.store.lock(project_id):
            project = self.store.get(project_id)
            matching = [
                q for q in project.pending_questions if question_id in (q.id, q.intent_target)
            ]
            if len(matching) != 1 or not matching[0].intent_target:
                raise ValueError("Specify one pending intent question ID or target")
            question = matching[0]
            if choice not in question.choices:
                raise ValueError(f"Choose one of: {', '.join(question.choices)}")
            intent = Intent.model_validate(
                {**project.intent.model_dump(), question.intent_target: choice}
            )
            rounds = [
                r.model_copy(
                    update={
                        "questions": [
                            q.model_copy(update={"answer": choice}) if q.id == question.id else q
                            for q in r.questions
                        ]
                    }
                )
                for r in project.question_rounds
            ]
            self.store.update(
                project_id,
                "intent.answered",
                lambda p: p.model_copy(
                    update={
                        "intent": intent,
                        "question_rounds": rounds,
                        "drawing_proposal": None
                        if project.drawing_proposal.design is None
                        and not any(q.answer is None for r in rounds for q in r.questions)
                        else project.drawing_proposal,
                    }
                ),
                {"question_id": question.id, "target": question.intent_target, "choice": choice},
            )
            return self.runtime._drive(project_id)

    def repair(self, project_id, feedback):
        with self.store.lock(project_id):
            project = self.store.get(project_id)
            if not project.drawing_proposal or project.pending_questions:
                raise ValueError("Repair needs an interpreted project with resolved questions")
            if project.drawing_request.interpreter == "external_agent":
                raise ValueError(
                    "External-agent projects accept revised proposals; no provider repair is called"
                )
            self.store.verify_files(project)
            if not feedback:
                reports = {
                    key: {
                        "error": state.error,
                        "checks": [c.model_dump(mode="json") for c in state.outcome.checks]
                        if state.outcome
                        else [],
                    }
                    for key, state in project.tasks.items()
                }
                feedback = canonical({"error": project.error, "tasks": reports})
            if len(feedback) > 16000:
                raise ValueError("Repair feedback exceeds 16000 characters")
            interpreter = self.runtime.interpreter or OpenAIInterpreter()
            try:
                proposal = interpreter.interpret(project, self.store, feedback=feedback)
            except ModelBudgetExceeded as exc:
                return self.runtime._fail(project.id, str(exc), ProjectStatus.BUDGET_EXHAUSTED)
            validate_proposal(proposal, project.sources, project.drawing_request)
            locked = {k: (m.value, m.unit) for k, m in project.measurements.items()}
            proposed = {m.key: (m.value, m.unit) for m in proposal.measurements}
            if proposed != locked or proposal.intent != project.intent or proposal.intent_questions:
                raise ValueError(
                    "Repair may change geometry only; intent and measurements are locked"
                )
            self.store.update(
                project_id,
                "drawing.repaired",
                lambda p: p.model_copy(
                    update={
                        "drawing_proposal": proposal,
                        "approved_fingerprint": None,
                        "plan": None,
                        "tasks": {},
                        "error": None,
                        "status": ProjectStatus.RUNNING,
                    }
                ),
                {
                    "feedback": feedback,
                    "proposal": proposal.model_dump(mode="json"),
                    "previous_tasks": {
                        k: s.model_dump(mode="json") for k, s in project.tasks.items()
                    },
                },
            )
            return self.runtime._drive(project_id)
