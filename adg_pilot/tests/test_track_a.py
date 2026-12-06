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
ID_RE = re.compile(r"^(l2|l3|adr):[a-z0-9_.:-]+$")
STATUSES = {"Accepted", "Rejected", "Superseded", "Deprecated", "Proposed", "Unknown"}
CANONICAL_OUTPUT = "cherryaugusta__agentic-compliance-auditor_adg_draft.json"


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
    path = out_dir / CANONICAL_OUTPUT
    if not path.is_file():
        matches = sorted(out_dir.glob("*_adg_draft.json"))
        assert len(matches) == 1, matches
        path = matches[0]
    return json.loads(path.read_text(encoding="utf-8"))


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

    def test_v1_schema_metadata(self):
        self.assertEqual(self.adg["schema_version"], "1.0")
        metadata = self.adg["metadata"]
        self.assertIn(metadata["stars_source"], {"pinned", "github_api", None})
        self.assertIs(metadata["track_b_populated"], False)
        self.assertIn("runtime_files_found", metadata)

    def test_stable_ids(self):
        nodes = self.adg["topology"]["nodes"]
        node_ids = {n["id"] for n in nodes}
        for node in nodes:
            self.assertRegex(node["id"], ID_RE)
        self.assertTrue({"l2:db", "l2:redis", "l2:backend", "l2:celery-worker", "l2:frontend"} <= node_ids)
        self.assertFalse(any(re.match(r"^L[23]-N\d+$", nid) for nid in node_ids))
        for edge in self.adg["topology"]["edges"]:
            self.assertRegex(edge["src"], ID_RE)
            self.assertRegex(edge["dst"], ID_RE)

    def test_no_dangling_edges(self):
        node_ids = {n["id"] for n in self.adg["topology"]["nodes"]}
        for edge in self.adg["topology"]["edges"]:
            self.assertIn(edge["src"], node_ids)
            self.assertIn(edge["dst"], node_ids)

    def test_l3_parent_ids(self):
        nodes = self.adg["topology"]["nodes"]
        l2_ids = {n["id"] for n in nodes if n["level"] == "L2"}
        l3_nodes = [n for n in nodes if n["level"] == "L3"]
        self.assertTrue(l3_nodes)
        for node in l3_nodes:
            self.assertIsNotNone(node.get("parent_id"))
            self.assertIn(node["parent_id"], l2_ids)
        self.assertEqual(
            next(n["parent_id"] for n in l3_nodes if n["id"] == "l3:documents"), "l2:backend"
        )

    def test_l2_runtime_edges_and_roles(self):
        nodes = {n["id"]: n for n in self.adg["topology"]["nodes"]}
        l2_edges = [e for e in self.adg["topology"]["edges"] if e["level"] == "L2"]
        protocols = {e["protocol"] for e in l2_edges}
        self.assertTrue({"settings-databases", "settings-celery-broker", "env-api-origin"} <= protocols)
        for edge in l2_edges:
            self.assertIn(edge["pattern"], {"rw", "async", "sync"})
            self.assertIn(edge["src"], nodes)
            self.assertIn(edge["dst"], nodes)
        self.assertIn("PubSub", nodes["l2:redis"]["roles"])
        for node in nodes.values():
            self.assertIsInstance(node["roles"], list)
            if node["level"] == "L2":
                self.assertTrue(node["roles"])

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
            self.assertIn(decision["date_source"], {"doc", "git", None})
            if decision["date_source"] == "doc":
                self.assertIsNotNone(decision["date_in_doc"])
            for field in (
                "epitome",
                "rationale",
                "consequences_or_risk",
                "consequences_positive",
                "consequences_negative",
                "alternatives_raw",
            ):
                self.assertIn(field, decision)
            if "Positive" in decision["raw_sections"]:
                self.assertTrue(decision["consequences_positive"])
                self.assertTrue(decision["consequences_negative"])

    def test_rerun_is_deterministic(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            run_extractor(Path(first))
            run_extractor(Path(second))
            for suffix in ("_adg_draft.json", "_topology.mmd"):
                first_file = Path(first) / CANONICAL_OUTPUT.replace("_adg_draft.json", suffix)
                second_file = Path(second) / CANONICAL_OUTPUT.replace("_adg_draft.json", suffix)
                self.assertTrue(first_file.is_file())
                self.assertTrue(second_file.is_file())
                self.assertEqual(first_file.read_bytes(), second_file.read_bytes())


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
            self.assertEqual({n["id"] for n in nodes}, {"l2:db", "l2:redis"})

            decision = extractor.parse_adr_markdown(root, adr, 1)
            self.assertEqual(decision["status"], "Proposed")
            self.assertIn("decoupled", decision["consequences_or_risk"])
            self.assertIn("extra infra", decision["consequences_or_risk"])
            self.assertIn("decoupled", decision["consequences_positive"])
            self.assertIn("extra infra", decision["consequences_negative"])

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
            self.assertEqual({n["id"] for n in nodes}, {"l3:core", "l3:app"})
            self.assertEqual(edges, [])

    def test_runtime_discovery_from_manifests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Makefile").write_text(
                "runserver:\n\tcd backend && python manage.py runserver\n\n"
                "worker:\n\tcd backend && celery -A config worker -l info\n",
                encoding="utf-8",
            )
            (root / "package.json").write_text(
                json.dumps({"scripts": {"frontend:dev": "npm --prefix frontend run dev"}}),
                encoding="utf-8",
            )
            (root / "settings").mkdir()
            (root / "settings" / "base.py").write_text(
                "DATABASES = {}\n"
                "CELERY_BROKER_URL = 'redis://redis:6379/0'\n"
                "CHANNEL_LAYERS = {}\n"
                "ASGI_APPLICATION = 'config.asgi.application'\n",
                encoding="utf-8",
            )
            (root / ".env.example").write_text(
                "BACKEND_PORT=8000\nFRONTEND_PORT=5173\n"
                "CORS_ALLOWED_ORIGINS=http://localhost:5173\n",
                encoding="utf-8",
            )
            compose_nodes = [
                {
                    "id": "l2:db",
                    "level": "L2",
                    "kind": "Datastore",
                    "roles": ["Datastore"],
                    "name": "db",
                    "responsibility": "",
                    "ports": [],
                    "source_file": "compose.yml",
                    "choice_tag": None,
                },
                {
                    "id": "l2:redis",
                    "level": "L2",
                    "kind": "Queue",
                    "roles": ["Queue"],
                    "name": "redis",
                    "responsibility": "",
                    "ports": [],
                    "source_file": "compose.yml",
                    "choice_tag": None,
                },
            ]

            nodes, edges, parent = extractor.discover_runtime_l2(root, compose_nodes)
            self.assertEqual({n["id"] for n in nodes}, {"l2:backend", "l2:celery-worker", "l2:frontend"})
            self.assertEqual(parent, "l2:backend")
            protocols = {e["protocol"] for e in edges}
            self.assertTrue({"settings-databases", "settings-celery-broker", "env-api-origin"} <= protocols)
            redis_node = next(n for n in compose_nodes if n["id"] == "l2:redis")
            self.assertEqual(redis_node["roles"], ["Queue", "PubSub"])


    def test_duplicate_module_names_are_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for parent in ("a", "b"):
                pkg = root / parent / "core"
                pkg.mkdir(parents=True)
                (pkg / "__init__.py").write_text("", encoding="utf-8")
                (pkg / "models.py").write_text("class M: pass\n", encoding="utf-8")

            first = extractor.discover_python_modules(root)
            second = extractor.discover_python_modules(root)
            self.assertEqual(first, second)
            self.assertTrue({"core", "b.core"} <= set(first))

    def test_adr_table_status_and_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adr = root / "0001-example.md"
            adr.write_text(
                "# ADR 001: Example\n\n"
                "| Status | Proposed |\n"
                "| ------ | -------- |\n"
                "| Date   | 2026-01-02 |\n\n"
                "## Decision\n\nUse it.\n",
                encoding="utf-8",
            )

            decision = extractor.parse_adr_markdown(root, adr, 1)
            self.assertEqual(decision["status"], "Proposed")
            self.assertEqual(decision["date_in_doc"], "2026-01-02")

    def test_compose_variant_selection_skips_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docker-compose.yml").write_text(
                "services:\n  backend:\n    image: python:3.12\n  db:\n    image: postgres:16\n",
                encoding="utf-8",
            )
            (root / "docker-compose.dev.yml").write_text(
                "services:\n  dev-tool:\n    image: busybox\n", encoding="utf-8"
            )
            (root / "deploy").mkdir()
            (root / "deploy" / "docker-compose.yml").write_text(
                "services:\n  deploy-only:\n    image: busybox\n", encoding="utf-8"
            )

            files = extractor.find_compose_files(root)
            self.assertEqual(len(files), 3)
            self.assertEqual(
                [p.name for p in extractor.select_compose_files(root, files)],
                ["docker-compose.yml"],
            )
            nodes, _ = extractor.extract_l2_from_compose(root, files)
            self.assertEqual({n["name"] for n in nodes}, {"backend", "db"})

    def test_runtime_reuses_compose_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "settings").mkdir()
            (root / "settings" / "base.py").write_text(
                "DATABASES = {}\nCELERY_BROKER_URL = 'redis://redis:6379/0'\nCHANNEL_LAYERS = {}\n",
                encoding="utf-8",
            )
            compose_nodes = [
                {
                    "id": "l2:backend", "level": "L2", "kind": "Service",
                    "roles": ["Service"], "name": "backend", "responsibility": "image=python:3.12",
                    "ports": [], "source_file": "compose.yml", "choice_tag": None,
                },
                {
                    "id": "l2:db", "level": "L2", "kind": "Datastore",
                    "roles": ["Datastore"], "name": "db", "responsibility": "",
                    "ports": [], "source_file": "compose.yml", "choice_tag": None,
                },
                {
                    "id": "l2:redis", "level": "L2", "kind": "Queue",
                    "roles": ["Queue"], "name": "redis", "responsibility": "",
                    "ports": [], "source_file": "compose.yml", "choice_tag": None,
                },
            ]

            new_nodes, _, parent = extractor.discover_runtime_l2(root, compose_nodes)
            self.assertEqual({n["id"] for n in new_nodes}, {"l2:celery-worker"})
            backend = next(n for n in compose_nodes if n["id"] == "l2:backend")
            self.assertEqual(backend["roles"], ["Service", "Runtime", "Backend"])
            self.assertIn("settings/base.py", backend["source_file"])
            self.assertEqual(parent, "l2:backend")

    def test_fastapi_runtime_and_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "api" / "routes").mkdir(parents=True)
            (root / "src" / "main.py").write_text(
                "from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8"
            )
            for init_file in (root / "src" / "api" / "__init__.py", root / "src" / "api" / "routes" / "__init__.py"):
                init_file.write_text("", encoding="utf-8")
            (root / "src" / "api" / "app.py").write_text("app = object()\n", encoding="utf-8")
            (root / "src" / "api" / "routes" / "routes.py").write_text("router = object()\n", encoding="utf-8")
            compose_nodes = [
                {
                    "id": "l2:app", "level": "L2", "kind": "Service",
                    "roles": ["Service"], "name": "app", "responsibility": "",
                    "ports": [], "source_file": "compose.yml", "choice_tag": None,
                }
            ]

            new_nodes, _, parent = extractor.discover_runtime_l2(root, compose_nodes)
            self.assertEqual(new_nodes, [])
            self.assertEqual(parent, "l2:app")
            app_node = compose_nodes[0]
            self.assertEqual(app_node["roles"], ["Service", "Runtime", "Backend"])
            self.assertIn("src/main.py", app_node["source_file"])

            nodes, _ = extractor.extract_l3_python(root, parent)
            self.assertEqual({n["name"] for n in nodes}, {"api"})
            self.assertTrue(all(n["parent_id"] == "l2:app" for n in nodes))


    def test_python_nested_subpackages_roll_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in (
                "src/app/__init__.py",
                "src/app/apps.py",
                "src/app/services/__init__.py",
                "src/app/services/impl.py",
                "src/lib/__init__.py",
                "src/lib/helper.py",
            ):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("", encoding="utf-8")
            (root / "src/app/services/impl.py").write_text(
                "from lib.helper import thing\n", encoding="utf-8"
            )

            modules = extractor.discover_python_modules(root)
            self.assertEqual(set(modules), {"app", "lib"})
            nodes, edges = extractor.extract_l3_python(root)
            self.assertEqual({n["name"] for n in nodes}, {"app", "lib"})
            self.assertTrue(
                any(
                    e["src"] == "l3:app" and e["dst"] == "l3:lib" and e["protocol"] == "python-import"
                    for e in edges
                )
            )

    def test_java_maven_modules_and_imports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pom.xml").write_text(
                "<project><modules>"
                "<module>core</module><module>service</module><module>web</module>"
                "</modules></project>",
                encoding="utf-8",
            )
            for name, body in (
                (
                    "core/src/main/java/com/example/core/Model.java",
                    "package com.example.core;\npublic class Model {}\n",
                ),
                (
                    "service/src/main/java/com/example/service/Service.java",
                    "package com.example.service;\n"
                    "import com.example.core.Model;\n"
                    "public class Service {}\n",
                ),
                (
                    "web/src/main/java/com/example/web/Web.java",
                    "package com.example.web;\n"
                    "import com.example.service.Service;\n"
                    "import static com.example.core.Model.of;\n"
                    "import java.util.List;\n"
                    "public class Web {}\n",
                ),
            ):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")

            modules = extractor.discover_java_modules(root)
            self.assertEqual(
                {path.relative_to(root).as_posix() for path in modules},
                {"core", "service", "web"},
            )
            nodes, edges = extractor.extract_l3_java(root, parent_id="l2:backend")
            self.assertEqual({n["name"] for n in nodes}, {"core", "service", "web"})
            self.assertTrue(all(n["parent_id"] == "l2:backend" for n in nodes))
            self.assertEqual(
                {(e["src"], e["dst"], e["protocol"], e["pattern"], e["import_count"]) for e in edges},
                {
                    ("l3:service", "l3:core", "java-import", "sync", 1),
                    ("l3:web", "l3:service", "java-import", "sync", 1),
                    ("l3:web", "l3:core", "java-import", "sync", 1),
                },
            )
            self.assertEqual(extractor.extract_l3_java(root, parent_id="l2:backend"), (nodes, edges))

    def test_java_gradle_settings_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "settings.gradle.kts").write_text(
                'include(":lib", ":services:api")\n', encoding="utf-8"
            )
            for name, body in (
                (
                    "lib/src/main/java/org/acme/lib/Util.java",
                    "package org.acme.lib;\npublic class Util {}\n",
                ),
                (
                    "services/api/src/main/java/org/acme/api/Api.java",
                    "package org.acme.api;\n"
                    "import org.acme.lib.Util;\n"
                    "public class Api {}\n",
                ),
            ):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")

            nodes, edges = extractor.extract_l3_java(root)
            self.assertEqual({n["name"] for n in nodes}, {"lib", "services/api"})
            self.assertEqual(
                {(e["src"], e["dst"], e["protocol"]) for e in edges},
                {("l3:services-api", "l3:lib", "java-import")},
            )

    def test_typescript_workspace_modules_and_edges(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"name": "root", "workspaces": ["packages/*"]}), encoding="utf-8"
            )
            for name, body in (
                ("packages/core/package.json", json.dumps({"name": "@x/core"})),
                ("packages/core/src/index.ts", "import { helper } from '@x/shared';\nimport './local';\n"),
                ("packages/core/src/local.ts", "export const value = 1;\n"),
                ("packages/shared/package.json", json.dumps({"name": "@x/shared"})),
                ("packages/shared/src/helper.ts", "export const helper = 1;\n"),
                ("packages/shared/src/nested/deep.ts", "const core = require('@x/core');\n"),
            ):
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")

            modules = extractor.discover_ts_modules(root)
            self.assertEqual(set(modules), {"packages/core", "packages/shared"})
            nodes, edges = extractor.extract_l3_typescript(root)
            self.assertEqual({n["name"] for n in nodes}, {"packages/core", "packages/shared"})
            self.assertTrue(
                any(
                    e["src"] == "l3:packages-core"
                    and e["dst"] == "l3:packages-shared"
                    and e["protocol"] == "ts-import"
                    and e["pattern"] == "sync"
                    for e in edges
                )
            )
            self.assertFalse(any(e["src"] == e["dst"] for e in edges))
            self.assertEqual(extractor.extract_l3_typescript(root), (nodes, edges))

    def test_typescript_groups_large_plugin_buckets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "package.json").write_text(
                json.dumps({"name": "root", "workspaces": ["packages/plugins/*"]}), encoding="utf-8"
            )
            for index in range(45):
                pkg = root / f"packages/plugins/p{index:02d}"
                pkg.mkdir(parents=True)
                (pkg / "package.json").write_text(
                    json.dumps({"name": f"@p/p{index:02d}"}), encoding="utf-8"
                )
                (pkg / "index.ts").write_text("export const value = 1;\n", encoding="utf-8")

            modules = extractor.discover_ts_modules(root)
            self.assertEqual(set(modules), {"packages/plugins"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
