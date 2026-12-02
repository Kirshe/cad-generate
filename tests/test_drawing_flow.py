import copy
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pydantic import ValidationError

from cad_generate.geometry.runner import WorkerError, run_worker
from cad_generate.geometry.spec import Design
from cad_generate.models_api import (
    CallJournal,
    ModelConfig,
    ModelError,
    OpenAIInterpreter,
    strict_schema,
)
from cad_generate.runtime import Answer, Orchestrator
from cad_generate.runtime.drawing_flow import parameters, review_fingerprint
from cad_generate.runtime.models import Budget, DrawingProposal, ProjectStatus

REPO = Path(__file__).resolve().parents[1]
DRAWING = REPO / "evaluation/seed-v1/inputs/c-8ca9cf9d2d69/drawing.png"
FIXTURE = REPO / "examples/mounting_plate.proposal.json"


def proposal(*, complete=False):
    data = json.loads(FIXTURE.read_text())
    if complete:
        data["measurements"][2].update(value=6, status="observed")
    return DrawingProposal.model_validate_json(json.dumps(data))


def response(value, *, status="completed", usage=True):
    result = {
        "id": "response-test",
        "model": "test-model-snapshot",
        "status": status,
        "output": [
            {
                "type": "message",
                "content": [{"type": "output_text", "text": value.model_dump_json()}],
            }
        ],
    }
    if usage:
        result["usage"] = {"input_tokens": 1000, "output_tokens": 800, "total_tokens": 1800}
    return result


class DrawingFlowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.transport = Mock(return_value=response(proposal()))
        self.interpreter = OpenAIInterpreter(
            ModelConfig("test-vision", max_output_tokens=2000), self.transport
        )
        self.runtime = Orchestrator(self.root, interpreter=self.interpreter)
        self.addCleanup(self.runtime.close)

    def create(self, **kwargs):
        return self.runtime.create_drawing(
            [DRAWING], "Reconstruct this plate for engineering review", **kwargs
        )

    def test_vision_intake_questions_then_review_without_generating_files(self):
        project = self.runtime.run(self.create().id)
        self.assertEqual(project.status, ProjectStatus.AWAITING_INPUT)
        self.assertEqual(project.pending_questions[0].measurement_key, "thickness")
        self.assertEqual(project.total_attempts, 0)
        body = self.transport.call_args.args[0]
        self.assertFalse(body["store"])
        self.assertTrue(body["text"]["format"]["strict"])
        self.assertTrue(any(c["type"] == "input_image" for c in body["input"][0]["content"]))
        project = self.runtime.answer(
            project.id, {project.pending_questions[0].id: Answer(value=0.006, unit="m")}
        )
        self.assertEqual(project.status, ProjectStatus.AWAITING_REVIEW)
        self.assertEqual(project.measurements["thickness"].value, 6)
        self.assertEqual(project.review_fingerprint, review_fingerprint(project))
        self.assertFalse(project.tasks)
        self.runtime.run(project.id)
        self.transport.assert_called_once()
        with self.assertRaisesRegex(ValueError, "stale"):
            self.runtime.approve(project.id, "obsolete")
        self.assertFalse(self.runtime.store.get(project.id).tasks)

    def test_committed_model_call_is_reused_after_intake_commit_crash(self):
        project = self.create()
        original = self.runtime.store.update

        def update(project_id, kind, *args, **kwargs):
            if kind == "drawing.interpreted":
                raise RuntimeError("simulated process boundary")
            return original(project_id, kind, *args, **kwargs)

        with (
            patch.object(self.runtime.store, "update", side_effect=update),
            self.assertRaises(RuntimeError),
        ):
            self.runtime.run(project.id)
        self.assertIsNone(self.runtime.store.get(project.id).drawing_proposal)
        with Orchestrator(self.root, interpreter=self.interpreter) as resumed:
            project = resumed.run(project.id)
        self.assertEqual(project.status, ProjectStatus.AWAITING_INPUT)
        self.transport.assert_called_once()
        calls = CallJournal(self.runtime.store).describe(project.id)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["metadata"]["model"], "test-model-snapshot")
        self.assertEqual(calls[0]["charged_output_tokens"], 800)

    def test_api_failure_is_recorded_and_calls_remain_bounded(self):
        self.transport.side_effect = ModelError("simulated transport error")
        project = self.create(budget=Budget(max_model_calls=1))
        with self.assertRaises(ModelError):
            self.runtime.run(project.id)
        project = self.runtime.run(project.id)
        self.assertEqual(project.status, ProjectStatus.BUDGET_EXHAUSTED)
        self.transport.assert_called_once()
        call = CallJournal(self.runtime.store).describe(project.id)[0]
        self.assertEqual(call["status"], "failed")
        self.assertEqual(call["charged_output_tokens"], 2000)
        self.assertEqual(call["error"], "ModelError")

    def test_output_reservations_enforce_budget_before_network(self):
        project = self.create(budget=Budget(max_model_output_tokens=1999))
        project = self.runtime.run(project.id)
        self.assertEqual(project.status, ProjectStatus.BUDGET_EXHAUSTED)
        self.transport.assert_not_called()

    def test_started_call_after_process_death_still_consumes_budget(self):
        self.transport.side_effect = KeyboardInterrupt()
        project = self.create(budget=Budget(max_model_calls=1))
        with self.assertRaises(KeyboardInterrupt):
            self.runtime.run(project.id)
        project = self.runtime.run(project.id)
        self.assertEqual(project.status, ProjectStatus.BUDGET_EXHAUSTED)
        call = CallJournal(self.runtime.store).describe(project.id)[0]
        self.assertEqual(call["status"], "started")
        self.assertEqual(call["charged_output_tokens"], 2000)

    def test_refusal_incomplete_and_invalid_json_are_never_accepted(self):
        fixtures = [
            response(proposal(), status="incomplete"),
            {
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "No"}]}],
            },
            {
                "status": "completed",
                "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "not JSON"}]}
                ],
            },
        ]
        for fixture in fixtures:
            with self.subTest(fixture=fixture):
                self.transport.side_effect = None
                self.transport.return_value = fixture
                project = self.create()
                with self.assertRaises((ModelError, ValidationError)):
                    self.runtime.run(project.id)
                self.assertIsNone(self.runtime.store.get(project.id).drawing_proposal)
                self.assertEqual(
                    CallJournal(self.runtime.store).describe(project.id)[0]["status"], "failed"
                )

    def test_unknown_evidence_is_rejected_before_it_can_be_cached(self):
        data = proposal().model_dump(mode="json")
        data["measurements"][0]["evidence"][0]["source_id"] = "invented_sheet"
        self.transport.return_value = response(
            DrawingProposal.model_validate_json(json.dumps(data))
        )
        project = self.create()
        with self.assertRaisesRegex(ValueError, "unknown source"):
            self.runtime.run(project.id)
        self.assertEqual(
            CallJournal(self.runtime.store).describe(project.id)[0]["status"], "failed"
        )

    def test_explicit_outputs_cannot_be_silently_replaced(self):
        project = self.create(outputs=["step"])
        with self.assertRaisesRegex(ValueError, "deliverables"):
            self.runtime.run(project.id)
        self.assertIsNone(self.runtime.store.get(project.id).drawing_proposal)

    def test_ambiguous_intent_uses_choice_questions(self):
        data = proposal(complete=True).model_dump(mode="json")
        data["intent_questions"] = [
            {
                "target": "purpose",
                "prompt": "What will you use this for?",
                "choices": ["engineering", "printing"],
            }
        ]
        project = self.runtime.run(
            self.create(proposal=DrawingProposal.model_validate_json(json.dumps(data))).id
        )
        self.assertEqual(project.pending_questions[0].choices, ["engineering", "printing"])
        with self.assertRaises(ValueError):
            self.runtime.answer(
                project.id, {project.pending_questions[0].id: Answer(value=6, unit="mm")}
            )
        with self.assertRaises(ValueError):
            self.runtime.choose(project.id, "purpose", "anything")
        project = self.runtime.choose(project.id, "purpose", "printing")
        self.assertEqual(project.intent.purpose, "printing")
        self.assertEqual(project.status, ProjectStatus.AWAITING_REVIEW)

    def test_floorplan_route_is_identified_and_reported_unsupported(self):
        data = proposal(complete=True).model_dump(mode="json")
        data.update(design=None, unsupported_reason="Building geometry worker is not installed")
        data["intent"].update(
            domain="real_estate",
            representation="building",
            purpose="visualization",
            outputs=["glb"],
        )
        project = self.runtime.run(
            self.create(proposal=DrawingProposal.model_validate_json(json.dumps(data))).id
        )
        self.assertEqual(project.status, ProjectStatus.UNSUPPORTED)
        self.assertEqual(project.total_attempts, 0)
        self.transport.assert_not_called()

    def test_intake_replans_after_intent_is_clarified_before_geometry(self):
        data = proposal(complete=True).model_dump(mode="json")
        data.update(
            design=None,
            unsupported_reason=None,
            intent_questions=[
                {
                    "target": "purpose",
                    "prompt": "Choose the intended use",
                    "choices": ["engineering", "printing"],
                }
            ],
        )
        project = self.runtime.run(
            self.create(proposal=DrawingProposal.model_validate_json(json.dumps(data))).id
        )
        clarified = proposal(complete=True).model_dump(mode="json")
        clarified["intent"]["purpose"] = "printing"
        self.transport.return_value = response(
            DrawingProposal.model_validate_json(json.dumps(clarified))
        )
        project = self.runtime.choose(project.id, "purpose", "printing")
        self.assertEqual(project.status, ProjectStatus.AWAITING_REVIEW)
        self.assertEqual(project.intent.purpose, "printing")
        request = json.loads(self.transport.call_args.args[0]["input"][0]["content"][0]["text"])
        self.assertEqual(request["clarified_intent"], [{"target": "purpose", "answer": "printing"}])
        self.transport.assert_called_once()

    def test_intake_cannot_override_an_intent_answer_during_replanning(self):
        data = proposal(complete=True).model_dump(mode="json")
        data.update(
            design=None,
            unsupported_reason=None,
            intent_questions=[
                {
                    "target": "purpose",
                    "prompt": "Choose the intended use",
                    "choices": ["engineering", "printing"],
                }
            ],
        )
        project = self.runtime.run(
            self.create(proposal=DrawingProposal.model_validate_json(json.dumps(data))).id
        )
        self.transport.return_value = response(proposal(complete=True))
        with self.assertRaisesRegex(ValueError, "clarified intent"):
            self.runtime.choose(project.id, "purpose", "printing")
        project = self.runtime.store.get(project.id)
        self.assertEqual(project.intent.purpose, "printing")
        self.assertIsNone(project.drawing_proposal)

    def test_repair_preserves_measurements_and_requires_a_new_review(self):
        project = self.runtime.run(self.create(proposal=proposal(complete=True)).id)
        previous = project.review_fingerprint
        data = proposal(complete=True).model_dump(mode="json")
        data["design"]["notes"] = "Corrected the construction explanation"
        self.transport.return_value = response(
            DrawingProposal.model_validate_json(json.dumps(data))
        )
        repaired = self.runtime.repair(project.id, "Review the construction explanation")
        self.assertEqual(repaired.status, ProjectStatus.AWAITING_REVIEW)
        self.assertNotEqual(repaired.review_fingerprint, previous)
        self.assertEqual(repaired.measurements, project.measurements)
        self.assertIsNone(repaired.approved_fingerprint)
        self.assertEqual(CallJournal(self.runtime.store).describe(project.id)[0]["role"], "repair")
        self.assertIn(
            "locked_measurements",
            self.transport.call_args.args[0]["input"][0]["content"][-1]["text"],
        )

    def test_repair_cannot_change_locked_dimensions(self):
        project = self.runtime.run(self.create(proposal=proposal(complete=True)).id)
        data = proposal(complete=True).model_dump(mode="json")
        data["measurements"][2]["value"] = 9
        self.transport.return_value = response(
            DrawingProposal.model_validate_json(json.dumps(data))
        )
        with self.assertRaisesRegex(ValueError, "locked"):
            self.runtime.repair(project.id, "Adjust the construction")
        self.assertEqual(self.runtime.store.get(project.id).measurements["thickness"].value, 6)

    def test_missing_credentials_has_an_actionable_error_without_charging(self):
        with patch.dict(os.environ, {}, clear=True):
            runtime = Orchestrator(self.root)
            self.addCleanup(runtime.close)
            project = runtime.create_drawing([DRAWING], "Reconstruct this")
            with self.assertRaisesRegex(ModelError, "CAD_MODEL_VISION"):
                runtime.run(project.id)
            with (
                patch.dict(os.environ, {"CAD_MODEL_VISION": "test-model"}),
                self.assertRaisesRegex(ModelError, "OPENAI_API_KEY"),
            ):
                runtime.run(project.id)
            self.assertEqual(CallJournal(runtime.store).describe(project.id), [])

    def test_schema_requires_nullable_fields_without_mutating_pydantic_schema(self):
        original = DrawingProposal.model_json_schema()
        copied = copy.deepcopy(original)
        schema = strict_schema(original)
        self.assertEqual(original, copied)
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertFalse(schema["additionalProperties"])
        region = schema["$defs"]["Evidence"]["properties"]["region"]["anyOf"][0]
        self.assertNotIn("prefixItems", region)
        self.assertEqual(region["items"], {"type": "number"})

    def test_primitive_dimensions_cannot_bypass_measurement_tracking(self):
        data = proposal().design.model_dump(mode="json")
        data["features"][0]["primitive"]["size"][0] = {"terms": [], "offset": 80}
        with self.assertRaises(ValidationError):
            Design.model_validate_json(json.dumps(data))


@unittest.skipUnless(
    importlib.util.find_spec("cadquery"),
    "install the cad extra",
)
class NativeGeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name)
        with Orchestrator(cls.root) as runtime:
            p = runtime.create_drawing(
                [DRAWING], "Reconstruct this plate", proposal=proposal(complete=True)
            )
            p = runtime.run(p.id)
            cls.before_review = p
            p = runtime.approve(p.id, review_fingerprint(p))
            cls.project = p
            if p.status != ProjectStatus.COMPLETED:
                raise AssertionError(p.model_dump_json(indent=2))
            cls.outputs = {
                a.name: runtime.store.read_blob(a) for a in p.tasks["model"].outcome.artifacts
            }
            cls.report = runtime.store.read_artifact(
                p.tasks["geometry_validation"].outcome.artifacts[0]
            )
            cls.request = {
                "action": "validate",
                "design": p.drawing_proposal.design.model_dump(mode="json"),
                "parameters": parameters(p),
                "outputs": p.intent.outputs,
            }

    def test_real_outputs_match_analytic_plate_volume_and_formats(self):
        self.assertFalse(self.before_review.tasks)
        self.assertEqual(
            set(self.outputs),
            {"model.py", "model.step", "model.stl", "model.glb", "section_xy.dxf", "report.json"},
        )
        self.assertAlmostEqual(
            self.report["volume_mm3"], 80 * 50 * 6 - 4 * math.pi * 3**2 * 6, places=5
        )
        self.assertTrue(all(c["status"] == "pass" for c in self.report["checks"]))
        self.assertIn(b"def build(parameters)", self.outputs["model.py"])
        glb_check = next(c for c in self.report["checks"] if c["name"] == "glb_bounds")
        self.assertAlmostEqual(glb_check["observed"][1][0], 0.04, places=6)
        self.assertEqual(self.report["physical_printing"], "not_tested")

    def test_resume_in_a_new_process_does_not_repeat_cad_work(self):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "cad_generate.cli",
                "--workspace",
                str(self.root),
                "--json",
                "run",
                self.project.id,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        p = json.loads(result.stdout)
        self.assertEqual(p["status"], "completed")
        self.assertEqual(p["total_attempts"], 4)

    def test_wrong_holes_with_correct_outer_bounds_fail_geometry_probes(self):
        wrong = copy.deepcopy(self.request)
        wrong["design"]["features"] = wrong["design"]["features"][:1]
        wrong["action"] = "generate"
        generated = run_worker(wrong)
        validated = run_worker(self.request, generated)
        report = json.loads(validated["report.json"])
        checks = {c["name"]: c for c in report["checks"]}
        self.assertEqual(checks["bounds_match"]["status"], "pass")
        self.assertEqual(checks["feature_probes"]["status"], "fail")

    def test_cylinder_base_and_overlapping_box_union_match_analytic_volumes(self):
        def s(key=None):
            return {"terms": [{"key": key, "factor": 1}] if key else [], "offset": 0}

        zero = [s(), s(), s()]
        cases = [
            (
                {"outer": 30, "bore": 10, "height": 12},
                [
                    {
                        "id": "outside",
                        "operation": "add",
                        "primitive": {
                            "kind": "cylinder",
                            "origin": zero,
                            "diameter": s("outer"),
                            "height": s("height"),
                        },
                    },
                    {
                        "id": "bore",
                        "operation": "cut",
                        "primitive": {
                            "kind": "cylinder",
                            "origin": zero,
                            "diameter": s("bore"),
                            "height": s("height"),
                        },
                    },
                ],
                math.pi * (15**2 - 5**2) * 12,
            ),
            (
                {"length": 60, "width": 30, "height": 40, "thickness": 4},
                [
                    {
                        "id": "foot",
                        "operation": "add",
                        "primitive": {
                            "kind": "box",
                            "origin": zero,
                            "size": [s("length"), s("width"), s("thickness")],
                        },
                    },
                    {
                        "id": "web",
                        "operation": "add",
                        "primitive": {
                            "kind": "box",
                            "origin": zero,
                            "size": [s("thickness"), s("width"), s("height")],
                        },
                    },
                ],
                30 * (60 * 4 + 40 * 4 - 4**2),
            ),
        ]
        for values, features, volume in cases:
            with self.subTest(parameters=values):
                request = {
                    "action": "generate",
                    "parameters": values,
                    "design": {"features": features},
                    "outputs": ["step", "stl"],
                }
                generated = run_worker(request)
                report = json.loads(
                    run_worker({**request, "action": "validate"}, generated)["report.json"]
                )
                self.assertTrue(all(c["status"] == "pass" for c in report["checks"]), report)
                self.assertAlmostEqual(report["volume_mm3"], volume, places=5)

    def test_measurement_correction_invalidates_approval_and_retains_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "copy"
            shutil.copytree(self.root, root)
            with Orchestrator(root) as runtime:
                approved = self.project.approved_fingerprint
                p = runtime.revise(self.project.id, "thickness", Answer(value=8, unit="mm"))
                self.assertEqual(p.status, ProjectStatus.AWAITING_REVIEW)
                self.assertNotEqual(p.review_fingerprint, approved)
                self.assertEqual(p.tasks["model"].status, "pending")
                self.assertEqual(p.tasks["inventory"].status, "succeeded")
                self.assertEqual(p.total_attempts, 4)
                for artifact in self.project.tasks["model"].outcome.artifacts:
                    self.assertTrue(runtime.store.path(artifact.path).exists())
                with self.assertRaisesRegex(ValueError, "stale"):
                    runtime.approve(p.id, approved)
                p = runtime.approve(p.id, p.review_fingerprint)
                self.assertEqual(p.status, ProjectStatus.COMPLETED)
                report = runtime.store.read_artifact(
                    p.tasks["geometry_validation"].outcome.artifacts[0]
                )
                self.assertAlmostEqual(
                    report["volume_mm3"], (80 * 50 - 4 * math.pi * 3**2) * 8, places=5
                )
                self.assertEqual(p.total_attempts, 7)

    def test_binary_artifact_tampering_is_detected(self):
        with Orchestrator(self.root) as runtime:
            artifact = next(
                a for a in self.project.tasks["model"].outcome.artifacts if a.kind == "stl"
            )
            content = runtime.store.read_blob(artifact)
            path = runtime.store.path(artifact.path)
            try:
                path.write_bytes(content[:-1])
                with self.assertRaisesRegex(ValueError, "checksum"):
                    runtime.store.verify_files(self.project)
            finally:
                path.write_bytes(content)

    def test_worker_timeout_is_bounded(self):
        with self.assertRaisesRegex(WorkerError, "time limit"):
            run_worker(self.request, self.outputs, timeout=0.001)


if __name__ == "__main__":
    unittest.main()
