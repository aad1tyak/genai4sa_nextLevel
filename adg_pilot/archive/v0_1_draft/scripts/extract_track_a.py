#!/usr/bin/env python3
"""
Track A Deterministic Architecture Extractor (Draft v0.1)
-------------------------------------------------------
Extracts a canonical Architecture Decision Graph (ADG) from a local git repo
WITHOUT using an LLM:
  1. Metadata: repo name, commit SHA, branch, primary language, GitHub stars.
  2. C4 L2 Topology: services, datastores, queues, gateways, and edges from
     docker-compose*.yml (depends_on + environment variable service references).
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


# ---------------------------------------------------------------------------
# Layer 1: Universal C4 L2 Extraction (Docker Compose)
# ---------------------------------------------------------------------------

def find_compose_files(repo_path: Path) -> list[Path]:
    candidates = []
    for p in repo_path.rglob("*"):
        if ".git" in p.parts or "node_modules" in p.parts:
            continue
        if p.is_file() and re.match(r"^(docker-)?compose.*\.ya?ml$", p.name, re.I):
            candidates.append(p)
    # Prefer shortest path (root compose file first)
    return sorted(candidates, key=lambda x: (len(x.parts), x.name))


def classify_container_kind(name: str, image: str) -> str:
    text = f"{name} {image}".lower()
    if any(k in text for k in ["postgres", "pgvector", "mysql", "mariadb", "mongo", "sqlite", "chroma", "qdrant", "milvus", "elastic", "opensearch", "minio", "db"]):
        return "Datastore"
    if any(k in text for k in ["redis", "rabbit", "kafka", "nats", "broker", "mq", "valkey"]):
        return "Queue"
    if any(k in text for k in ["nginx", "caddy", "traefik", "envoy", "haproxy", "gateway", "proxy"]):
        return "Gateway"
    return "Service"


def extract_l2_from_compose(repo_path: Path, compose_files: list[Path]):
    nodes = []
    edges = []
    node_id_by_service = {}

    if not compose_files:
        return nodes, edges

    # Merge every discovered compose file; later (more specific) files override keys.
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
    for idx, (svc_name, svc_cfg) in enumerate(services.items(), start=1):
        svc_cfg = svc_cfg if isinstance(svc_cfg, dict) else {}
        image = str(svc_cfg.get("image") or "")
        build = svc_cfg.get("build")
        ports = svc_cfg.get("ports") or []
        command = svc_cfg.get("command")
        nid = f"L2-N{idx:02d}"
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
        for target in all_svc_names:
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


# ---------------------------------------------------------------------------
# Layer 2: Python C4 L3 Extraction (AST Imports + Django/Celery Signals)
# ---------------------------------------------------------------------------

IGNORE_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", "migrations", "tests", "test", "docs", "scripts"}


def discover_python_modules(repo_path: Path) -> dict[str, Path]:
    """
    Finds meaningful L3 Python app/module packages (not every tiny file).
    Prefers Django apps (dirs with apps.py / models.py / views.py) or
    top-level packages containing __init__.py.
    """
    modules: dict[str, Path] = {}
    for init_file in repo_path.rglob("__init__.py"):
        if any(part in IGNORE_DIRS for part in init_file.parts):
            continue
        pkg_dir = init_file.parent
        # Identify Django app or substantive module dir
        markers = {"apps.py", "models.py", "views.py", "tasks.py", "routers.py", "api.py", "services.py", "urls.py"}
        dir_files = {f.name for f in pkg_dir.iterdir() if f.is_file()}
        if dir_files & markers:
            mod_name = pkg_dir.name
            # Avoid colliding generic names like 'config' if nested
            if mod_name in modules:
                mod_name = f"{pkg_dir.parent.name}.{pkg_dir.name}"
            modules[mod_name] = pkg_dir
    return dict(sorted(modules.items()))


def extract_l3_python(repo_path: Path):
    modules = discover_python_modules(repo_path)
    nodes = []
    edges = []
    node_id_by_mod = {}

    for idx, (mod_name, mod_dir) in enumerate(modules.items(), start=1):
        nid = f"L3-N{idx:02d}"
        node_id_by_mod[mod_name] = nid
        py_files = [f for f in mod_dir.rglob("*.py") if "migrations" not in f.parts]
        has_models = any(f.name == "models.py" for f in py_files)
        has_tasks = any(f.name == "tasks.py" for f in py_files)
        has_views = any(f.name in {"views.py", "routers.py", "api.py"} for f in py_files)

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
        for i in range(len(parts)):
            dotted_to_id[".".join(parts[i:])] = node_id_by_mod[mod_name]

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


# ---------------------------------------------------------------------------
# Layer 3: ADR Extraction (Including Rejected / Superseded ADRs)
# ---------------------------------------------------------------------------

ADR_DIR_CANDIDATES = [
    "docs/adr", "docs/adrs", "docs/decisions", "adr", "adrs",
    "src/adr", "contributing/ADRs", "brain/knowledge/decisions",
    "docs/developer/decision-records", "docs/architecture/decisions",
]


def find_adr_files(repo_path: Path) -> list[Path]:
    found = []
    for rel in ADR_DIR_CANDIDATES:
        d = repo_path / rel
        if d.is_dir():
            for f in sorted(d.rglob("*.md")):
                if f.name.lower() in {"readme.md", "index.md", "template.md", "adr-template.md"}:
                    continue
                found.append(f)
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


def parse_adr_markdown(repo_path: Path, adr_file: Path, idx: int) -> dict:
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
        sm = re.search(r"(?:^|\*+)\s*status\s*(?:\*+)?\s*:\s*([^\n]+)", text, re.I | re.M)
        if sm:
            status_raw = sm.group(1).strip()
    status = normalize_status(status_raw)

    # In-doc date detection (inline "Date:" or a dedicated Date section)
    dm = re.search(r"(?:^|\*+)\s*date\s*(?:\*+)?\s*:\s*(\d{4}-\d{2}-\d{2})", text, re.I | re.M)
    doc_date = dm.group(1) if dm else None
    if not doc_date:
        for heading, value in sections.items():
            if heading.lower().strip("* ") == "date":
                dm_section = re.search(r"\d{4}-\d{2}-\d{2}", value)
                if dm_section:
                    doc_date = dm_section.group(0)
                    break
    git_created, git_modified = get_file_git_dates(repo_path, rel_path)

    # Map common ADR section names to draft Kruchten fields (deterministic only)
    def pick_section(keywords: list[str]) -> str | None:
        for k, v in sections.items():
            if any(kw in k.lower() for kw in keywords) and v:
                return v[:600]
        return None

    decision_text = pick_section(["decision", "chosen", "resolution"])
    context_text = pick_section(["context", "problem", "driver", "motivation"])
    consequences_text = pick_section(["consequence", "trade-off", "tradeoff", "impact", "risk"])
    alternatives_text = pick_section(["alternative", "option", "rejected", "considered"])

    is_negative = status in {"Rejected", "Deprecated", "Superseded"}
    rejection_reason = consequences_text or decision_text if is_negative else None

    return {
        "id": f"ADR-{idx:03d}",
        "source_file": rel_path,
        "title": title,
        "status": status,
        "is_negative_test_candidate": is_negative,
        "date_in_doc": doc_date,
        "git_created_date": git_created,
        "git_last_modified_date": git_modified,
        "kruchten_class": None,  # To be tagged after inspecting draft output
        "epitome": decision_text.splitlines()[0] if decision_text else title,
        "rationale": context_text,
        "consequences_or_risk": consequences_text,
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
    if len(node_ids) != len(adg["topology"]["nodes"]):
        issues.append("Duplicate node IDs detected.")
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

    if l2_nodes:
        lines.append('  subgraph L2["C4 Level 2: Containers (Docker Compose)"]')
        for n in l2_nodes:
            label = f"{n['name']}\\n[{n['kind']}]"
            lines.append(f'    {n["id"].replace("-", "_")}["{label}"]')
        lines.append("  end")

    if l3_nodes:
        lines.append('  subgraph L3["C4 Level 3: Python Modules"]')
        for n in l3_nodes:
            lines.append(f'    {n["id"].replace("-", "_")}["{n["name"]}"]')
        lines.append("  end")

    for e in adg["topology"]["edges"]:
        s = e["src"].replace("-", "_")
        d = e["dst"].replace("-", "_")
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
    stars = args.stars if args.stars is not None else fetch_github_stars(owner_repo)
    compose_files = find_compose_files(repo_path)
    adr_files = find_adr_files(repo_path)

    l2_nodes, l2_edges = extract_l2_from_compose(repo_path, compose_files)
    l3_nodes, l3_edges = extract_l3_python(repo_path)
    decisions = [parse_adr_markdown(repo_path, f, i) for i, f in enumerate(adr_files, start=1)]

    adg = {
        "schema_version": "0.1-draft",
        "metadata": {
            "repo": owner_repo,
            "commit_sha": run_git(repo_path, ["rev-parse", "--short", "HEAD"]),
            "branch": run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"]),
            "stars": stars,
            "compose_files_found": [str(p.relative_to(repo_path)) for p in compose_files],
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
    print(f"L2 Nodes/Edges:{len(l2_nodes)} nodes, {len(l2_edges)} edges")
    print(f"L3 Nodes/Edges:{len(l3_nodes)} nodes, {len(l3_edges)} edges")
    print(f"ADRs found:    {len(decisions)} -> {dict(status_counts)}")
    print(f"Outputs:       {json_path}")
    print(f"               {mmd_path}")
    print(f"Validation:    {'PASS (0 issues)' if not issues else 'ISSUES: ' + '; '.join(issues)}")


if __name__ == "__main__":
    main()
