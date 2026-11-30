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
        description="Local, resumable drawing-reconstruction workflow foundation.",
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
    from .runtime.models import ProjectStatus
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
            if args.command == "create":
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
                for question in project.pending_questions:
                    print(f"Question [{question.measurement_key}]: {question.prompt}")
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
            if args.command in ("run", "answer", "revise"):
                code = {
                    ProjectStatus.COMPLETED: 0,
                    ProjectStatus.AWAITING_INPUT: 3,
                    ProjectStatus.UNSUPPORTED: 4,
                }.get(project.status, 1)
                if code:
                    raise SystemExit(code)
    except (ValueError, OSError, KeyError, ProjectBusy, sqlite3.Error) as exc:
        parser.exit(2, f"cad-generate: {exc}\n")


if __name__ == "__main__":
    main()
