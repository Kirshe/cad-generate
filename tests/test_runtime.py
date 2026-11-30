import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from cad_generate.runtime import Answer, CapabilityRegistry, Job, Orchestrator, default_registry
from cad_generate.runtime.capabilities import (
    RetryableTaskError,
    prepare_specification,
    validate_specification,
)
from cad_generate.runtime.models import Check, Outcome, ProjectStatus, Task, WorkPlan
from cad_generate.runtime.planner import ScriptedPlanner
from cad_generate.runtime.store import ProjectBusy

REPO = Path(__file__).resolve().parents[1]


def job(*, representation="part", missing=True, assumed=False, fidelity="documented", budget=20):
    return Job.model_validate(
        {
            "intent": {
                "description": "Offline workflow integration test",
                "domain": "mechanical",
                "representation": representation,
                "purpose": "engineering",
                "fidelity": fidelity,
            },
            "measurements": [
                {
                    "key": "width",
                    "label": "width",
                    "value": 80,
                    "unit": "mm",
                    "status": "observed",
                    "minimum": 1,
                },
                {
                    "key": "thickness",
                    "label": "thickness",
                    "value": None if missing else 6,
                    "unit": "mm",
                    "status": "unknown" if missing else "assumed" if assumed else "observed",
                    "minimum": 0.1,
                    "maximum": 100,
                },
            ],
            "budget": {"max_task_attempts": budget},
        }
    )


def replacing(name, handler, *, version=None):
    original = default_registry()
    result = CapabilityRegistry()
    for description in original.describe():
        capability = original.get(description["name"])
        if capability.name == name:
            capability = replace(capability, handler=handler, version=version or capability.version)
        result.register(capability)
    return result


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.runtime = Orchestrator(self.root)
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.runtime.close)

    def test_three_routes_use_the_same_executor(self):
        for representation, expected in (
            ("part", "mechanical.prepare_spec"),
            ("drawing_2d", "drawings.prepare_spec"),
            ("building", "buildings.prepare_spec"),
        ):
            with self.subTest(representation=representation):
                project = self.runtime.run(
                    self.runtime.create(job(representation=representation, missing=False)).id
                )
                self.assertEqual(project.status, ProjectStatus.COMPLETED)
                self.assertEqual(project.plan.tasks[1].capability, expected)
                artifact = project.tasks["specification"].outcome.artifacts[0]
                spec = self.runtime.store.read_artifact(artifact)
                self.assertEqual(spec["representation"], representation)
                self.assertFalse(spec["geometry_generated"])
                self.assertEqual(project.total_attempts, 3)

    def test_unknown_geometry_and_export_formats_are_explicitly_unsupported(self):
        for request in (
            job(representation="surface", missing=False),
            job(missing=False).model_copy(
                update={
                    "intent": job(missing=False).intent.model_copy(update={"outputs": ["step"]})
                }
            ),
        ):
            project = self.runtime.run(self.runtime.create(request).id)
            self.assertEqual(project.status, ProjectStatus.UNSUPPORTED)
            self.assertEqual(project.total_attempts, 0)

    def test_pause_then_resume_in_a_different_process(self):
        project = self.runtime.run(self.runtime.create(job()).id)
        self.assertEqual(project.status, ProjectStatus.AWAITING_INPUT)
        self.assertEqual(project.total_attempts, 1)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "cad_generate.cli",
                "--workspace",
                str(self.root),
                "--json",
                "answer",
                project.id,
                "thickness",
                "0.006",
                "--unit",
                "m",
            ],
            cwd=REPO,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        resumed = json.loads(result.stdout)
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["measurements"]["thickness"]["value"], 6)
        self.assertEqual(resumed["tasks"]["inventory"]["attempts"], 1)
        self.assertEqual(resumed["total_attempts"], 3)

    def test_invalid_answer_is_atomic_and_does_not_consume_the_question(self):
        project = self.runtime.run(self.runtime.create(job()).id)
        question = project.pending_questions[0]
        count = len(self.runtime.store.events(project.id))
        with self.assertRaises(ValidationError):
            self.runtime.answer(project.id, {question.id: Answer(value=-1, unit="mm")})
        unchanged = self.runtime.store.get(project.id)
        self.assertEqual(unchanged.revision, project.revision)
        self.assertEqual(unchanged.pending_questions[0].id, question.id)
        self.assertEqual(len(self.runtime.store.events(project.id)), count)
        with self.assertRaisesRegex(ValueError, "Unknown or already answered"):
            self.runtime.answer(project.id, {"stale-question": Answer(value=6, unit="mm")})

    def test_partial_answers_keep_the_project_paused(self):
        request = job().model_copy(
            update={
                "measurements": [
                    m.model_copy(update={"value": None, "status": "unknown"})
                    for m in job().measurements
                ]
            }
        )
        project = self.runtime.run(self.runtime.create(request).id)
        self.assertEqual(len(project.pending_questions), 2)
        first, second = project.pending_questions
        project = self.runtime.answer(project.id, {first.id: Answer(value=80, unit="mm")})
        self.assertEqual(project.status, ProjectStatus.AWAITING_INPUT)
        self.assertEqual(len(project.pending_questions), 1)
        project = self.runtime.answer(project.id, {second.id: Answer(value=6, unit="mm")})
        self.assertEqual(project.status, ProjectStatus.COMPLETED)

    def test_answer_committed_before_a_resume_failure_can_be_recovered(self):
        project = self.runtime.run(self.runtime.create(job()).id)
        with (
            patch.object(
                self.runtime, "_drive", side_effect=RuntimeError("process died after answer commit")
            ),
            self.assertRaises(RuntimeError),
        ):
            self.runtime.answer(
                project.id, {project.pending_questions[0].id: Answer(value=6, unit="mm")}
            )
        self.assertFalse(self.runtime.store.get(project.id).pending_questions)
        with Orchestrator(self.root) as restarted:
            project = restarted.run(project.id)
        self.assertEqual(project.status, ProjectStatus.COMPLETED)
        self.assertEqual(project.total_attempts, 3)

    def test_repeated_run_does_not_repeat_completed_tasks(self):
        project = self.runtime.run(self.runtime.create(job(missing=False)).id)
        events = len(self.runtime.store.events(project.id))
        again = self.runtime.run(project.id)
        self.assertEqual(again.total_attempts, project.total_attempts)
        self.assertEqual(len(self.runtime.store.events(project.id)), events)

    def test_tool_commit_before_checkpoint_does_not_skip_missing_input_preflight(self):
        project = self.runtime.create(job())
        original_update = self.runtime.store.update

        def crash_after_commit(project_id, kind, mutate, payload=None):
            result = original_update(project_id, kind, mutate, payload)
            if kind == "task.completed" and payload["task_id"] == "inventory":
                raise RuntimeError("process died after tool outcome commit")
            return result

        with (
            patch.object(self.runtime.store, "update", side_effect=crash_after_commit),
            self.assertRaisesRegex(RuntimeError, "outcome commit"),
        ):
            self.runtime.run(project.id)
        with Orchestrator(self.root) as restarted:
            project = restarted.run(project.id)
            self.assertEqual(project.status, ProjectStatus.AWAITING_INPUT)
            self.assertEqual(project.total_attempts, 1)
            self.assertEqual(project.tasks["specification"].attempts, 0)
            project = restarted.answer(
                project.id, {project.pending_questions[0].id: Answer(value=6, unit="mm")}
            )
        self.assertEqual(project.status, ProjectStatus.COMPLETED)
        self.assertEqual(project.total_attempts, 3)

    def test_uncommitted_tool_output_is_reused_idempotently_on_replay(self):
        project = self.runtime.create(job(missing=False))
        original_update = self.runtime.store.update

        def crash_before_commit(project_id, kind, mutate, payload=None):
            if kind == "task.completed" and payload["task_id"] == "inventory":
                raise RuntimeError("process died before tool outcome commit")
            return original_update(project_id, kind, mutate, payload)

        with (
            patch.object(self.runtime.store, "update", side_effect=crash_before_commit),
            self.assertRaisesRegex(RuntimeError, "before tool outcome"),
        ):
            self.runtime.run(project.id)
        files = list(
            (self.root / "projects" / project.id / "artifacts" / "inventory").rglob(
                "*-inventory.json"
            )
        )
        self.assertEqual(len(files), 1)
        with Orchestrator(self.root) as restarted:
            project = restarted.run(project.id)
        self.assertEqual(project.status, ProjectStatus.COMPLETED)
        self.assertEqual(project.tasks["inventory"].attempts, 2)
        self.assertEqual(
            files,
            list(
                (self.root / "projects" / project.id / "artifacts" / "inventory").rglob(
                    "*-inventory.json"
                )
            ),
        )

    def test_explicit_correction_invalidates_only_consumers_and_their_dependents(self):
        project = self.runtime.run(self.runtime.create(job(missing=False)).id)
        old_spec = project.tasks["specification"].outcome.artifacts[0]
        old_inventory = project.tasks["inventory"].outcome.artifacts[0]
        revised = self.runtime.revise(project.id, "thickness", Answer(value=8, unit="mm"))
        self.assertEqual(revised.status, ProjectStatus.COMPLETED)
        self.assertEqual(revised.total_attempts, 5)
        self.assertEqual(revised.tasks["inventory"].outcome.artifacts[0].id, old_inventory.id)
        self.assertNotEqual(revised.tasks["specification"].outcome.artifacts[0].id, old_spec.id)
        self.assertEqual(
            self.runtime.store.read_artifact(old_spec)["measurements"]["thickness"]["value"], 6
        )
        completions = [
            e for e in self.runtime.store.events(project.id) if e.kind == "task.completed"
        ]
        self.assertTrue(
            any(
                old_spec.id in [a["id"] for a in e.payload["outcome"]["artifacts"]]
                for e in completions
            )
        )

    def test_engineering_assumptions_require_confirmation(self):
        project = self.runtime.run(self.runtime.create(job(missing=False, assumed=True)).id)
        self.assertEqual(project.pending_questions[0].reason, "assumption_requires_confirmation")
        project = self.runtime.run(
            self.runtime.create(job(missing=False, assumed=True, fidelity="illustrative")).id
        )
        self.assertEqual(project.status, ProjectStatus.COMPLETED)

    def test_corrupted_candidate_specification_cannot_pass_validation(self):
        def wrong_spec(context, arguments):
            value = {
                "representation": "part",
                "measurements": {"width": {"value": 999, "unit": "mm"}},
            }
            return Outcome(artifacts=[context.emit("specification.json", "model_spec", value)])

        with Orchestrator(
            self.root, registry=replacing("mechanical.prepare_spec", wrong_spec)
        ) as runtime:
            project = runtime.run(runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.FAILED)
        self.assertIn("specification_matches", project.error)

    def test_unverified_required_check_blocks_completion(self):
        def unverified(context, arguments):
            result = validate_specification(context, arguments)
            return result.model_copy(
                update={
                    "checks": [
                        check.model_copy(update={"status": "unverified"}) for check in result.checks
                    ]
                }
            )

        with Orchestrator(
            self.root, registry=replacing("specification.validate", unverified)
        ) as runtime:
            project = runtime.run(runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.FAILED)
        self.assertIn("Required check did not pass", project.error)

    def test_builder_cannot_supply_its_own_acceptance_checks(self):
        def self_approving(context, arguments):
            return Outcome(
                checks=[Check(name="specification_matches", status="pass", message="Trust me")]
            )

        with Orchestrator(
            self.root, registry=replacing("mechanical.prepare_spec", self_approving)
        ) as runtime:
            project = runtime.run(runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.FAILED)
        self.assertIn("Non-validator", project.tasks["specification"].error)

    def test_transient_failure_retries_within_the_same_input_identity(self):
        hashes = []

        def flaky(context, arguments):
            hashes.append(context.input_hash)
            if len(hashes) == 1:
                raise RetryableTaskError("Temporary worker interruption")
            return prepare_specification(context, arguments)

        with Orchestrator(
            self.root, registry=replacing("mechanical.prepare_spec", flaky)
        ) as runtime:
            project = runtime.run(runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.COMPLETED)
        self.assertEqual(project.total_attempts, 4)
        self.assertEqual(hashes[0], hashes[1])
        self.assertEqual(project.tasks["specification"].attempts, 2)

    def test_per_task_retry_budget_terminates(self):
        def failing(context, arguments):
            raise RetryableTaskError("Worker remains unavailable")

        with Orchestrator(
            self.root, registry=replacing("mechanical.prepare_spec", failing)
        ) as runtime:
            project = runtime.run(runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.FAILED)
        self.assertEqual(project.tasks["specification"].attempts, 2)
        self.assertEqual(project.total_attempts, 3)

    def test_total_budget_preserves_partial_results_without_accepting_them(self):
        project = self.runtime.run(self.runtime.create(job(missing=False, budget=2)).id)
        self.assertEqual(project.status, ProjectStatus.BUDGET_EXHAUSTED)
        self.assertEqual(project.total_attempts, 2)
        self.assertEqual(project.tasks["validate"].status, "pending")
        self.assertTrue(project.tasks["specification"].outcome.artifacts)

    def test_source_is_copied_and_tampering_is_detected(self):
        source = self.root / "source.svg"
        source.write_text("<svg/>")
        request = Job.model_validate(
            {**job(missing=False).model_dump(), "sources": [{"id": "sheet", "path": str(source)}]}
        )
        project = self.runtime.create(request)
        source.unlink()
        managed = self.runtime.store.path(project.sources[0].path)
        managed.write_text("tampered")
        project = self.runtime.run(project.id)
        self.assertEqual(project.status, ProjectStatus.FAILED)
        self.assertIn("Source checksum mismatch", project.error)
        self.assertEqual(project.total_attempts, 0)

    def test_completed_artifact_tampering_is_detected(self):
        project = self.runtime.run(self.runtime.create(job(missing=False)).id)
        artifact = project.tasks["specification"].outcome.artifacts[0]
        self.runtime.store.path(artifact.path).write_text("{}")
        project = self.runtime.run(project.id)
        self.assertEqual(project.status, ProjectStatus.FAILED)
        self.assertIn("Artifact checksum mismatch", project.error)

    def test_local_project_lock_prevents_concurrent_execution(self):
        project = self.runtime.create(job(missing=False))
        with (
            self.runtime.store.lock(project.id),
            Orchestrator(self.root) as other,
            self.assertRaises(ProjectBusy),
        ):
            other.run(project.id)

    def test_invalid_plans_fail_before_any_tool_runs(self):
        class BadPlanner:
            def plan(self, project, capabilities):
                return WorkPlan(
                    rationale="bad",
                    tasks=[Task(id="build", capability="imaginary.build")],
                    required_checks=[{"task_id": "build", "name": "ok"}],
                )

        with Orchestrator(self.root, planner=BadPlanner()) as runtime:
            project = runtime.run(runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.UNSUPPORTED)
        self.assertEqual(project.total_attempts, 0)

    def test_omitted_required_measurements_are_rejected(self):
        project = self.runtime.create(job(missing=False))
        plan = ScriptedPlanner().plan(project, self.runtime.registry)
        tasks = [
            task.model_copy(update={"measurements": []}) if task.id == "validate" else task
            for task in plan.tasks
        ]
        with self.assertRaisesRegex(ValueError, "required validator"):
            self.runtime.registry.validate_plan(plan.model_copy(update={"tasks": tasks}), project)

    def test_artifact_arguments_must_reference_declared_dependencies(self):
        project = self.runtime.create(job(missing=False))
        plan = ScriptedPlanner().plan(project, self.runtime.registry)
        tasks = [
            task.model_copy(update={"arguments": {"specification_task": "inventory"}})
            if task.id == "validate"
            else task
            for task in plan.tasks
        ]
        with self.assertRaisesRegex(ValueError, "declared dependency"):
            self.runtime.registry.validate_plan(plan.model_copy(update={"tasks": tasks}), project)

    def test_capability_version_is_pinned_by_the_plan(self):
        project = self.runtime.create(job(missing=False))
        plan = ScriptedPlanner().plan(project, self.runtime.registry)
        registry = replacing("mechanical.prepare_spec", prepare_specification, version="2")
        with self.assertRaisesRegex(ValueError, "version mismatch"):
            registry.validate_plan(plan, project)

    def test_new_plans_pin_installed_capability_versions(self):
        registry = replacing("mechanical.prepare_spec", prepare_specification, version="2")
        with Orchestrator(self.root, registry=registry) as runtime:
            project = runtime.run(runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.COMPLETED)
        self.assertEqual(project.plan.tasks[1].capability_version, "2")

    def test_planner_cannot_substitute_json_for_a_requested_cad_export(self):
        class IgnoringPlanner:
            def plan(self, project, capabilities):
                altered = project.model_copy(
                    update={"intent": project.intent.model_copy(update={"outputs": ["model_spec"]})}
                )
                return ScriptedPlanner().plan(altered, capabilities)

        request = job(missing=False)
        request = request.model_copy(
            update={"intent": request.intent.model_copy(update={"outputs": ["step"]})}
        )
        with Orchestrator(self.root, planner=IgnoringPlanner()) as runtime:
            project = runtime.run(runtime.create(request).id)
        self.assertEqual(project.status, ProjectStatus.UNSUPPORTED)
        self.assertEqual(project.total_attempts, 0)

    def test_cycles_and_unknown_dependencies_are_rejected(self):
        for dependencies in (["a"], ["unknown"]):
            with self.assertRaises(ValidationError):
                WorkPlan(
                    rationale="bad",
                    tasks=[Task(id="a", capability="tool", dependencies=dependencies)],
                    required_checks=[{"task_id": "a", "name": "check"}],
                )

    def test_strict_inputs_reject_non_finite_and_coerced_numeric_values(self):
        for value in (float("nan"), float("inf"), True, "6"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                Answer(value=value, unit="mm")

    def test_offline_workflow_makes_no_network_connections(self):
        with patch(
            "socket.socket.connect", side_effect=AssertionError("Network used by offline workflow")
        ):
            project = self.runtime.run(self.runtime.create(job(missing=False)).id)
        self.assertEqual(project.status, ProjectStatus.COMPLETED)


if __name__ == "__main__":
    unittest.main()
