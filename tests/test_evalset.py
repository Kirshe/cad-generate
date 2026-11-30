import contextlib
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET

from cad_generate.evalmodels import PARTS
from cad_generate.evalset import ROOT, export_inputs, fetch, load_cases, safe_path


class EvaluationSetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = load_cases(ROOT)

    def test_frozen_size_and_family_splits(self):
        self.assertEqual(len(self.cases), 50)
        self.assertEqual(len({case["id"] for case in self.cases}), 50)
        self.assertEqual(sum(case["split"] == "dev" for case in self.cases), 12)
        families = {}
        for case in self.cases:
            self.assertRegex(case["id"], r"^c-[0-9a-f]{12}$")
            families.setdefault(case["family"], set()).add(case["split"])
        self.assertTrue(all(len(splits) == 1 for splits in families.values()))
        public = [case for case in self.cases if case["track"] == "public_reconstruction"]
        self.assertEqual(len(public), 30)
        self.assertTrue(all(case["split"] == "test" and case["provenance"]["upstream_geometry"] == "Zero-To-CAD-1m" for case in public))

    def test_callouts_really_omit_or_contradict_the_gold_parameter(self):
        for case in self.cases:
            if case["track"] != "controlled":
                continue
            with self.subTest(case=case["source_case_id"]):
                part = PARTS[case["family"]]
                critical = part["critical"]
                svg = ET.parse(safe_path(ROOT, case["inputs"]["drawing_svg"]["path"]))
                callouts = [node for node in svg.iter() if node.get("data-parameter")]
                observed = [float(node.attrib["data-value"]) for node in callouts if node.attrib["data-parameter"] == critical]
                gold = json.loads(safe_path(ROOT, case["reference"]["expectations"]["path"]).read_text())
                if case["condition"] == "missing_critical":
                    self.assertEqual(observed, [])
                    self.assertEqual(gold["initial_action"], "ask_clarification")
                    self.assertEqual(gold["required_questions"], [{"parameter": critical, "reason": "missing"}])
                elif case["condition"] == "conflicting_dimension":
                    self.assertEqual(set(observed), {part["parameters"][critical], part["parameters"][critical] + 2})
                    self.assertEqual(gold["required_questions"], [{"parameter": critical, "reason": "conflicting"}])
                else:
                    self.assertEqual(observed, [part["parameters"][critical]])
                    self.assertEqual(gold["initial_action"], "model")
                    self.assertEqual(gold["required_questions"], [])
                self.assertEqual(set(gold["oracle_answers"]), {critical} if gold["required_questions"] else set())

    def test_agent_bundle_excludes_gold_and_rejects_reused_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "inputs"
            with contextlib.redirect_stdout(io.StringIO()):
                export_inputs(ROOT, output, split="dev")
            rows = [json.loads(line) for line in (output / "inputs.jsonl").read_text().splitlines()]
            self.assertEqual(len(rows), 12)
            self.assertTrue(all(set(row) == {"id", "prompt", "drawing"} for row in rows))
            files = sorted(str(path.relative_to(output)) for path in output.rglob("*") if path.is_file())
            self.assertEqual(len(files), 13)
            self.assertTrue(all(name == "inputs.jsonl" or re.fullmatch(r"c-[0-9a-f]{12}/drawing\.png", name) for name in files))
            with self.assertRaises(FileExistsError):
                export_inputs(ROOT, output, split="dev")

    def test_archive_checksum_is_required_before_extraction(self):
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "wrong.zip"
            archive.write_bytes(b"not the pinned public dataset")
            with self.assertRaisesRegex(ValueError, "checksum"):
                fetch(ROOT, archive)

    def test_paths_cannot_escape_dataset_including_through_symlinks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "dataset"
            root.mkdir()
            (root / "outside").symlink_to(Path(temporary), target_is_directory=True)
            for relative in ("../secret", "/tmp/secret", "outside/secret"):
                with self.subTest(relative=relative), self.assertRaises(ValueError):
                    safe_path(root, relative)


if __name__ == "__main__":
    unittest.main()
