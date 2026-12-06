import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PILOT_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = PILOT_DIR / "repos" / "agentic-compliance-auditor"
SCRIPTS_DIR = PILOT_DIR / "scripts"
SCRIPT = SCRIPTS_DIR / "extract_track_a.py"
OUTPUT_DIR = PILOT_DIR / "output"

sys.path.insert(0, str(SCRIPTS_DIR))
import extract_track_a as extractor

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STATUSES = {"Accepted", "Rejected", "Superseded", "Deprecated", "Proposed", "Unknown"}


def run_extractor(out_dir: Path) -> str:
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo-path",
            str(REPO_DIR),
            "--out-dir",
            str(out_dir),
            "--stars",
            "0",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def load_adg(out_dir: Path) -> dict:
    matches = sorted(out_dir.glob("*_adg_draft.json"))
    assert len(matches) == 1, matches
    return json.loads(matches[0].read_text(encoding="utf-8"))


class TrackAOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.adg = load_adg(OUTPUT_DIR)

    def test_required_top_level_keys(self):
        for key in ("metadata", "topology", "decisions", "drivers", "traceability"):
            self.assertIn(key, self.adg)
        self.assertIn("nodes", self.adg["topology"])
        self.assertIn("edges", self.adg["topology"])
        self.assertTrue(self.adg["topology"]["nodes"])

    def test_no_dangling_edges(self):
        node_ids = {n["id"] for n in self.adg["topology"]["nodes"]}
        for edge in self.adg["topology"]["edges"]:
            self.assertIn(edge["src"], node_ids)
            self.assertIn(edge["dst"], node_ids)

    def test_all_adr_files_accounted_for(self):
        expected = {str(f.relative_to(REPO_DIR)) for f in extractor.find_adr_files(REPO_DIR)}
        decisions = self.adg["decisions"]
        actual = {d["source_file"] for d in decisions}
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual), len(decisions))
        for decision in decisions:
            self.assertTrue(decision["title"].strip())
            self.assertIn(decision["status"], STATUSES)
            for field in ("git_created_date", "git_last_modified_date"):
                self.assertIsNotNone(decision[field])
                self.assertRegex(decision[field], DATE_RE)
            if decision["date_in_doc"] is not None:
                self.assertRegex(decision["date_in_doc"], DATE_RE)
            for field in ("epitome", "rationale", "consequences_or_risk", "alternatives_raw"):
                self.assertIn(field, decision)

    def test_rerun_is_deterministic(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            run_extractor(Path(first))
            run_extractor(Path(second))
            for pattern in ("*_adg_draft.json", "*_topology.mmd"):
                first_files = list(Path(first).glob(pattern))
                second_files = list(Path(second).glob(pattern))
                self.assertEqual(len(first_files), 1)
                self.assertEqual(len(second_files), 1)
                self.assertEqual(first_files[0].read_bytes(), second_files[0].read_bytes())


class ParserRegressionTests(unittest.TestCase):
    def test_multi_compose_and_nested_adr_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs" / "adr").mkdir(parents=True)
            (root / "compose.yml").write_text(
                "services:\n  db:\n    image: postgres:16\n", encoding="utf-8"
            )
            (root / "docker-compose.override.yml").write_text(
                "services:\n"
                "  db:\n"
                "    ports:\n"
                "      - '5432:5432'\n"
                "  redis:\n"
                "    image: redis:7\n",
                encoding="utf-8",
            )
            adr = root / "docs" / "adr" / "0001-example.md"
            adr.write_text(
                "# ADR 0001: Example\n\n"
                "## Status\n\nProposed (not accepted yet)\n\n"
                "## Decision\n\nUse a queue.\n\n"
                "## Consequences\n\n"
                "### Positive\n\n- decoupled\n\n"
                "### Negative\n\n- extra infra\n",
                encoding="utf-8",
            )

            compose_files = extractor.find_compose_files(root)
            self.assertEqual(len(compose_files), 2)
            nodes, _ = extractor.extract_l2_from_compose(root, compose_files)
            self.assertEqual({n["name"] for n in nodes}, {"db", "redis"})

            decision = extractor.parse_adr_markdown(root, adr, 1)
            self.assertEqual(decision["status"], "Proposed")
            self.assertIn("decoupled", decision["consequences_or_risk"])
            self.assertIn("extra infra", decision["consequences_or_risk"])

    def test_third_party_leaf_name_is_not_false_edge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, body in (
                ("core/models.py", "class M: pass\n"),
                ("app/views.py", "from django.core.asgi import get_asgi_application\n"),
            ):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                (target.parent / "__init__.py").write_text("", encoding="utf-8")
                target.write_text(body, encoding="utf-8")

            nodes, edges = extractor.extract_l3_python(root)
            self.assertEqual({n["name"] for n in nodes}, {"core", "app"})
            self.assertEqual(edges, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
