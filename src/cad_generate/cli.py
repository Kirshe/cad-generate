"""Command-line entry point for local projects and evaluation tooling."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["eval"]:
        from .evalset import main as evaluation_main

        return evaluation_main(argv[1:])

    parser = argparse.ArgumentParser(
        prog="cad-generate",
        description="Resumable drawing intake, clarification, review and mechanical CAD generation.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path(".cad-generate"),
        help="Project database, checkpoints and artifact directory",
    )
    parser.add_argument(
        "--json", action="store_true", help="Print structured output (place before the subcommand)"
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser(
        "capabilities", help="Describe installed capabilities and their argument schemas"
    )
    commands.add_parser("projects", help="List local projects")
    create = commands.add_parser(
        "create", help="Create a project from a scripted job JSON without executing it"
    )
    create.add_argument("job", type=Path)
    run = commands.add_parser("run", help="Run a job JSON or resume an existing project ID")
    run.add_argument("target")
    show = commands.add_parser("show", help="Show state, questions and generated artifacts")
    show.add_argument("project_id")
    events = commands.add_parser(
        "events", help="Print the append-only project event log as JSON lines"
    )
    events.add_argument("project_id")
    ingest = commands.add_parser(
        "ingest", help="Interpret drawing images/PDFs and prepare a reviewable CAD proposal"
    )
    ingest.add_argument("drawings", type=Path, nargs="+")
    ingest.add_argument(
        "--request", required=True, help="What should be reconstructed and how it will be used"
    )
    ingest.add_argument(
        "--outputs",
        nargs="+",
        choices=("step", "stl", "glb", "dxf", "cadquery_script", "model_spec"),
    )
    ingest.add_argument(
        "--proposal",
        type=Path,
        help="Import a manually authored proposal for offline development; skips vision",
    )
    ingest.add_argument("--max-model-calls", type=int, default=4)
    ingest.add_argument("--max-model-output-tokens", type=int, default=20000)
    approve = commands.add_parser(
        "approve", help="Approve the displayed proposal fingerprint and generate CAD"
    )
    approve.add_argument("project_id")
    approve.add_argument("--fingerprint", required=True)
    choose = commands.add_parser("choose", help="Answer an intent question and resume")
    choose.add_argument("project_id")
    choose.add_argument("question", help="Question ID or target: representation/purpose")
    choose.add_argument("choice")
    repair = commands.add_parser(
        "repair", help="Request a bounded model-assisted geometry repair; returns to review"
    )
    repair.add_argument("project_id")
    repair.add_argument(
        "--feedback", help="Correction to the feature plan; defaults to recorded task results"
    )
    usage = commands.add_parser(
        "usage", help="Show persisted model calls, model versions and token usage"
    )
    usage.add_argument("project_id")
    for name, help_ in (
        ("answer", "Answer a pending measurement question and resume"),
        ("revise", "Explicitly correct a measurement and rebuild affected tasks"),
    ):
        command = commands.add_parser(name, help=help_)
        command.add_argument("project_id")
        command.add_argument("measurement", help="Measurement key (or question ID for answer)")
        command.add_argument("value", type=float)
        command.add_argument("--unit", required=True, choices=("mm", "cm", "m", "in"))
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return

    from .runtime import Answer, Job, Orchestrator
    from .runtime.models import Budget, DrawingProposal, ProjectStatus
    from .runtime.store import ProjectBusy

    def load_job(path):
        return Job.model_validate_json(path.read_text(encoding="utf-8"))

    try:
        with Orchestrator(args.workspace) as runtime:
            if args.command == "capabilities":
                print(json.dumps(runtime.registry.describe(), indent=2))
                return
            if args.command == "projects":
                projects = runtime.store.list_projects()
                print(
                    json.dumps([p.model_dump(mode="json") for p in projects], indent=2)
                    if args.json
                    else "\n".join(f"{p.id}  {p.status}  {p.intent.description}" for p in projects)
                )
                return
            if args.command == "events":
                for event in runtime.store.events(args.project_id):
                    print(event.model_dump_json())
                return
            if args.command == "usage":
                from .models_api import CallJournal

                runtime.store.get(args.project_id)
                print(json.dumps(CallJournal(runtime.store).describe(args.project_id), indent=2))
                return
            if args.command == "ingest":
                proposal = (
                    DrawingProposal.model_validate_json(args.proposal.read_text())
                    if args.proposal
                    else None
                )
                project = runtime.create_drawing(
                    args.drawings,
                    args.request,
                    outputs=args.outputs,
                    proposal=proposal,
                    budget=Budget(
                        max_model_calls=args.max_model_calls,
                        max_model_output_tokens=args.max_model_output_tokens,
                    ),
                )
                # Print the ID even if provider configuration/network intake subsequently fails.
                if not args.json:
                    print(f"Created project: {project.id}", flush=True)
                project = runtime.run(project.id)
            elif args.command == "approve":
                project = runtime.approve(args.project_id, args.fingerprint)
            elif args.command == "choose":
                project = runtime.choose(args.project_id, args.question, args.choice)
            elif args.command == "repair":
                project = runtime.repair(args.project_id, args.feedback)
            elif args.command == "create":
                project = runtime.create(load_job(args.job), base_dir=args.job.resolve().parent)
            elif args.command == "run":
                path = Path(args.target)
                if path.is_file():
                    project = runtime.create(load_job(path), base_dir=path.resolve().parent)
                    project_id = project.id
                else:
                    project_id = args.target
                project = runtime.run(project_id)
            elif args.command == "show":
                project = runtime.store.get(args.project_id)
            elif args.command == "revise":
                project = runtime.revise(
                    args.project_id, args.measurement, Answer(value=args.value, unit=args.unit)
                )
            else:
                project = runtime.store.get(args.project_id)
                matching = [
                    question
                    for question in project.pending_questions
                    if args.measurement in (question.id, question.measurement_key)
                ]
                if len(matching) != 1:
                    raise ValueError("Specify exactly one pending measurement key or question ID")
                project = runtime.answer(
                    project.id, {matching[0].id: Answer(value=args.value, unit=args.unit)}
                )
            if args.json:
                print(project.model_dump_json(indent=2))
            else:
                print(
                    f"Project: {project.id}\nStatus: {project.status}\nTask attempts: {project.total_attempts}/{project.budget.max_task_attempts}"
                )
                if project.plan:
                    print(f"Plan: {project.plan.rationale}")
                if project.drawing_proposal:
                    from .runtime.drawing_flow import review_fingerprint

                    print(f"Interpretation: {project.drawing_proposal.summary}")
                    print(
                        f"Intent: {project.intent.representation}; {project.intent.purpose}; {project.intent.fidelity}"
                    )
                    print(f"Requested outputs: {', '.join(project.intent.outputs)}")
                    for measurement in project.measurements.values():
                        print(
                            f"  {measurement.key}: {measurement.value} {measurement.unit} ({measurement.status}) — {measurement.label}"
                        )
                        if measurement.note:
                            print(f"    {measurement.note}")
                        for evidence in measurement.evidence:
                            print(
                                f"    Evidence: {evidence.source_id}, page {evidence.page}, region {evidence.region}: {evidence.note}"
                            )
                    for limitation in project.drawing_proposal.limitations:
                        print(f"Limitation: {limitation}")
                    if project.status == ProjectStatus.AWAITING_REVIEW:
                        print("Feature plan:")
                        print(project.drawing_proposal.design.model_dump_json(indent=2))
                        print(f"Review fingerprint: {review_fingerprint(project)}")
                        print(
                            f"Generate: cad-generate --workspace {runtime.store.root} approve {project.id} --fingerprint {review_fingerprint(project)}"
                        )
                for question in project.pending_questions:
                    print(
                        f"Question [{question.measurement_key or question.intent_target}]: {question.prompt}"
                    )
                    if question.choices:
                        print(f"  Choices: {', '.join(question.choices)}")
                    for evidence in question.evidence:
                        print(
                            f"  Source: {evidence.source_id}, page {evidence.page}, region {evidence.region}"
                        )
                for task_id, state in project.tasks.items():
                    print(f"Task {task_id}: {state.status} (attempts: {state.attempts})")
                    if state.error:
                        print(f"  Error: {state.error}")
                    if state.outcome:
                        for artifact in state.outcome.artifacts:
                            print(f"  {artifact.kind}: {runtime.store.path(artifact.path)}")
                        for check in state.outcome.checks:
                            print(f"  Check {check.name}: {check.status}")
                if project.error:
                    print(f"Error: {project.error}")
            if args.command in ("run", "answer", "revise", "ingest", "approve", "choose", "repair"):
                code = {
                    ProjectStatus.COMPLETED: 0,
                    ProjectStatus.AWAITING_INPUT: 3,
                    ProjectStatus.AWAITING_REVIEW: 3,
                    ProjectStatus.AWAITING_INTERPRETATION: 3,
                    ProjectStatus.UNSUPPORTED: 4,
                }.get(project.status, 1)
                if code:
                    raise SystemExit(code)
    except (ValueError, OSError, KeyError, ProjectBusy, sqlite3.Error) as exc:
        parser.exit(2, f"cad-generate: {exc}\n")


if __name__ == "__main__":
    main()
