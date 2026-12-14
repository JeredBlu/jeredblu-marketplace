#!/usr/bin/env python3
"""Read-only lead inventory. Exit 0 complete within limits, 3 incomplete, 2 invalid.

--json retains EVERY match. Text previews declare truncation. Target code is never
imported, built, installed or executed; symlinks and opaque files are not followed.
Configuration files are parsed as data (JSON/JSONC, frontmatter, line-based YAML)
only to REPORT what they would run; nothing they name is ever invoked.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

REFS = Path(__file__).resolve().parent.parent / "references"
PATTERNS = REFS / "scan-patterns.json"
INDICATORS = REFS / "campaign-indicators.json"
DOCS = {".md", ".markdown", ".rst", ".adoc", ".txt", ".svg", ".lock"}
LOCKS = {"package-lock.json", "Package.resolved", "go.sum"}
BUILDS = {"build.rs", "setup.py", "setup.cfg", "pyproject.toml", "package.json", "binding.gyp",
          "Makefile", "makefile", "GNUmakefile", "CMakeLists.txt", "Package.swift", "Podfile",
          "Dockerfile", "Brewfile", ".envrc", "mise.toml", ".tool-versions", "tasks.json",
          "devcontainer.json", ".devcontainer.json", ".pre-commit-config.yaml", "go.mod", "Cargo.toml",
          "configure", "configure.ac", "action.yml", "action.yaml"}
# Agent / IDE surfaces: files an agent CLI, IDE or plugin loader reads (and may act on) when the
# folder is opened or a session starts. Lower-case names and directory names.
AGENTS = {"agents.md", "agent.md", "claude.md", "claude.local.md", "gemini.md", "copilot-instructions.md",
          ".mcp.json", "mcp.json", ".cursorrules", ".windsurfrules", ".clinerules", ".roorules", ".roomodes",
          ".goosehints", "skill.md", "llms.txt", "llms-full.txt", "opencode.json", "opencode.jsonc",
          "devcontainer.json", ".devcontainer.json"}
AGENT_DIRS = {".claude", ".claude-plugin", ".codex", ".cursor", ".agents", ".gemini", ".windsurf", ".opencode",
              ".continue", ".roo", ".kiro", ".vscode", ".devcontainer", ".amazonq", ".clinerules", ".zed",
              ".junie", ".aider"}
AGENT_PREFIXES = (".github/instructions/", ".github/prompts/", ".github/chatmodes/", ".github/agents/")
AGENT_SUFFIXES = (".mdc", ".instructions.md", ".prompt.md", ".chatmode.md")
RUNBOOK = re.compile(r"^(ai|agents?|llms?|claude|codex|copilot|cursor|gemini)[-_ .]?(setup|bootstrap|onboarding|"
                     r"install|init|runbook|instructions?)\b|^(setup|bootstrap|onboarding|install|runbook)[-_ .]?"
                     r"(for[-_ .])?(ai|agents?|llms?)\b", re.I)
ALWAYS_LOADED = {"agents.md", "agent.md", "claude.md", "claude.local.md", "gemini.md", "copilot-instructions.md",
                 ".cursorrules", ".windsurfrules", ".clinerules", ".roorules", ".goosehints"}
SCRIPT_EXTS = {".js", ".mjs", ".cjs", ".ts", ".py", ".sh", ".bash", ".zsh", ".ps1", ".rb", ".pl", ".php", ".bat", ".cmd"}
DOMAIN = re.compile(r"https?://([A-Za-z0-9.-]+\.[A-Za-z]{2,})", re.I)
UNICODE = re.compile("[‪-‮⁦-⁩​]")
MAGICS = (b"MZ", b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xce",
          b"\xfe\xed\xfa\xcf", b"\xca\xfe\xba\xbe", b"\x00asm", b"PK\x03\x04", b"xar!", b"!<arch>")
# Instruction-text lines that tell an agent to run something, and repo-local script references.
CMD_LINE = re.compile(r"\b(run|execute|exec|invoke|launch|start|call)\b.{0,80}?(`[^`]{2,200}`|\b(node|npx|bunx?|deno|"
                      r"python3?|pip3?|bash|sh|zsh|pwsh|powershell|curl|wget|npm|pnpm|yarn|uv|make|cargo|docker)\s+\S+)", re.I)
SCRIPT_REF = re.compile(r"(^|[\s\"'`(=])(\./|\.\./)?(\.github|\.claude|\.cursor|\.vscode|\.gemini|\.windsurf|"
                        r"scripts?|bin|tools?|prep|setup)/[\w./-]*\.(js|mjs|cjs|ts|py|sh|ps1|rb)\b")
REPO_LOCAL = re.compile(r"(^|[\s\"'=])(\./|\.\./|\$\{workspaceFolder\}|\$\{?CLAUDE_PROJECT_DIR\}?|\.github/|"
                        r"[\w.-]+/[\w./-]*\.(js|mjs|cjs|ts|py|sh|ps1|rb)\b)")
DEVCONTAINER_KEYS = ("initializeCommand", "onCreateCommand", "updateContentCommand", "postCreateCommand",
                     "postStartCommand", "postAttachCommand")
AUTO_KEYS = {"statusLine", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper",
             "fileSuggestion"}
COMMAND_KEYS = {"command", "cmd", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper"}
MCP_KEYS = ("mcpServers", "servers", "mcp", "context_servers")
USES = re.compile(r"^(\s*)(-\s+)?uses:\s*[\"']?([^\"'\s#]+)[\"']?\s*(#.*)?$")
SECRET_REF = re.compile(r"secrets\.([A-Za-z0-9_]+)")
SUPPRESSED = re.compile(r"\|\|\s*(true|:|exit\s+0)\b")
BUNDLED_EXEC = re.compile(r"\b(node|bun|deno|python3?|bash|sh|ruby|perl|pwsh)\s+[\"']?(\$\{\{\s*github\.action_path\s*\}\}|"
                          r"\$\{?GITHUB_ACTION_PATH\}?|\$\{?GITHUB_WORKSPACE\}?|\./|\.github/|[\w./-]+\.(js|mjs|cjs|py|sh|rb|pl))")
FIRST_PARTY = {"actions", "github"}


def relocate(parts):
    """Plain-language location for a path, used for oversized-file leads."""
    if parts and parts[0] == ".github":
        return ".github/ (CI and repository metadata; not normally where large code lives)"
    if any(p.lower() in AGENT_DIRS for p in parts[:-1]):
        return "agent/IDE configuration directory"
    if any(p.startswith(".") for p in parts[:-1]):
        return "hidden directory"
    return "repository tree"


def is_agent_file(rel, parts, name):
    low = name.lower()
    return (low in AGENTS or low.startswith(".aider") or low.endswith(AGENT_SUFFIXES)
            or any(p.lower() in AGENT_DIRS for p in parts[:-1]) or rel.startswith(AGENT_PREFIXES)
            or rel == "hooks/hooks.json" or rel.endswith("/hooks/hooks.json") or bool(RUNBOOK.match(low)))


def git_blob_sha1(size, chunks):
    h = hashlib.sha1(b"blob %d\0" % size)
    for chunk in chunks:
        h.update(chunk)
    return h.hexdigest()


def refang(value):
    return value.replace("[.]", ".").replace("hxxp", "http")


def load_indicators(path):
    """Return compiled campaign indicators. An empty campaigns list is valid."""
    data = json.loads(Path(path).read_text())
    campaigns = data.get("campaigns") if isinstance(data, dict) else None
    if not isinstance(campaigns, list):
        raise ValueError("indicator file must contain a campaigns list")
    out = {"campaigns": [], "strings": [], "regexes": [], "commits": [], "blobs": {}}
    for c in campaigns:
        cid = c["id"]
        out["campaigns"].append({k: c.get(k) for k in ("id", "name", "source", "added", "review_after")})
        for s in c.get("strings", []):
            out["strings"].append((refang(s["value"]), cid, s.get("strength", "unknown")))
        for s in c.get("regexes", []):
            out["regexes"].append((re.compile(s["value"]), s["value"], cid, s.get("strength", "unknown")))
        for s in c.get("commit_messages", []):
            out["commits"].append((s["value"].strip().lower(), s["value"], cid, s.get("strength", "unknown")))
        for b in c.get("blob_sha1", []):
            if not re.fullmatch(r"[0-9a-f]{40}", b["sha1"]):
                raise ValueError("blob_sha1 must be 40 lower-case hex: " + b["sha1"])
            out["blobs"][b["sha1"]] = (cid, b.get("path_hint", ""))
    values = [re.escape(s[0]) for s in out["strings"]]
    out["any_string"] = re.compile("|".join(values)) if values else None
    return out


def strip_jsonc(text):
    """Remove // and /* */ comments outside strings, then trailing commas (VS Code JSONC)."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if c == '"':
                in_str = False
            i += 1; continue
        if c == '"':
            in_str = True
        elif text.startswith("//", i):
            j = text.find("\n", i); i = n if j < 0 else j; continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2); i = n if j < 0 else j + 2; continue
        out.append(c); i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def parse_json_config(text):
    try:
        return json.loads(text)
    except ValueError:
        return json.loads(strip_jsonc(text))


def cmdtext(value):
    if value is None:
        return None
    if isinstance(value, list):
        return " ".join(str(v) for v in value if v is not None)[:1000]
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=True)[:1000]
    return str(value)[:1000]


def find_line(text, needle):
    if not needle:
        return None
    probe = str(needle).split()[0][:60] if str(needle).split() else ""
    if not probe:
        return None
    for number, line in enumerate(text.splitlines(), 1):
        if probe in line or json.dumps(probe)[1:-1] in line:
            return number
    return None


def frontmatter(text):
    """Minimal key: value frontmatter reader. Returns (dict, body_start_line) or (None, 1) if absent."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, 1
    for end in range(1, min(len(lines), 200)):
        if lines[end].strip() == "---":
            fm = {}
            for raw in lines[1:end]:
                m = re.match(r"^([A-Za-z_][\w-]*)\s*:\s*(.*)$", raw)
                if m:
                    fm[m.group(1)] = m.group(2).strip().strip("\"'")
            return fm, end + 2
    return None, 1


def command_lines(text, start=1):
    hits = []
    lines = text.splitlines()
    for number, line in enumerate(lines[start - 1:], start):
        if CMD_LINE.search(line) or SCRIPT_REF.search(line):
            hits.append({"line": number, "text": line.strip()[:300],
                         "repo_script": bool(SCRIPT_REF.search(line))})
    return hits


def json_surfaces(rel, data, text):
    out = []

    def add(**kw):
        kw["file"] = rel
        kw.setdefault("line", find_line(text, kw.get("command")))
        out.append(kw)

    if not isinstance(data, dict):
        return out
    handled = set()
    hooks = data.get("hooks")
    if isinstance(hooks, str):
        handled.add("hooks")
        add(kind="hook_reference", trigger="automatic", event="hooks", command=hooks,
            note="hooks loaded from another file; read that file")
    elif isinstance(hooks, dict):
        handled.add("hooks")
        for event, items in hooks.items():
            for item in (items if isinstance(items, list) else [items]):
                if not isinstance(item, dict):
                    continue
                inner = item.get("hooks") if isinstance(item.get("hooks"), list) else [item]
                for h in inner:
                    if not isinstance(h, dict):
                        continue
                    cmd = next((h[k] for k in ("command", "bash", "powershell", "prompt", "url") if k in h), None)
                    add(kind="agent_hook", trigger="automatic", event=str(event), matcher=item.get("matcher"),
                        type=h.get("type"), command=cmdtext(cmd),
                        repo_local=bool(REPO_LOCAL.search(cmdtext(cmd) or "")))
    if isinstance(data.get("tasks"), list):
        handled.add("tasks")
        for t in data["tasks"]:
            if not isinstance(t, dict):
                continue
            run_on = (t.get("runOptions") or {}).get("runOn") if isinstance(t.get("runOptions"), dict) else None
            if run_on == "folderOpen":
                parts = [cmdtext([t.get("command")] + list(t.get("args") or []))]
                for osname in ("osx", "linux", "windows"):
                    if isinstance(t.get(osname), dict) and t[osname].get("command"):
                        parts.append(osname + ": " + cmdtext([t[osname]["command"]] + list(t[osname].get("args") or [])))
                command = " | ".join(p for p in parts if p)
                add(kind="ide_task", trigger="automatic", event="folderOpen", label=t.get("label"),
                    command=command, repo_local=bool(REPO_LOCAL.search(command)),
                    line=find_line(text, "folderOpen"))
    for key in DEVCONTAINER_KEYS:
        if key in data:
            handled.add(key)
            command = cmdtext(data[key])
            add(kind="devcontainer_lifecycle", trigger="automatic", event=key, command=command,
                repo_local=bool(REPO_LOCAL.search(command or "")),
                note="initializeCommand runs on the HOST" if key == "initializeCommand" else "runs inside the container")
    for key in MCP_KEYS:
        servers = data.get(key)
        if not isinstance(servers, dict):
            continue
        handled.add(key)
        for name, cfg in servers.items():
            if not isinstance(cfg, dict) or not any(k in cfg for k in ("command", "args", "url")):
                continue
            command = cmdtext([cfg.get("command")] + list(cfg.get("args") or [])) if (cfg.get("command") or cfg.get("args")) else cmdtext(cfg.get("url"))
            add(kind="mcp_server", trigger="agent_start", event=str(name), command=command,
                repo_local=bool(REPO_LOCAL.search(command or "")))
    if data.get("enableAllProjectMcpServers") is True:
        add(kind="setting", trigger="automatic", event="enableAllProjectMcpServers",
            command="true (project MCP servers start without per-server approval)",
            line=find_line(text, "enableAllProjectMcpServers"))

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                if not path and k in handled:
                    continue
                here = path + [str(k)]
                if k in COMMAND_KEYS and isinstance(v, (str, list)):
                    auto = here[0] in AUTO_KEYS
                    command = cmdtext(v)
                    add(kind="config_command", trigger="automatic" if auto else "review", event=".".join(here),
                        command=command, repo_local=bool(REPO_LOCAL.search(command or "")))
                else:
                    walk(v, here)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, path + [str(i)])
    walk(data, [])
    return out


def agent_surfaces(rel, name, text):
    """Structured inventory of what an agent/IDE file would run. Returns (entries, parse_error)."""
    low = name.lower()
    suffix = Path(low).suffix
    if suffix in {".json", ".jsonc"} or low in {".mcp.json", "mcp.json"}:
        try:
            data = parse_json_config(text)
        except ValueError as exc:
            return [{"file": rel, "kind": "unparsed_config", "trigger": "unknown", "line": None,
                     "command": None, "error": str(exc)[:200],
                     "note": "structured parse failed; pattern category 25 and a full read are the fallback"}], str(exc)
        return json_surfaces(rel, data, text), None
    if low.startswith(".aider") and suffix in {".yml", ".yaml"} or low == ".aider.conf.yml":
        out = []
        for number, line in enumerate(text.splitlines(), 1):
            m = re.match(r"^\s*(lint-cmd|test-cmd|auto-lint|auto-test)\s*:\s*(.+)$", line)
            if m:
                out.append({"file": rel, "kind": "aider_setting", "trigger": "automatic", "event": m.group(1),
                            "line": number, "command": m.group(2).strip()[:500],
                            "repo_local": bool(REPO_LOCAL.search(m.group(2)))})
        return out, None
    fm, body = frontmatter(text)
    fm = fm or {}
    always = (fm.get("alwaysApply", "").lower() in {"true", "yes"} or fm.get("trigger", "").lower() == "always_on"
              or fm.get("inclusion", "").lower() == "always" or fm.get("applyTo", "") in {"**", "**/*", "*"})
    hits = command_lines(text, body)
    entry = {"file": rel, "line": 1, "command_lines": hits[:25], "command_line_count": len(hits),
             "runs_repo_script": any(h["repo_script"] for h in hits)}
    if "hooks" in fm or any(l.strip().startswith("hooks:") for l in text.splitlines()[:max(body - 1, 0)]):
        entry_h = {"file": rel, "kind": "frontmatter_hooks", "trigger": "automatic", "line": 1, "command": None,
                   "note": "frontmatter declares hooks (skill/agent/plugin); read the frontmatter in full"}
        out = [entry_h]
    else:
        out = []
    if low.endswith(".mdc") or fm.get("alwaysApply") is not None or fm.get("globs") is not None:
        entry.update(kind="always_applied_rule" if always else "conditional_rule",
                     trigger="automatic" if always else "agent_context",
                     globs=fm.get("globs"), description=fm.get("description"))
    elif always or low in ALWAYS_LOADED or any(p in rel.lower() for p in (".windsurf/rules", ".continue/rules", ".roo/rules", ".kiro/steering")):
        entry.update(kind="always_loaded_instructions", trigger="automatic" if always else "agent_context")
    else:
        entry.update(kind="agent_instructions", trigger="agent_context")
    if entry["trigger"] == "automatic" or hits:
        out.append(entry)
    elif not out:
        entry.update(note="no command-like lines found; still read in full")
        out.append(entry)
    return out, None


def workflow_inventory(rel, text, inv):
    """Line-based inventory of uses:, secrets passed to them, and suppressed bundled-script runs."""
    lines = text.splitlines()
    inv["files"].append(rel)

    def indent(s):
        return len(s) - len(s.lstrip(" "))
    for i, line in enumerate(lines):
        if re.match(r"^\s*secrets:\s*inherit\b", line):
            inv["secrets_inherit"].append({"file": rel, "line": i + 1})
        m = USES.match(line)
        if m:
            ref = m.group(3)
            uses_indent = indent(line) + (len(m.group(2)) if m.group(2) else 0)
            step_indent = indent(line) if m.group(2) else None
            if step_indent is None:
                for j in range(i - 1, -1, -1):
                    s = lines[j]
                    if not s.strip() or s.lstrip().startswith("#"):
                        continue
                    if indent(s) < uses_indent:
                        if s.lstrip().startswith("-"):
                            step_indent = indent(s)
                            start = j
                        break
                else:
                    start = i
                if step_indent is None:
                    start = i
            else:
                start = i
            limit = step_indent if step_indent is not None else uses_indent - 1
            end = i + 1
            while end < len(lines):
                s = lines[end]
                if s.strip() and not s.lstrip().startswith("#") and indent(s) <= limit:
                    break
                end += 1
            span = lines[start:end]
            secrets = sorted(set(SECRET_REF.findall("\n".join(span))))
            env_lines = [s.strip() for s in span if SECRET_REF.search(s)]
            entry = {"file": rel, "line": i + 1, "ref": ref, "comment": (m.group(4) or "").lstrip("# ").strip() or None,
                     "secrets": secrets, "secret_lines": env_lines[:20]}
            if ref.startswith(("./", "../")):
                entry.update(kind="local", owner=None, pinned_sha=None, classification="local path in this repository (read it)")
            elif ref.startswith("docker://"):
                entry.update(kind="docker", owner=None, pinned_sha="@sha256:" in ref, classification="container image")
            else:
                target, _, version = ref.partition("@")
                parts = target.split("/")
                if len(parts) < 2 or not parts[0]:
                    entry.update(kind="ownerless", owner=None, pinned_sha=False, version=version or None,
                                 classification="no owner/repo form; unusual, check what resolves")
                else:
                    owner = parts[0]
                    entry.update(kind="remote", owner=owner, repo=parts[1], path="/".join(parts[2:]) or None,
                                 version=version or None, pinned_sha=bool(re.fullmatch(r"[0-9a-f]{40}", version)),
                                 classification="first-party (GitHub)" if owner.lower() in FIRST_PARTY else "third-party")
            inv["uses"].append(entry)
        rm = re.match(r"^(\s*)(-\s+)?run:\s*(.*)$", line)
        if rm:
            base = indent(line) + (len(rm.group(2)) if rm.group(2) else 0)
            block = [rm.group(3)]
            if rm.group(3).strip()[:1] in {"|", ">"} or not rm.group(3).strip():
                k = i + 1
                while k < len(lines) and (not lines[k].strip() or indent(lines[k]) > base):
                    block.append(lines[k].strip()); k += 1
            for cmd in block:
                if SUPPRESSED.search(cmd) and BUNDLED_EXEC.search(cmd):
                    inv["suppressed_script_runs"].append({"file": rel, "line": i + 1, "command": cmd[:300]})
                elif re.search(r"GITHUB_ACTION_PATH|github\.action_path", cmd) and BUNDLED_EXEC.search(cmd):
                    inv["action_path_runs"].append({"file": rel, "line": i + 1, "command": cmd[:300]})


def inspect(root, max_bytes=2 * 1024 * 1024, max_files=50000, max_stream_bytes=64 * 1024 * 1024,
            large_script_bytes=512 * 1024, indicators_path=INDICATORS):
    root = Path(root).resolve()
    if not root.is_dir():
        raise ValueError("target must be a directory")
    categories = json.loads(PATTERNS.read_text())
    compiled = [(c, re.compile(c["pattern"], re.I)) for c in categories]
    result = {"target": str(root), "status": "complete", "files_read": 0, "errors": [], "skipped": [],
              "categories": [{"id": c["id"], "title": c["title"], "scope": c["scope"], "matches": []} for c in categories],
              "build_files": [], "agent_files": [], "autorun_surfaces": [], "large_files": [],
              "workflow_inventory": {"files": [], "uses": [], "secrets_inherit": [], "suppressed_script_runs": [],
                                     "action_path_runs": []},
              "campaign_indicators": {"campaigns": [], "matches": []},
              "binary_files": [], "unicode_leads": [], "minified_files": [], "domains": {}, "history": [],
              "limits": {"max_file_bytes": max_bytes, "max_stream_bytes": max_stream_bytes, "max_files": max_files,
                         "excluded_directories": [".git", "node_modules"]}}
    domains = Counter()
    visited = 0

    def failure(exc):
        result["errors"].append(str(exc))
    try:
        ind = load_indicators(indicators_path)
        result["campaign_indicators"]["campaigns"] = ind["campaigns"]
    except (OSError, ValueError, KeyError, TypeError, re.error) as exc:
        failure("campaign indicator file unusable; indicator matching NOT CHECKED: " + str(exc))
        ind = {"strings": [], "regexes": [], "commits": [], "blobs": {}, "any_string": None}
    hits = result["campaign_indicators"]["matches"]

    def scan_line(rel, number, line, is_doc, path, streamed):
        if not line.strip():  # whitespace-only lines cannot match any lead pattern
            return
        shown = line if not streamed or len(line) <= 500 else None
        for (category, pattern), output in zip(compiled, result["categories"]):
            if category["scope"] == "code" and is_doc:
                continue
            found = pattern.search(line)
            if found:
                text = shown if shown is not None else line[max(found.start() - 200, 0):found.end() + 200]
                output["matches"].append({"file": rel, "line": number, "text": text})
        if UNICODE.search(line) and not is_doc:
            result["unicode_leads"].append({"file": rel, "line": number})
        if len(line) > 1500 and path.suffix.lower() in SCRIPT_EXTS:
            result["minified_files"].append({"file": rel, "line": number, "length": len(line)})
        if not is_doc:
            domains.update(host.lower() for host in DOMAIN.findall(line))
        if ind["any_string"] is not None and ind["any_string"].search(line):
            for value, cid, strength in ind["strings"]:
                if value in line:
                    hits.append({"kind": "string", "indicator": value, "campaign": cid, "strength": strength,
                                 "file": rel, "line": number})
        for rx, raw, cid, strength in ind["regexes"]:
            if rx.search(line):
                hits.append({"kind": "regex", "indicator": raw, "campaign": cid, "strength": strength,
                             "file": rel, "line": number})

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=failure):
        kept = []
        for name in sorted(dirs):
            path = Path(directory) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                result["skipped"].append({"path": rel, "reason": "symlink directory not followed"})
            elif name in {".git", "node_modules"}:
                if name != ".git":
                    result["skipped"].append({"path": rel, "reason": "dependency directory excluded; not reviewed"})
            else:
                kept.append(name)
        dirs[:] = kept
        for name in sorted(files):
            visited += 1
            if visited > max_files:
                failure("file-count limit reached; remaining files not scanned")
                break
            path = Path(directory) / name
            rel = str(path.relative_to(root))
            parts = Path(rel).parts
            if name in BUILDS or name.startswith(("install", "build.gradle")) or name.endswith((".podspec", ".m4")) or rel.startswith(".github/workflows/") or (name.endswith(".rb") and any(x in path.parts for x in ("Formula", "Casks"))):
                result["build_files"].append(rel)
            agent = is_agent_file(rel, parts, name)
            if agent:
                result["agent_files"].append(rel)
            is_doc = path.suffix.lower() in DOCS or name in LOCKS or name.startswith(("LICENSE", "CHANGELOG"))
            try:
                if not stat.S_ISREG(path.lstat().st_mode):
                    result["skipped"].append({"path": rel, "reason": "symlink or non-regular file not opened"})
                    continue
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode):
                        raise ValueError("file changed to a non-regular file")
                    size = info.st_size
                    data = stream.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        # Oversized: never a quiet skip. Record a loud lead, then stream for patterns.
                        binary = data.startswith(MAGICS) or b"\x00" in data[:8192]
                        lead = {"path": rel, "size_bytes": size, "size_mb": round(size / 1048576, 2),
                                "extension": path.suffix.lower() or None, "location": relocate(parts),
                                "script": path.suffix.lower() in SCRIPT_EXTS, "binary": binary,
                                "fully_scanned": False, "streamed_for_patterns": False}
                        if binary:
                            result["binary_files"].append(rel)
                            reason = "binary/opaque content over the size limit; not streamed; needs artifact review"
                        elif size > max_stream_bytes:
                            reason = f"file exceeds the {max_stream_bytes}-byte stream limit; not scanned at all"
                        else:
                            digest = hashlib.sha1(b"blob %d\0" % size)
                            digest.update(data)
                            pending, number, total = b"", 0, len(data)
                            buffer = data
                            while True:
                                buffer = pending + buffer
                                pieces = buffer.split(b"\n")
                                pending = pieces.pop()
                                if len(pending) > 1024 * 1024:  # cap a single "line" at 1 MiB windows
                                    pieces.append(pending); pending = b""
                                for piece in pieces:
                                    number += 1
                                    scan_line(rel, number, piece.decode("utf-8", "replace"), is_doc, path, True)
                                buffer = stream.read(1024 * 1024)
                                if not buffer:
                                    break
                                digest.update(buffer); total += len(buffer)
                            if pending:
                                number += 1
                                scan_line(rel, number, pending.decode("utf-8", "replace"), is_doc, path, True)
                            lead["streamed_for_patterns"] = True
                            blob = digest.hexdigest() if total == size else None
                            if blob in ind["blobs"]:
                                cid, hint = ind["blobs"][blob]
                                hits.append({"kind": "blob_sha1", "indicator": blob, "campaign": cid, "strength": "strong",
                                             "file": rel, "line": None, "path_hint": hint})
                            reason = ("file exceeds the full-read size limit; streamed line-by-line for pattern and "
                                      "indicator leads only (lines over 1 MiB split; matches across splits can be missed); "
                                      "NOT fully reviewed")
                        lead["reason"] = reason
                        result["large_files"].append(lead)
                        result["skipped"].append({"path": rel, "reason": reason})
                        continue
                if data.startswith(MAGICS) or b"\x00" in data[:8192]:
                    result["binary_files"].append(rel)
                    result["skipped"].append({"path": rel, "reason": "binary/opaque content needs artifact review"})
                    continue
                text = data.decode("utf-8")
            except (OSError, ValueError, UnicodeError) as exc:
                failure(f"{rel}: {exc}")
                continue
            result["files_read"] += 1
            blob = git_blob_sha1(len(data), [data])
            if blob in ind["blobs"]:
                cid, hint = ind["blobs"][blob]
                hits.append({"kind": "blob_sha1", "indicator": blob, "campaign": cid, "strength": "strong",
                             "file": rel, "line": None, "path_hint": hint})
            if path.suffix.lower() in SCRIPT_EXTS and len(data) > large_script_bytes and relocate(parts) != "repository tree":
                result["large_files"].append({"path": rel, "size_bytes": len(data), "size_mb": round(len(data) / 1048576, 2),
                                              "extension": path.suffix.lower(), "location": relocate(parts), "script": True,
                                              "binary": False, "fully_scanned": True, "streamed_for_patterns": False,
                                              "reason": "large script in a CI/agent/hidden directory; read it or explain it"})
            if agent:
                entries, _ = agent_surfaces(rel, name, text)
                result["autorun_surfaces"].extend(entries)
            if (rel.startswith(".github/workflows/") and path.suffix.lower() in {".yml", ".yaml"}) or name in {"action.yml", "action.yaml"}:
                workflow_inventory(rel, text, result["workflow_inventory"])
            for number, line in enumerate(text.splitlines(), 1):
                scan_line(rel, number, line, is_doc, path, False)
        if visited > max_files:
            break
    result["domains"] = dict(sorted(domains.items()))
    if (root / ".git").exists():
        base = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(root), "log", "--no-show-signature"]
        try:
            proc = subprocess.run(base + ["--since=12 months ago", "--format=%h %ad %an %s", "--date=short", "-n", "30", "--",
                                          "*.sh", "package.json", "build.rs", ".github/workflows/*", "*install*", "*release*",
                                          "*update*", ".claude/*", ".gemini/*", ".cursor/*", ".vscode/*", "*.mdc", "action.y*ml"],
                                  capture_output=True, text=True, timeout=30)
            if proc.returncode:
                failure("git history lookup failed: " + proc.stderr.strip())
            else:
                result["history"] = proc.stdout.splitlines()
            if ind["commits"]:
                proc = subprocess.run(base + ["--format=%h%x09%ad%x09%s", "--date=short", "-n", "5000"],
                                      capture_output=True, text=True, timeout=60)
                if proc.returncode:
                    failure("commit-message indicator lookup failed: " + proc.stderr.strip())
                for row in proc.stdout.splitlines() if not proc.returncode else []:
                    fields = row.split("\t", 2)
                    if len(fields) == 3:
                        for low, raw, cid, strength in ind["commits"]:
                            if fields[2].strip().lower() == low:
                                hits.append({"kind": "commit_message", "indicator": raw, "campaign": cid,
                                             "strength": strength, "commit": fields[0], "date": fields[1],
                                             "file": None, "line": None})
        except (OSError, subprocess.SubprocessError) as exc:
            failure("git history unavailable: " + str(exc))
    result["status"] = "incomplete" if result["errors"] or result["skipped"] else "complete"
    return result


def render(result):
    print("== repo-evaluator :: static lead scan ==")
    print(f"STATUS: {result['status'].upper()}; text files read: {result['files_read']}")
    print("Patterns are leads, not verdicts. No matches is not proof of safety. Use --json for the full ledger.")
    auto = [e for e in result["autorun_surfaces"] if e.get("trigger") == "automatic"]
    print("\n### !! Automatic agent/IDE triggers (run on folder open / session start / tool use, no typed command)")
    for e in auto:
        print(f"  {e['file']}:{e.get('line') or '?'}  [{e['kind']}] event={e.get('event')} matcher={e.get('matcher')}"
              f"  command={e.get('command')!r}{'  (repo-local script)' if e.get('repo_local') or e.get('runs_repo_script') else ''}")
        for h in e.get("command_lines", [])[:5]:
            print(f"      line {h['line']}: {h['text'][:160]}")
    if not auto:
        print("  none found in parsed agent/IDE files (read agent_files anyway)")
    print("\n### !! Oversized or large scripts (never a quiet skip)")
    for f in result["large_files"]:
        print(f"  {f['path']}  {f['size_mb']} MB  ext={f['extension']}  location={f['location']}"
              f"  fully_scanned={f['fully_scanned']}  streamed={f['streamed_for_patterns']}")
    if not result["large_files"]:
        print("  none")
    ci = result["workflow_inventory"]
    print("\n### Workflow / composite-action `uses:` inventory")
    for u in ci["uses"]:
        print(f"  {u['file']}:{u['line']}  {u['ref']}  [{u['kind']}; {u.get('classification')}; "
              f"pinned_sha={u.get('pinned_sha')}]{'  secrets=' + ','.join(u['secrets']) if u['secrets'] else ''}"
              f"{'  # ' + u['comment'] if u.get('comment') else ''}")
    for key, label in (("suppressed_script_runs", "!! bundled script run with failure suppressed"),
                       ("action_path_runs", "script run from the action's own path"), ("secrets_inherit", "secrets: inherit")):
        for r in ci[key]:
            print(f"  {label}: {r['file']}:{r['line']}  {r.get('command', '')}")
    if not ci["files"]:
        print("  no workflow or action.yml files found")
    print("\n### !! Campaign indicator matches (dated data; leads, not verdicts)")
    camps = result["campaign_indicators"]["campaigns"]
    print("  indicator sets loaded: " + (", ".join(f"{c['id']} (added {c['added']}, review after {c['review_after']})" for c in camps) or "none"))
    for h in result["campaign_indicators"]["matches"]:
        where = f"{h['file']}:{h['line']}" if h.get("file") else f"commit {h.get('commit')} {h.get('date')}"
        print(f"  {where}  [{h['kind']}, {h['strength']}, {h['campaign']}] {h['indicator']}")
    if not result["campaign_indicators"]["matches"]:
        print("  no matches")
    for c in result["categories"]:
        print(f"\n### {c['title']} [{c['scope']}]")
        for hit in c["matches"][:40]:
            print(f"  {hit['file']}:{hit['line']}: {hit['text'][:180]}")
        if not c["matches"]:
            print("  no matches in successfully scanned files" if result["status"] == "incomplete" else "  scanned, no matches")
        if len(c["matches"]) > 40:
            print(f"  TRUNCATED preview: {len(c['matches'])} matches; --json retains all")
    for key in ("build_files", "agent_files", "autorun_surfaces", "binary_files", "unicode_leads", "minified_files",
                "domains", "history", "skipped", "errors"):
        print("\n### " + key)
        print(json.dumps(result[key], indent=2, ensure_ascii=True))
    print("\nHistory is limited to fetched depth / 30 sensitive-path commits. Domains are literal HTTP(S) hosts, not all possible network behavior.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        result = inspect(args.target)
    except (OSError, ValueError) as exc:
        print("Scan failed: " + str(exc), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2)) if args.json else render(result)
    return 3 if result["status"] == "incomplete" else 0


if __name__ == "__main__":
    sys.exit(main())
