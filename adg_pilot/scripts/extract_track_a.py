#!/usr/bin/env python3
"""
Track A Deterministic Architecture Extractor (ADG JSON Schema v1.0)
------------------------------------------------------------------
Extracts a canonical Architecture Decision Graph (ADG) from a local git repo
WITHOUT using an LLM:
  1. Metadata: repo name, commit SHA, branch, primary language, GitHub stars.
  2. C4 L2 Topology: services, datastores, queues, gateways, and edges from
     docker-compose*.yml plus deterministic runtime discovery from Makefile /
     Procfile / package.json / Python settings / .env.example.
  3. C4 L3 Topology (Python): internal app/module nodes, static import edges
     via Python's built-in AST, and async Celery task signals.
  4. Decisions (ADRs): all Markdown ADRs (Accepted, Rejected, Superseded,
     Proposed) with in-doc dates, git log dates, raw sections, and draft
     Kruchten fields (including rejection_reason for negative testing).
  5. Outputs:
     - <out_dir>/<repo>_adg_draft.json  (canonical compartmental graph JSON)
     - <out_dir>/<repo>_topology.mmd    (Mermaid visual graph for inspection)
     - Validation report printed to stdout.
"""

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(1)


# ---------------------------------------------------------------------------
# Helpers: Git & GitHub Metadata
# ---------------------------------------------------------------------------

def run_git(repo_path: Path, args: list[str]) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_path)] + args,
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()
    except Exception:
        return ""


def fetch_github_stars(owner_repo: str) -> int | None:
    if not owner_repo or "/" not in owner_repo:
        return None
    url = f"https://api.github.com/repos/{owner_repo}"
    req = urllib.request.Request(url, headers={"User-Agent": "adg-track-a-extractor"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("stargazers_count")
    except Exception:
        return None


def infer_owner_repo(repo_path: Path) -> str:
    remote = run_git(repo_path, ["config", "--get", "remote.origin.url"])
    m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", remote)
    return m.group(1) if m else repo_path.name


def get_file_git_dates(repo_path: Path, rel_path: str) -> tuple[str | None, str | None]:
    """Returns (first_commit_date, last_modified_date) in YYYY-MM-DD."""
    out = run_git(repo_path, ["log", "--follow", "--format=%cs", "--", rel_path])
    dates = [line.strip() for line in out.splitlines() if line.strip()]
    if not dates:
        return None, None
    return dates[-1], dates[0]


def build_git_date_map(repo_path: Path, rel_paths: list[str]) -> dict[str, tuple[str | None, str | None]]:
    unique_paths = sorted(set(rel_paths))
    if not unique_paths:
        return {}
    out = run_git(repo_path, ["log", "--format=%cs", "--name-only", "--"] + unique_paths)
    by_path: dict[str, list[str]] = defaultdict(list)
    current_date = None
    for line in out.splitlines():
        value = line.strip()
        if not value:
            continue
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            current_date = value
        elif current_date and value in unique_paths:
            by_path[value].append(current_date)
    return {path: (dates[-1], dates[0]) for path, dates in by_path.items()}


# ---------------------------------------------------------------------------
# Layer 1: Universal C4 L2 Extraction (Docker Compose)
# ---------------------------------------------------------------------------

COMPOSE_BASE_NAMES = {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"}
COMPOSE_OVERRIDE_RE = re.compile(r"^(docker-)?compose\.override\.ya?ml$", re.I)


def find_compose_files(repo_path: Path) -> list[Path]:
    candidates = []
    for p in repo_path.rglob("*"):
        if ".git" in p.parts or "node_modules" in p.parts:
            continue
        if p.is_file() and re.match(r"^(docker-)?compose.*\.ya?ml$", p.name, re.I):
            candidates.append(p)
    # Prefer shortest path (root compose file first)
    return sorted(candidates, key=lambda x: (len(x.parts), x.name))


def select_compose_files(repo_path: Path, candidates: list[Path]) -> list[Path]:
    """Use one primary compose base plus genuine overrides, not every profile variant."""
    if not candidates:
        return []

    def depth(path: Path) -> int:
        return len(path.relative_to(repo_path).parts)

    min_depth = min(depth(p) for p in candidates)
    group = [p for p in candidates if depth(p) == min_depth]
    bases = [p for p in group if p.name.lower() in COMPOSE_BASE_NAMES]
    if bases:
        base = sorted(bases, key=lambda p: (p.name.lower() != "docker-compose.yml", p.name.lower()))[0]
    else:
        base = sorted(group, key=lambda p: p.name)[0]

    selected = [base]
    for path in sorted(group):
        if path != base and COMPOSE_OVERRIDE_RE.match(path.name):
            selected.append(path)
    return sorted(selected, key=lambda p: (len(p.parts), p.name))


def classify_container_kind(name: str, image: str) -> str:
    text = f"{name} {image}".lower()
    if any(k in text for k in ["postgres", "pgvector", "mysql", "mariadb", "mongo", "sqlite", "chroma", "qdrant", "milvus", "elastic", "opensearch", "minio", "db"]):
        return "Datastore"
    if any(k in text for k in ["redis", "rabbit", "kafka", "nats", "broker", "mq", "valkey"]):
        return "Queue"
    if any(k in text for k in ["nginx", "caddy", "traefik", "envoy", "haproxy", "gateway", "proxy"]):
        return "Gateway"
    return "Service"


def stable_id(level: str, name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    return f"{level}:{slug or 'unnamed'}"


def unique_stable_id(level: str, name: str, used: set[str]) -> str:
    base = stable_id(level, name)
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


def read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def extract_l2_from_compose(repo_path: Path, compose_files: list[Path]):
    nodes = []
    edges = []
    node_id_by_service = {}

    if not compose_files:
        return nodes, edges

    compose_files = select_compose_files(repo_path, compose_files)
    # Merge the primary base file plus genuine override files only.
    services = {}
    rel_sources = []
    for compose_file in compose_files:
        rel_src = str(compose_file.relative_to(repo_path))
        try:
            data = yaml.safe_load(compose_file.read_text(encoding="utf-8")) or {}
        except Exception as e:
            print(f"WARN: Failed parsing {rel_src}: {e}", file=sys.stderr)
            continue
        file_services = data.get("services") or {}
        if not isinstance(file_services, dict):
            continue
        for svc_name, svc_cfg in file_services.items():
            if isinstance(services.get(svc_name), dict) and isinstance(svc_cfg, dict):
                services[svc_name] = {**services[svc_name], **svc_cfg}
            else:
                services[svc_name] = svc_cfg
        rel_sources.append(rel_src)

    if not rel_sources:
        return nodes, edges

    rel_src = ", ".join(rel_sources)
    used_ids: set[str] = set()
    for svc_name, svc_cfg in services.items():
        svc_cfg = svc_cfg if isinstance(svc_cfg, dict) else {}
        image = str(svc_cfg.get("image") or "")
        build = svc_cfg.get("build")
        ports = svc_cfg.get("ports") or []
        command = svc_cfg.get("command")
        nid = unique_stable_id("l2", svc_name, used_ids)
        node_id_by_service[svc_name] = nid

        kind = classify_container_kind(svc_name, image)
        resp_parts = []
        if image:
            resp_parts.append(f"image={image}")
        if build:
            resp_parts.append(f"build={build if isinstance(build, str) else build.get('context', '.')}")
        if command:
            cmd_str = " ".join(command) if isinstance(command, list) else str(command)
            resp_parts.append(f"cmd={cmd_str[:80]}")

        nodes.append({
            "id": nid,
            "level": "L2",
            "kind": kind,
            "roles": [kind],
            "name": svc_name,
            "responsibility": "; ".join(resp_parts) or "Containerized service",
            "ports": [str(p) for p in ports],
            "source_file": rel_src,
            "choice_tag": None,
        })

    # Extract edges from depends_on + environment service references
    seen_edges = set()
    all_svc_names = set(services.keys())

    for svc_name, svc_cfg in services.items():
        svc_cfg = svc_cfg if isinstance(svc_cfg, dict) else {}
        src_id = node_id_by_service[svc_name]

        # 1. Explicit depends_on (handles both list and dict syntax)
        deps = svc_cfg.get("depends_on") or []
        dep_names = list(deps.keys()) if isinstance(deps, dict) else list(deps)
        for target in dep_names:
            if target in node_id_by_service and (src_id, node_id_by_service[target]) not in seen_edges:
                target_kind = next(n["kind"] for n in nodes if n["id"] == node_id_by_service[target])
                pattern = "rw" if target_kind == "Datastore" else ("async" if target_kind == "Queue" else "sync")
                edges.append({
                    "src": src_id,
                    "dst": node_id_by_service[target],
                    "level": "L2",
                    "pattern": pattern,
                    "protocol": "compose-depends_on",
                    "source_file": rel_src,
                    "decision_ids": [],
                    "choice_tag": None,
                })
                seen_edges.add((src_id, node_id_by_service[target]))

        # 2. Implicit references in environment variables (e.g., REDIS_URL=redis://redis:6379)
        env = svc_cfg.get("environment") or {}
        env_text = json.dumps(env)
        for target in sorted(all_svc_names):
            if target == svc_name:
                continue
            if re.search(rf"(://|@|\b){re.escape(target)}(:|/|\b)", env_text):
                dst_id = node_id_by_service[target]
                if (src_id, dst_id) not in seen_edges:
                    target_kind = next(n["kind"] for n in nodes if n["id"] == dst_id)
                    pattern = "rw" if target_kind == "Datastore" else ("async" if target_kind == "Queue" else "sync")
                    edges.append({
                        "src": src_id,
                        "dst": dst_id,
                        "level": "L2",
                        "pattern": pattern,
                        "protocol": "env-service-ref",
                        "source_file": rel_src,
                        "decision_ids": [],
                        "choice_tag": None,
                    })
                    seen_edges.add((src_id, dst_id))

    return nodes, edges


def classify_runtime_command(command: str) -> str | None:
    text = command.lower()
    if re.search(r"\bcelery\b.*\bworker\b|\bworker\b.*\bcelery\b", text):
        return "celery-worker"
    if re.search(r"manage\.py\s+runserver|\bgunicorn\b|\buvicorn\b|\bdaphne\b|flask\s+run", text):
        return "backend"
    if re.search(r"\bnpm\s+(?:--prefix\s+\S+\s+)?run\s+(?:dev|start|serve)\b|\bvite\b|\bnext\s+dev\b|react-scripts\s+start", text):
        if not re.search(r"\b(build|test|lint)\b", text):
            return "frontend"
    return None


def find_settings_files(repo_path: Path) -> list[Path]:
    files = []
    for path in repo_path.rglob("*.py"):
        if any(part in IGNORE_DIRS for part in path.parts):
            continue
        if path.name == "__init__.py":
            continue
        if path.name == "settings.py" or "settings" in path.parts:
            files.append(path)
    return sorted(files)


def find_fastapi_entrypoints(repo_path: Path) -> list[Path]:
    files = []
    for path in repo_path.rglob("*.py"):
        if any(part in IGNORE_DIRS for part in path.parts):
            continue
        if path.name not in {"main.py", "app.py"}:
            continue
        if "FastAPI(" in read_text_safe(path):
            files.append(path)
    return sorted(files)


ROLE_MATCH_NAMES = {
    "backend": {"backend", "app", "api", "web", "server"},
    "celery-worker": {"celery-worker", "celery", "worker"},
    "frontend": {"frontend", "web-frontend", "ui", "client"},
}


def find_compose_node_for_role(role: str, compose_nodes: list[dict]) -> dict | None:
    target_id = stable_id("l2", role)
    for node in compose_nodes:
        if node["id"] == target_id:
            return node
    names = ROLE_MATCH_NAMES.get(role, {role})
    for node in compose_nodes:
        slug = re.sub(r"[^a-z0-9]+", "-", node["name"].lower()).strip("-")
        if slug in names or any(token in names for token in slug.split("-")):
            return node
    return None


def discover_runtime_l2(repo_path: Path, compose_nodes: list[dict]):
    evidence: dict[str, list[tuple[str, str]]] = defaultdict(list)
    env_values: dict[str, str] = {}
    settings_paths = find_settings_files(repo_path)
    settings_text = "\n".join(read_text_safe(p) for p in settings_paths)
    settings_rel = str(settings_paths[0].relative_to(repo_path)) if settings_paths else "Python settings"

    makefile = repo_path / "Makefile"
    if makefile.is_file():
        for line in read_text_safe(makefile).splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.endswith(":"):
                continue
            role = classify_runtime_command(stripped)
            if role:
                evidence[role].append(("Makefile", stripped[:120]))

    procfile = repo_path / "Procfile"
    if procfile.is_file():
        for line in read_text_safe(procfile).splitlines():
            if ":" not in line:
                continue
            command = line.split(":", 1)[1].strip()
            role = classify_runtime_command(command)
            if role:
                evidence[role].append(("Procfile", command[:120]))

    for package_json in (repo_path / "package.json", repo_path / "frontend" / "package.json"):
        if not package_json.is_file():
            continue
        try:
            scripts = json.loads(read_text_safe(package_json)).get("scripts") or {}
        except (ValueError, AttributeError):
            continue
        rel_pkg = str(package_json.relative_to(repo_path))
        for name, command in sorted(scripts.items()):
            role = classify_runtime_command(f"{name} {command}")
            if role:
                evidence[role].append((rel_pkg, f"{name} = {command}"[:120]))

    for env_name in (".env.example", ".env"):
        env_path = repo_path / env_name
        if env_path.is_file():
            for line in read_text_safe(env_path).splitlines():
                match = re.match(r"^([A-Z][A-Z0-9_]*)\s*=\s*(.*)$", line.strip())
                if match:
                    env_values.setdefault(match.group(1), match.group(2).strip())

    fastapi_entries = find_fastapi_entrypoints(repo_path)
    has_fastapi = bool(fastapi_entries)

    has_django = bool(re.search(r"\bINSTALLED_APPS\b|\bDATABASES\b", settings_text))
    has_celery = bool(re.search(r"\bCELERY_BROKER_URL\b|\bCELERY_RESULT_BACKEND\b", settings_text))
    has_channels = bool(re.search(r"\bCHANNEL_LAYERS\b", settings_text))
    has_asgi = bool(re.search(r"\bASGI_APPLICATION\b", settings_text))

    if has_django or has_asgi:
        evidence["backend"].append((settings_rel, "Django/ASGI settings present"))
    if has_fastapi:
        fastapi_rel = str(fastapi_entries[0].relative_to(repo_path))
        evidence["backend"].append((fastapi_rel, "FastAPI entrypoint present"))
    if has_celery:
        evidence["celery-worker"].append((settings_rel, "Celery broker settings present"))

    ports = {"backend": "BACKEND_PORT", "frontend": "FRONTEND_PORT"}
    role_roles = {
        "backend": ["Runtime", "Backend"],
        "celery-worker": ["Runtime", "Worker"],
        "frontend": ["Runtime", "Frontend"],
    }
    used_ids = {n["id"] for n in compose_nodes}
    runtime_nodes = []
    node_by_role = {}
    for role in sorted(evidence):
        if role not in role_roles:
            continue
        sources = sorted({src for src, _ in evidence[role]})
        details = evidence[role]
        evidence_text = f"Runtime process detected from {sources[0]}: {details[0][1]}"
        role_ports = [env_values[ports[role]]] if ports.get(role) and env_values.get(ports[role]) else []

        existing = find_compose_node_for_role(role, compose_nodes)
        if existing is not None:
            for extra_role in role_roles[role]:
                if extra_role not in existing["roles"]:
                    existing["roles"].append(extra_role)
            merged_sources = existing["source_file"].split(", ") + sources
            existing["source_file"] = ", ".join(dict.fromkeys(s for s in merged_sources if s))
            if evidence_text not in existing["responsibility"]:
                existing["responsibility"] += "; " + evidence_text
            for port in role_ports:
                if port not in existing["ports"]:
                    existing["ports"].append(port)
            node_by_role[role] = existing
            continue

        nid = unique_stable_id("l2", role, used_ids)
        node = {
            "id": nid,
            "level": "L2",
            "kind": "Service",
            "roles": list(role_roles[role]),
            "name": role,
            "responsibility": evidence_text,
            "ports": role_ports,
            "source_file": ", ".join(sources),
            "choice_tag": None,
        }
        runtime_nodes.append(node)
        node_by_role[role] = node

    all_l2 = list(compose_nodes) + runtime_nodes
    datastore_nodes = [n for n in all_l2 if n["kind"] == "Datastore"]
    queue_nodes = [n for n in all_l2 if n["kind"] == "Queue"]

    if has_celery and has_channels:
        for node in queue_nodes:
            if "Queue" in node["roles"] and "PubSub" not in node["roles"]:
                node["roles"].append("PubSub")

    edges = []
    seen_edges = set()

    def add_edge(src: str, dst: str, pattern: str, protocol: str, source_file: str):
        key = (src, dst, protocol)
        if key in seen_edges:
            return
        seen_edges.add(key)
        edges.append({
            "src": src,
            "dst": dst,
            "level": "L2",
            "pattern": pattern,
            "protocol": protocol,
            "source_file": source_file,
            "decision_ids": [],
            "choice_tag": None,
        })

    backend_id = node_by_role.get("backend", {}).get("id")
    worker_id = node_by_role.get("celery-worker", {}).get("id")
    frontend_id = node_by_role.get("frontend", {}).get("id")

    if backend_id:
        if has_django and datastore_nodes:
            add_edge(backend_id, datastore_nodes[0]["id"], "rw", "settings-databases", settings_rel)
        if has_celery and queue_nodes:
            add_edge(backend_id, queue_nodes[0]["id"], "async", "settings-celery-broker", settings_rel)
        if has_channels and queue_nodes:
            add_edge(backend_id, queue_nodes[0]["id"], "async", "settings-channel-layer", settings_rel)
    if worker_id:
        if has_django and datastore_nodes:
            add_edge(worker_id, datastore_nodes[0]["id"], "rw", "settings-databases", settings_rel)
        if has_celery and queue_nodes:
            add_edge(worker_id, queue_nodes[0]["id"], "async", "settings-celery-broker", settings_rel)
    if frontend_id and backend_id and (env_values.get("CORS_ALLOWED_ORIGINS") or env_values.get("CSRF_TRUSTED_ORIGINS") or env_values.get("BACKEND_PORT")):
        env_source = ".env.example" if (repo_path / ".env.example").is_file() else ".env"
        add_edge(frontend_id, backend_id, "sync", "env-api-origin", env_source)

    return runtime_nodes, edges, backend_id


# ---------------------------------------------------------------------------
# Layer 2: Python C4 L3 Extraction (AST Imports + Django/Celery Signals)
# ---------------------------------------------------------------------------

IGNORE_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "migrations", "tests", "test", "docs", "scripts"}
MODULE_MARKERS = {
    "apps.py", "models.py", "views.py", "tasks.py", "routers.py", "api.py",
    "services.py", "urls.py", "main.py", "app.py", "routes.py", "deps.py",
    "handlers.py", "managers.py", "schema.py", "controllers.py",
}
APP_ROOT_MARKERS = {"apps.py", "main.py", "app.py"}
SOURCE_ROOTS = {"src", "backend", "app", "apps", "lib", "pkg", "packages"}


def discover_python_modules(repo_path: Path) -> dict[str, Path]:
    package_dirs: set[Path] = set()
    for init_file in repo_path.rglob("__init__.py"):
        if any(part in IGNORE_DIRS for part in init_file.parts):
            continue
        package_dirs.add(init_file.parent)

    ordered = sorted(package_dirs)

    def has_descendant(directory: Path, candidates: set[Path]) -> bool:
        return any(other != directory and directory in other.parents for other in candidates)

    app_roots = {
        directory for directory in ordered
        if any((directory / marker).is_file() for marker in APP_ROOT_MARKERS)
    }
    app_roots = {directory for directory in app_roots if not has_descendant(directory, app_roots)}

    selected = set(app_roots)
    for directory in ordered:
        if directory in selected:
            continue
        if directory.parent != repo_path and directory.parent in package_dirs:
            continue
        if has_descendant(directory, app_roots):
            continue
        if any(other != directory and other in directory.parents for other in selected):
            continue
        selected.add(directory)

    modules: dict[str, Path] = {}
    used_names: set[str] = set()
    for directory in sorted(selected):
        parts = directory.relative_to(repo_path).parts
        mod_name = parts[-1]
        index = len(parts) - 2
        while mod_name in used_names and index >= 0:
            mod_name = ".".join(parts[index:])
            index -= 1
        suffix = 2
        while mod_name in used_names:
            mod_name = f"{parts[-1]}-{suffix}"
            suffix += 1
        used_names.add(mod_name)
        modules[mod_name] = directory
    return dict(sorted(modules.items()))


def extract_l3_python(repo_path: Path, parent_id: str | None = None):
    modules = discover_python_modules(repo_path)
    nodes = []
    edges = []
    node_id_by_mod = {}
    used_ids: set[str] = set()

    for mod_name, mod_dir in modules.items():
        nid = unique_stable_id("l3", mod_name, used_ids)
        node_id_by_mod[mod_name] = nid
        py_files = [f for f in mod_dir.rglob("*.py") if "migrations" not in f.parts]
        has_models = any(f.name == "models.py" for f in py_files)
        has_tasks = any(f.name == "tasks.py" for f in py_files)
        has_views = any(f.name in {"views.py", "routers.py", "api.py", "routes.py", "app.py", "main.py"} for f in py_files)

        roles = []
        if has_views:
            roles.append("API/Views")
        if has_models:
            roles.append("Data Models")
        if has_tasks:
            roles.append("Async Tasks")

        nodes.append({
            "id": nid,
            "level": "L3",
            "kind": "Service",
            "parent_id": parent_id,
            "roles": list(roles),
            "name": mod_name,
            "responsibility": f"Python module ({', '.join(roles) or 'Core logic'}; {len(py_files)} .py files)",
            "source_file": str(mod_dir.relative_to(repo_path)),
            "choice_tag": None,
        })

    # Parse static AST imports between discovered L3 modules + Celery task calls
    short_name_map = {name.split(".")[-1]: nid for name, nid in node_id_by_mod.items()}
    dotted_to_id = {}
    for mod_name, mod_dir in modules.items():
        parts = [p for p in mod_dir.parts if p not in {".", ""}]
        keys = set()
        for i in range(len(parts)):
            keys.add(".".join(parts[i:]))
        for root in SOURCE_ROOTS:
            if root in parts:
                suffix = parts[parts.index(root) + 1:]
                for i in range(len(suffix)):
                    keys.add(".".join(suffix[i:]))
        for key in sorted(keys):
            dotted_to_id[key] = node_id_by_mod[mod_name]

    def resolve_import(dotted: str) -> str | None:
        parts = dotted.split(".")
        for i in range(len(parts), 0, -1):
            candidate = ".".join(parts[:i])
            if candidate in dotted_to_id:
                return dotted_to_id[candidate]
        return short_name_map.get(parts[-1])

    edge_counts = defaultdict(int)
    async_edge_pairs = set()
    signal_edge_pairs = set()

    for mod_name, mod_dir in modules.items():
        src_id = node_id_by_mod[mod_name]
        for py_file in mod_dir.rglob("*.py"):
            if any(part in IGNORE_DIRS for part in py_file.parts):
                continue
            try:
                source = py_file.read_text(encoding="utf-8", errors="ignore")
                tree = ast.parse(source)
            except SyntaxError:
                continue

            alias_to_node = {}
            imported_targets = set()
            in_task_module = py_file.name == "tasks.py" or any(
                re.search(r"(?:shared_task|\.task)\b", ast.unparse(dec))
                for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                for dec in fn.decorator_list
            )
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        dst_id = resolve_import(alias.name)
                        alias_to_node[alias.asname or alias.name.split(".")[0]] = dst_id
                        if dst_id and dst_id != src_id:
                            imported_targets.add(dst_id)
                            if in_task_module:
                                async_edge_pairs.add((src_id, dst_id))
                elif isinstance(node, ast.ImportFrom) and node.module:
                    dst_id = resolve_import(node.module)
                    parts = node.module.split(".")
                    for alias in node.names:
                        alias_to_node[alias.asname or alias.name] = dst_id
                    if dst_id and dst_id != src_id:
                        imported_targets.add(dst_id)
                        if "tasks" in parts or in_task_module:
                            async_edge_pairs.add((src_id, dst_id))
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                      and node.func.attr in {"delay", "apply_async"}):
                    base = node.func.value
                    while isinstance(base, ast.Attribute):
                        base = base.value
                    if isinstance(base, ast.Name) and alias_to_node.get(base.id):
                        dst_id = alias_to_node[base.id]
                        if dst_id != src_id:
                            async_edge_pairs.add((src_id, dst_id))
                            signal_edge_pairs.add((src_id, dst_id))
                            imported_targets.add(dst_id)

            for dst_id in imported_targets:
                edge_counts[(src_id, dst_id)] += 1

    for (src_id, dst_id), count in sorted(edge_counts.items()):
        is_async = (src_id, dst_id) in async_edge_pairs
        if (src_id, dst_id) in signal_edge_pairs:
            protocol = "celery-task-signal"
        elif is_async:
            protocol = "celery-task-import"
        else:
            protocol = "python-import"
        edges.append({
            "src": src_id,
            "dst": dst_id,
            "level": "L3",
            "pattern": "async" if is_async else "sync",
            "protocol": protocol,
            "import_count": count,
            "source_file": "ast-static-analysis",
            "decision_ids": [],
            "choice_tag": None,
        })

    return nodes, edges


JAVA_IGNORE_DIRS = {".git", ".idea", ".gradle", "target", "build", "out", "bin", "node_modules"}
JAVA_PACKAGE_RE = re.compile(r"^\s*package\s+([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*;", re.M)
JAVA_IMPORT_RE = re.compile(
    r"^\s*import\s+(?:static\s+)?([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*(?:\.\*)?)\s*;",
    re.M,
)


def xml_local_name(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1]


def java_module_path(repo_path: Path, value: str) -> Path | None:
    rel = value.strip().replace("\\", "/").strip("/")
    if not rel or "${" in rel:
        return None
    target = Path(os.path.normpath(str(repo_path / rel)))
    if target == repo_path or repo_path not in target.parents:
        return None
    return target if target.is_dir() else None


def discover_java_modules(repo_path: Path) -> list[Path]:
    modules: set[Path] = set()
    pom_path = repo_path / "pom.xml"
    if pom_path.is_file():
        try:
            root = ET.parse(pom_path).getroot()
        except (ET.ParseError, OSError):
            root = None
        if root is not None:
            for child in root:
                if xml_local_name(child.tag) != "modules":
                    continue
                for module in child:
                    if xml_local_name(module.tag) != "module":
                        continue
                    target = java_module_path(repo_path, module.text or "")
                    if target is not None:
                        modules.add(target)

    for filename in ("settings.gradle", "settings.gradle.kts"):
        settings = repo_path / filename
        if not settings.is_file():
            continue
        text = read_text_safe(settings)
        for match in re.finditer(r"\binclude\s*(?:\(([^)]*)\)|([^\n;]+))", text):
            args = match.group(1) if match.group(1) is not None else match.group(2)
            for value in re.findall(r"['\"]([^'\"]+)['\"]", args or ""):
                rel = value.strip().replace(":", "/").strip("/")
                target = java_module_path(repo_path, rel)
                if target is not None:
                    modules.add(target)
    return sorted(modules)


def java_source_files(repo_path: Path, module_dir: Path) -> list[Path]:
    source_root = module_dir / "src" / "main" / "java"
    if not source_root.is_dir():
        return []
    files = []
    for path in source_root.rglob("*.java"):
        if any(part in JAVA_IGNORE_DIRS for part in path.relative_to(repo_path).parts):
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
        except OSError:
            continue
        files.append(path)
    return sorted(files)


def extract_l3_java(repo_path: Path, parent_id: str | None = None):
    module_files = {
        module_dir: files
        for module_dir in discover_java_modules(repo_path)
        if (files := java_source_files(repo_path, module_dir))
    }
    if not module_files:
        return [], []

    nodes = []
    id_by_dir: dict[Path, str] = {}
    package_to_dir: dict[str, Path] = {}
    used_ids: set[str] = set()

    for module_dir in sorted(module_files):
        rel_name = module_dir.relative_to(repo_path).as_posix()
        nid = unique_stable_id("l3", rel_name, used_ids)
        id_by_dir[module_dir] = nid
        files = module_files[module_dir]
        packages = set()
        for source_file in files:
            match = JAVA_PACKAGE_RE.search(read_text_safe(source_file))
            if match:
                packages.add(match.group(1))
        for package in sorted(packages):
            package_to_dir.setdefault(package, module_dir)
        nodes.append({
            "id": nid,
            "level": "L3",
            "kind": "Service",
            "parent_id": parent_id,
            "roles": ["JavaModule"],
            "name": rel_name,
            "responsibility": f"Java module ({len(files)} .java files)",
            "source_file": rel_name,
            "choice_tag": None,
        })

    ordered_packages = sorted(package_to_dir, key=lambda item: (-len(item), item))
    edge_counts = defaultdict(int)
    for module_dir in sorted(module_files):
        src_id = id_by_dir[module_dir]
        for source_file in module_files[module_dir]:
            text = read_text_safe(source_file)
            for match in JAVA_IMPORT_RE.finditer(text):
                imported = match.group(1)
                if imported.endswith(".*"):
                    imported = imported[:-2]
                for package in ordered_packages:
                    if imported == package or imported.startswith(package + "."):
                        target = package_to_dir[package]
                        if target != module_dir:
                            edge_counts[(src_id, id_by_dir[target])] += 1
                        break

    edges = []
    for (src_id, dst_id), count in sorted(edge_counts.items()):
        edges.append({
            "src": src_id,
            "dst": dst_id,
            "level": "L3",
            "pattern": "sync",
            "protocol": "java-import",
            "import_count": count,
            "source_file": "java-static-analysis",
            "decision_ids": [],
            "choice_tag": None,
        })
    return nodes, edges


TS_SOURCE_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"}
TS_IGNORE_DIRS = IGNORE_DIRS | {"dist", "build", "coverage", ".turbo", "out", "target", ".next", ".nuxt"}
TS_GROUP_THRESHOLD = 40
GENERIC_WORKSPACE_PARENTS = {"packages", "apps", "src", "lib", "features"}
TS_SPECIFIER_PATTERNS = (
    re.compile(r"\b(?:import|export)\s+(?:[^;'\"]*?\s+from\s+)?['\"]([^'\"]+)['\"]"),
    re.compile(r"\b(?:require|import)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)"),
)


def read_json_safe(path: Path) -> dict:
    try:
        value = json.loads(read_text_safe(path))
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def ts_workspace_globs(repo_path: Path) -> list[str]:
    globs: list[str] = []
    pnpm = repo_path / "pnpm-workspace.yaml"
    if pnpm.is_file():
        try:
            data = yaml.safe_load(read_text_safe(pnpm)) or {}
        except Exception:
            data = {}
        for item in data.get("packages") or []:
            if isinstance(item, str) and not item.startswith("!"):
                globs.append(item)
    workspaces = read_json_safe(repo_path / "package.json").get("workspaces") or []
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages") or []
    for item in workspaces:
        if isinstance(item, str) and not item.startswith("!"):
            globs.append(item)
    if (repo_path / "turbo.json").is_file():
        globs.extend(["packages/*", "apps/*"])
    globs.extend(["packages/*", "src/lib/features/*"])
    return sorted(set(globs))


def ts_has_source(directory: Path) -> bool:
    for candidate in ("package.json", "index.ts", "index.tsx", "index.js", "index.jsx"):
        if (directory / candidate).is_file():
            return True
    for entry in directory.iterdir():
        if entry.is_file() and entry.suffix in TS_SOURCE_EXTS:
            return True
        if entry.is_dir() and entry.name == "src":
            for child in entry.rglob("*"):
                if child.is_file() and child.suffix in TS_SOURCE_EXTS:
                    return True
    return False


def expand_ts_glob(repo_path: Path, pattern: str) -> list[Path]:
    try:
        candidates = sorted(repo_path.glob(pattern))
    except (ValueError, OSError):
        return []
    matches = []
    for directory in candidates:
        if not directory.is_dir():
            continue
        rel = directory.relative_to(repo_path)
        if any(part in TS_IGNORE_DIRS for part in rel.parts):
            continue
        if ts_has_source(directory):
            matches.append(directory)
    return matches


def discover_ts_modules(repo_path: Path) -> dict[str, Path]:
    globs = ts_workspace_globs(repo_path)
    if not globs:
        return {}
    modules: dict[Path, str] = {}
    excluded: set[Path] = set()
    for pattern in globs:
        matches = expand_ts_glob(repo_path, pattern)
        if not matches:
            continue
        literal_prefix = pattern.split("*", 1)[0].rstrip("/")
        parent = repo_path / literal_prefix if literal_prefix else repo_path
        if (
            parent != repo_path
            and parent.is_dir()
            and len(matches) > TS_GROUP_THRESHOLD
            and parent.name not in GENERIC_WORKSPACE_PARENTS
        ):
            modules[parent] = parent.relative_to(repo_path).as_posix()
            excluded.update(matches)
            continue
        for directory in matches:
            if directory in excluded:
                continue
            modules[directory] = directory.relative_to(repo_path).as_posix()
    selected = sorted(modules)
    selected = [
        directory for directory in selected
        if not any(other != directory and other in directory.parents for other in selected)
    ]
    return {modules[directory]: directory for directory in selected}


def ts_source_files(repo_path: Path, module_dir: Path) -> list[Path]:
    files = []
    for path in module_dir.rglob("*"):
        if not path.is_file() or path.suffix not in TS_SOURCE_EXTS:
            continue
        if any(part in TS_IGNORE_DIRS for part in path.relative_to(repo_path).parts):
            continue
        try:
            if path.stat().st_size > 2_000_000:
                continue
        except OSError:
            continue
        files.append(path)
    return sorted(files)


def resolve_ts_target(
    repo_path: Path,
    source_file: Path,
    specifier: str,
    modules: dict[str, Path],
    package_map: dict[str, Path],
) -> Path | None:
    module_dirs = set(modules.values())

    def best_from_path(target: Path) -> Path | None:
        current = target
        while True:
            if current in module_dirs:
                return current
            if current == current.parent:
                return None
            current = current.parent

    if specifier.startswith("."):
        target = Path(os.path.normpath(str(source_file.parent / specifier)))
        return best_from_path(target)
    for name in sorted(package_map, key=lambda item: (-len(item), item)):
        if specifier == name or specifier.startswith(name + "/"):
            return package_map[name]
    return best_from_path(Path(os.path.normpath(str(repo_path / specifier))))


def extract_l3_typescript(repo_path: Path, parent_id: str | None = None):
    modules = discover_ts_modules(repo_path)
    if not modules:
        return [], []
    nodes = []
    edges = []
    id_by_dir: dict[Path, str] = {}
    used_ids: set[str] = set()

    for name, directory in sorted(modules.items()):
        nid = unique_stable_id("l3", name, used_ids)
        id_by_dir[directory] = nid
        source_files = ts_source_files(repo_path, directory)
        package_name = read_json_safe(directory / "package.json").get("name")
        roles = ["WorkspacePackage" if isinstance(package_name, str) and package_name else "FeatureModule"]
        if any(f.suffix in {".tsx", ".jsx"} for f in source_files):
            roles.append("UI")
        nodes.append({
            "id": nid,
            "level": "L3",
            "kind": "Service",
            "parent_id": parent_id,
            "roles": roles,
            "name": name,
            "responsibility": f"TypeScript module ({len(source_files)} source files)",
            "source_file": str(directory.relative_to(repo_path)),
            "choice_tag": None,
        })

    package_map: dict[str, Path] = {}
    for directory in sorted(modules.values()):
        name = read_json_safe(directory / "package.json").get("name")
        if isinstance(name, str) and name:
            package_map.setdefault(name, directory)

    edge_counts = defaultdict(int)
    resolve_cache: dict[tuple[str, str], Path | None] = {}
    for directory in sorted(modules.values()):
        src_id = id_by_dir[directory]
        for source_file in ts_source_files(repo_path, directory):
            text = read_text_safe(source_file)
            specifiers = set()
            for pattern in TS_SPECIFIER_PATTERNS:
                for match in pattern.finditer(text):
                    specifiers.add(match.group(1))
            base_dir = str(source_file.parent)
            for specifier in sorted(specifiers):
                cache_key = (base_dir, specifier)
                if cache_key not in resolve_cache:
                    resolve_cache[cache_key] = resolve_ts_target(
                        repo_path, source_file, specifier, modules, package_map
                    )
                target = resolve_cache[cache_key]
                if target is None or target == directory:
                    continue
                edge_counts[(src_id, id_by_dir[target])] += 1

    for (src_id, dst_id), count in sorted(edge_counts.items()):
        edges.append({
            "src": src_id,
            "dst": dst_id,
            "level": "L3",
            "pattern": "sync",
            "protocol": "ts-import",
            "import_count": count,
            "source_file": "ts-static-analysis",
            "decision_ids": [],
            "choice_tag": None,
        })

    return nodes, edges


# ---------------------------------------------------------------------------
# Layer 3: ADR Extraction (Including Rejected / Superseded ADRs)
# ---------------------------------------------------------------------------

ADR_DIR_CANDIDATES = [
    "docs/adr", "docs/adrs", "docs/decisions", "adr", "adrs",
    "src/adr", "contributing/ADRs", "brain/knowledge/decisions",
    "docs/developer/decision-records", "docs/architecture/decisions",
    "docs/architecture-decisions",
]
ADR_SKIP_NAMES = {"readme.md", "index.md", "template.md", "adr-template.md"}
ADR_NUMBER_RE = re.compile(r"^\d+[\s_-]")


def has_status_heading(path: Path) -> bool:
    text = read_text_safe(path)
    return bool(
        re.search(r"^##\s+status\b", text, re.I | re.M)
        or re.search(r"^\s*\|\s*status\s*\|", text, re.I | re.M)
        or re.search(r"(?:^|\*+)\s*status\s*(?:\*+)?\s*:", text, re.I | re.M)
    )


def table_field(text: str, field: str) -> str:
    match = re.search(
        rf"^\s*\|\s*{re.escape(field)}\s*\|\s*([^|]+?)\s*\|",
        text,
        re.I | re.M,
    )
    return match.group(1).strip() if match else ""


def find_adr_files(repo_path: Path) -> list[Path]:
    found = []
    seen = set()

    def add(path: Path):
        if path.resolve() in seen or path.name.lower() in ADR_SKIP_NAMES:
            return
        seen.add(path.resolve())
        found.append(path)

    for rel in ADR_DIR_CANDIDATES:
        d = repo_path / rel
        if d.is_dir():
            for f in sorted(d.rglob("*.md")):
                add(f)
    if not found:
        docs = repo_path / "docs"
        if docs.is_dir():
            for f in sorted(docs.rglob("*.md")):
                if ADR_NUMBER_RE.match(f.name) and has_status_heading(f):
                    add(f)
    return found


def normalize_status(raw: str) -> str:
    low = raw.lower()
    if re.search(r"\breject", low):
        return "Rejected"
    if re.search(r"\bsupersed", low):
        return "Superseded"
    if re.search(r"\bdeprecat", low):
        return "Deprecated"
    if re.search(r"\b(propos|draft)", low):
        return "Proposed"
    if re.search(r"\b(accept|approv|adopt)", low):
        return "Accepted"
    return raw.strip() or "Unknown"


def parse_adr_markdown(
    repo_path: Path,
    adr_file: Path,
    idx: int,
    date_map: dict[str, tuple[str | None, str | None]] | None = None,
) -> dict:
    text = adr_file.read_text(encoding="utf-8", errors="ignore")
    rel_path = str(adr_file.relative_to(repo_path))

    # Title from first H1 or filename
    h1 = re.search(r"^#\s+(.+)$", text, re.M)
    title = h1.group(1).strip() if h1 else adr_file.stem

    # Parse markdown sections; H3 lines belong to both their own subsection
    # and the enclosing H2 section (e.g. Consequences/Positive and Negative).
    buffers: dict[str, list[str]] = defaultdict(list)
    current_h2 = "preamble"
    current_heading = "preamble"
    buffers[current_heading]
    for line in text.splitlines():
        h2 = re.match(r"^##\s+(.+)$", line)
        h3 = re.match(r"^###\s+(.+)$", line)
        if h2:
            current_h2 = h2.group(1).strip()
            current_heading = current_h2
            buffers[current_heading]
        elif h3:
            current_heading = h3.group(1).strip()
            buffers[current_heading]
        else:
            buffers[current_heading].append(line)
            if current_heading != current_h2:
                buffers[current_h2].append(line)
    sections: dict[str, str] = {k: "\n".join(v).strip() for k, v in buffers.items()}

    # Status detection (frontmatter/inline OR dedicated Status section)
    status_raw = ""
    for k, v in sections.items():
        if k.lower() == "status":
            status_raw = v.splitlines()[0] if v else ""
            break
    if not status_raw:
        status_raw = table_field(text, "status")
    if not status_raw:
        sm = re.search(r"(?:^|\*+)\s*status\s*(?:\*+)?\s*:\s*([^\n]+)", text, re.I | re.M)
        if sm:
            status_raw = sm.group(1).strip()
    status = normalize_status(status_raw)

    # In-doc date detection (table, inline "Date:", or a dedicated Date section)
    table_date = table_field(text, "date")
    doc_date = table_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", table_date) else None
    if not doc_date:
        dm = re.search(r"(?:^|\*+)\s*date\s*(?:\*+)?\s*:\s*(\d{4}-\d{2}-\d{2})", text, re.I | re.M)
        doc_date = dm.group(1) if dm else None
    if not doc_date:
        for heading, value in sections.items():
            if heading.lower().strip("* ") == "date":
                dm_section = re.search(r"\d{4}-\d{2}-\d{2}", value)
                if dm_section:
                    doc_date = dm_section.group(0)
                    break
    if date_map is not None:
        git_created, git_modified = date_map.get(rel_path, (None, None))
    else:
        git_created, git_modified = get_file_git_dates(repo_path, rel_path)

    # Map common ADR section names to draft Kruchten fields (deterministic only)
    def pick_section(keywords: list[str]) -> str | None:
        for k, v in sections.items():
            if any(kw in k.lower() for kw in keywords) and v:
                return v[:600]
        return None

    def pick_named_section(names: set[str]) -> str | None:
        for k, v in sections.items():
            if k.lower().strip("* ").strip() in names and v:
                return v[:600]
        return None

    decision_text = pick_section(["decision", "chosen", "resolution"])
    context_text = pick_section(["context", "problem", "driver", "motivation"])
    consequences_text = pick_section(["consequence", "trade-off", "tradeoff", "impact", "risk"])
    alternatives_text = pick_section(["alternative", "option", "rejected", "considered"])
    positive_text = pick_named_section({"positive", "pros", "advantages"}) if consequences_text else None
    negative_text = pick_named_section({"negative", "cons", "disadvantages", "risks"}) if consequences_text else None
    date_source = "doc" if doc_date else ("git" if git_created else None)

    is_negative = status in {"Rejected", "Deprecated", "Superseded"}
    rejection_reason = consequences_text or decision_text if is_negative else None

    return {
        "id": f"ADR-{idx:03d}",
        "source_file": rel_path,
        "title": title,
        "status": status,
        "is_negative_test_candidate": is_negative,
        "date_in_doc": doc_date,
        "date_source": date_source,
        "git_created_date": git_created,
        "git_last_modified_date": git_modified,
        "kruchten_class": None,  # To be tagged after inspecting draft output
        "epitome": decision_text.splitlines()[0] if decision_text else title,
        "rationale": context_text,
        "consequences_or_risk": consequences_text,
        "consequences_positive": positive_text,
        "consequences_negative": negative_text,
        "alternatives_raw": alternatives_text,
        "rejection_reason": rejection_reason,
        "relations": [],
        "raw_sections": list(sections.keys()),
        "choice_tag": None,
    }


# ---------------------------------------------------------------------------
# Validation & Mermaid Visualizer (Compartmental Model View)
# ---------------------------------------------------------------------------

def validate_adg(adg: dict) -> list[str]:
    issues = []
    node_ids = {n["id"] for n in adg["topology"]["nodes"]}
    l2_ids = {n["id"] for n in adg["topology"]["nodes"] if n["level"] == "L2"}
    if len(node_ids) != len(adg["topology"]["nodes"]):
        issues.append("Duplicate node IDs detected.")
    for node in adg["topology"]["nodes"]:
        if not re.match(r"^(l2|l3):[a-z0-9_.:-]+$", node["id"]):
            issues.append(f"Non-stable node ID: {node['id']}")
        if node["level"] == "L3" and node.get("parent_id") is not None and node["parent_id"] not in l2_ids:
            issues.append(f"Invalid parent_id {node['parent_id']} on {node['id']}")
    for e in adg["topology"]["edges"]:
        if e["src"] not in node_ids:
            issues.append(f"Dangling edge src: {e['src']}")
        if e["dst"] not in node_ids:
            issues.append(f"Dangling edge dst: {e['dst']}")
    if not adg["topology"]["nodes"]:
        issues.append("No topology nodes extracted.")
    if not adg["decisions"]:
        issues.append("No ADRs extracted.")
    return issues


def render_mermaid(adg: dict) -> str:
    lines = ["flowchart LR"]
    l2_nodes = [n for n in adg["topology"]["nodes"] if n["level"] == "L2"]
    l3_nodes = [n for n in adg["topology"]["nodes"] if n["level"] == "L3"]
    safe_ids: dict[str, str] = {}

    def mermaid_id(node_id: str) -> str:
        if node_id not in safe_ids:
            base = re.sub(r"[^A-Za-z0-9_]", "_", node_id)
            candidate = base
            suffix = 2
            while candidate in safe_ids.values():
                candidate = f"{base}_{suffix}"
                suffix += 1
            safe_ids[node_id] = candidate
        return safe_ids[node_id]

    if l2_nodes:
        lines.append('  subgraph L2["C4 Level 2: Containers and Runtime Processes"]')
        for n in l2_nodes:
            label = f"{n['name']}\\n[{n['kind']}]"
            lines.append(f'    {mermaid_id(n["id"])}["{label}"]')
        lines.append("  end")

    if l3_nodes:
        lines.append('  subgraph L3["C4 Level 3: Python Modules"]')
        for n in l3_nodes:
            lines.append(f'    {mermaid_id(n["id"])}["{n["name"]}"]')
        lines.append("  end")

    for e in adg["topology"]["edges"]:
        s = mermaid_id(e["src"])
        d = mermaid_id(e["dst"])
        lbl = f"{e['pattern']} ({e['protocol']})"
        lines.append(f'  {s} -->|"{lbl}"| {d}')

    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description="Track A Deterministic ADG Extractor (Draft)")
    parser.add_argument("--repo-path", required=True, help="Path to locally cloned git repository")
    parser.add_argument("--out-dir", default="./output", help="Output directory for JSON and Mermaid files")
    parser.add_argument("--stars", type=int, default=None, help="Optional override for GitHub star count")
    args = parser.parse_args()

    repo_path = Path(args.repo_path).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    owner_repo = infer_owner_repo(repo_path)
    if args.stars is not None:
        stars = args.stars
        stars_source = "pinned"
    else:
        stars = fetch_github_stars(owner_repo)
        stars_source = "github_api" if stars is not None else None
    compose_files = find_compose_files(repo_path)
    adr_files = find_adr_files(repo_path)

    selected_compose_files = select_compose_files(repo_path, compose_files)
    compose_nodes, compose_edges = extract_l2_from_compose(repo_path, compose_files)
    runtime_nodes, runtime_edges, runtime_parent = discover_runtime_l2(repo_path, compose_nodes)
    l2_nodes = compose_nodes + runtime_nodes
    l2_edges = compose_edges + runtime_edges
    runtime_sources = sorted({
        part
        for node in l2_nodes
        if "Runtime" in node["roles"]
        for part in node["source_file"].split(", ")
        if part
    })
    java_l3_nodes, java_l3_edges = extract_l3_java(repo_path, parent_id=None)
    if java_l3_nodes:
        l3_nodes, l3_edges = java_l3_nodes, java_l3_edges
    else:
        py_l3_nodes, py_l3_edges = extract_l3_python(repo_path, parent_id=runtime_parent)
        ts_l3_nodes, ts_l3_edges = extract_l3_typescript(repo_path, parent_id=None)
        l3_nodes, l3_edges = (ts_l3_nodes, ts_l3_edges) if ts_l3_nodes else (py_l3_nodes, py_l3_edges)
    adr_rel_paths = [str(f.relative_to(repo_path)) for f in adr_files]
    adr_date_map = build_git_date_map(repo_path, adr_rel_paths)
    decisions = [
        parse_adr_markdown(repo_path, f, i, adr_date_map)
        for i, f in enumerate(adr_files, start=1)
    ]

    adg = {
        "schema_version": "1.0",
        "metadata": {
            "repo": owner_repo,
            "commit_sha": run_git(repo_path, ["rev-parse", "--short", "HEAD"]),
            "branch": run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"]),
            "stars": stars,
            "stars_source": stars_source,
            "track_b_populated": False,
            "compose_files_found": [str(p.relative_to(repo_path)) for p in compose_files],
            "compose_files_used": [str(p.relative_to(repo_path)) for p in selected_compose_files],
            "runtime_files_found": runtime_sources,
            "adr_files_found": len(adr_files),
        },
        "topology": {
            "nodes": l2_nodes + l3_nodes,
            "edges": l2_edges + l3_edges,
        },
        "decisions": decisions,
        "drivers": [],
        "traceability": [],
    }

    safe_name = owner_repo.replace("/", "__")
    json_path = out_dir / f"{safe_name}_adg_draft.json"
    mmd_path = out_dir / f"{safe_name}_topology.mmd"

    json_path.write_text(json.dumps(adg, indent=2), encoding="utf-8")
    mmd_path.write_text(render_mermaid(adg), encoding="utf-8")

    issues = validate_adg(adg)
    status_counts = defaultdict(int)
    for d in decisions:
        status_counts[d["status"]] += 1

    print("\n=== TRACK A EXTRACTION SUMMARY ===")
    print(f"Repo:          {owner_repo} (stars={stars}, commit={adg['metadata']['commit_sha']})")
    print(f"Compose files: {adg['metadata']['compose_files_found']}")
    print(f"Compose used:  {adg['metadata']['compose_files_used']}")
    print(f"Runtime L2:    {sorted(n['id'] for n in l2_nodes if 'Runtime' in n['roles'])}")
    print(f"L2 Nodes/Edges:{len(l2_nodes)} nodes, {len(l2_edges)} edges")
    print(f"L3 Nodes/Edges:{len(l3_nodes)} nodes, {len(l3_edges)} edges")
    print(f"ADRs found:    {len(decisions)} -> {dict(status_counts)}")
    print(f"Outputs:       {json_path}")
    print(f"               {mmd_path}")
    print(f"Validation:    {'PASS (0 issues)' if not issues else 'ISSUES: ' + '; '.join(issues)}")


if __name__ == "__main__":
    main()
