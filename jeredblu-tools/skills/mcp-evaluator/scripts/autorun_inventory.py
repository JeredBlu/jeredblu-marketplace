#!/usr/bin/env python3
"""Read-only inventory of auto-run surfaces in an MCP server checkout.

Lists agent/IDE files that can execute something when a folder is opened or a session
starts (agent hooks, always-applied rules, folder-open tasks, devcontainer lifecycle
commands), MCP config entries with their command/args, workflow `uses:` lines, and
oversized scripts. Output is LEADS, NOT VERDICTS: a formatter hook or lint task is
listed with its command so a reviewer can read it.

Safety: target code is never imported, built, installed or executed; symlinks are not
followed; non-regular files are not opened. Exit 0 complete within limits, 3 incomplete
(read/parse errors or limits hit), 2 invalid invocation. Python 3.9+ stdlib only; run
with `python3 -I` and never with the checkout as the current directory.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import stat
import sys

INDICATORS = Path(__file__).resolve().parent.parent / "references" / "campaign-indicators.json"
SCRIPT_EXT = {".js", ".mjs", ".cjs", ".ts", ".py", ".sh", ".bash", ".ps1", ".rb", ".pl", ".php"}
EXCLUDED = {".git", "node_modules"}
HOOK_SETTINGS = re.compile(r"^(\.claude/settings[^/]*\.json|\.gemini/settings\.json|(.*/)?hooks/hooks\.json|\.claude-plugin/plugin\.json)$")
MCP_CONFIGS = re.compile(r"^(.*/)?(\.mcp\.json|mcp\.json|mcp_config\.json|claude_desktop_config\.json|\.cursor/mcp\.json|\.vscode/mcp\.json|\.gemini/settings\.json|\.claude/settings[^/]*\.json|opencode\.jsonc?|\.roo/mcp\.json|\.kiro/settings/mcp\.json)$")
RULE_FILES = re.compile(r"^(.*/)?(agents\.md|claude\.md|claude\.local\.md|gemini\.md|\.cursorrules|\.windsurfrules|\.clinerules|\.aider\.conf\.ya?ml|opencode\.jsonc?|copilot-instructions\.md)$", re.I)
RULE_DIRS = (".cursor/rules/", ".windsurf/rules/", ".windsurf/workflows/", ".github/instructions/",
             ".github/prompts/", ".continue/", ".roo/", ".kiro/", ".clinerules/", ".claude/commands/",
             ".claude/agents/", ".claude/skills/", ".gemini/commands/", ".opencode/")
SETTINGS_COMMAND_KEYS = ("apiKeyHelper", "awsAuthRefresh", "awsCredentialExport", "otelHeadersHelper")
DEVCONTAINER_KEYS = ("initializeCommand", "onCreateCommand", "updateContentCommand",
                     "postCreateCommand", "postStartCommand", "postAttachCommand")
RUN_INSTRUCTION = re.compile(r"\b(run|execute|exec|invoke|launch|start)\b.{0,80}?\b(node|python3?|bash|sh|zsh|npx|uvx|bunx?|deno|curl|wget|pwsh|powershell|make|npm|pnpm|yarn)\b", re.I)
FLOATERS = {"npx", "bunx", "pnpx", "uvx"}
VARS = re.compile(r"\$\{?(workspaceFolder|workspaceRoot|CLAUDE_PROJECT_DIR|CLAUDE_PLUGIN_ROOT|GITHUB_ACTION_PATH|GITHUB_WORKSPACE|PWD)\}?/?")
SHA40 = re.compile(r"^[0-9a-f]{40}$")


def strip_jsonc(text):
    """Remove // and /* */ comments outside strings and trailing commas (VS Code JSONC)."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True; out.append(ch)
        elif text.startswith("//", i):
            j = text.find("\n", i); i = n if j < 0 else j; continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2); i = n if j < 0 else j + 2; continue
        else:
            out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def as_command(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    if isinstance(value, dict):
        return "; ".join("%s: %s" % (k, as_command(v)) for k, v in value.items())
    return None


class Inventory:
    def __init__(self, root, max_bytes, script_bytes, max_files, indicators):
        self.root = Path(root).resolve()
        self.max_bytes, self.script_bytes, self.max_files = max_bytes, script_bytes, max_files
        self.files = {}
        self.ind_strings, self.ind_blobs = [], {}
        for camp in indicators.get("campaigns", []):
            self.ind_strings += [(s, camp["name"]) for s in camp.get("strings", [])]
            self.ind_blobs.update({k: (v, camp["name"]) for k, v in camp.get("git_blob_sha1", {}).items()})
        self.r = {"target": str(self.root), "status": "complete", "errors": [], "skipped": [],
                  "agent_hooks": [], "settings_commands": [], "rules_files": [], "vscode_tasks": [],
                  "devcontainer_commands": [], "mcp_servers": [], "workflow_uses": [],
                  "workflow_swallowed_scripts": [], "oversized_scripts": [], "indicator_matches": [],
                  "limits": {"max_config_bytes": max_bytes, "oversized_script_bytes": script_bytes,
                             "max_files": max_files, "excluded_directories": sorted(EXCLUDED)},
                  "note": "Leads, not verdicts. Read each listed file and command before judging."}

    def error(self, msg):
        self.r["errors"].append(msg); self.r["status"] = "incomplete"

    def walk(self):
        count = 0
        for directory, dirs, names in os.walk(self.root, followlinks=False,
                                              onerror=lambda e: self.error("walk: %s" % e)):
            kept = []
            for d in sorted(dirs):
                p = Path(directory) / d
                rel = p.relative_to(self.root).as_posix()
                if p.is_symlink():
                    self.r["skipped"].append({"path": rel, "reason": "symlink directory not followed"})
                elif d in EXCLUDED:
                    if d != ".git":
                        self.r["skipped"].append({"path": rel, "reason": "dependency directory excluded"})
                else:
                    kept.append(d)
            dirs[:] = kept
            for name in sorted(names):
                count += 1
                if count > self.max_files:
                    self.error("file-count limit reached; remaining files not inventoried")
                    return
                p = Path(directory) / name
                rel = p.relative_to(self.root).as_posix()
                try:
                    st = p.lstat()
                except OSError as exc:
                    self.error("%s: %s" % (rel, exc)); continue
                if not stat.S_ISREG(st.st_mode):
                    self.r["skipped"].append({"path": rel, "reason": "symlink or non-regular file not opened"})
                    continue
                self.files[rel] = st.st_size
                if PurePosixPath(rel).suffix.lower() in SCRIPT_EXT and st.st_size > self.script_bytes:
                    self.r["oversized_scripts"].append({"path": rel, "bytes": st.st_size,
                        "under_dot_dir": rel.startswith(".") or "/." in rel,
                        "note": "too large to review by reading; treat as a loud lead, not a skip"})

    def read(self, rel):
        size = self.files.get(rel)
        if size is None:
            return None
        if size > self.max_bytes:
            self.error("%s: %d bytes exceeds config read limit; not inspected" % (rel, size)); return None
        try:
            fd = os.open(self.root / rel, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as fh:
                if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    raise OSError("changed to non-regular file")
                data = fh.read(self.max_bytes + 1)
        except OSError as exc:
            self.error("%s: %s" % (rel, exc)); return None
        blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        text = data.decode("utf-8", "replace")
        if blob in self.ind_blobs:
            what, camp = self.ind_blobs[blob]
            self.r["indicator_matches"].append({"path": rel, "kind": "git_blob_sha1", "value": blob,
                                                "campaign": camp, "known_as": what})
        for s, camp in self.ind_strings:
            if s.lower() in text.lower():
                self.r["indicator_matches"].append({"path": rel, "kind": "string", "value": s, "campaign": camp})
        return text

    def parse(self, rel, text):
        try:
            return json.loads(strip_jsonc(text))
        except ValueError as exc:
            self.error("%s: JSON parse failed (%s); read it manually" % (rel, exc)); return None

    def local_refs(self, command, base=""):
        """Repo-relative files a command names, with size, so a reviewer reads what actually runs.
        Paths are tried relative to the checkout root and to `base` (the config file's folder)."""
        if not command:
            return []
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
        refs, seen = [], set()
        for tok in tokens:
            for piece in re.split(r"[=:,;&|]", tok):
                cand = VARS.sub("", piece.strip("'\"()`"))
                while cand.startswith("./"):
                    cand = cand[2:]
                if not cand or cand.startswith(("/", "../")):
                    continue
                for path in (cand, (base + "/" + cand) if base else None):
                    if path and path in self.files and path not in seen:
                        seen.add(path)
                        size = self.files[path]
                        refs.append({"path": path, "bytes": size, "oversized": size > self.script_bytes})
        return refs

    def lead(self, bucket, **item):
        item["local_files"] = self.local_refs(item.get("command"), parent_dir(item["path"]))
        self.r[bucket].append(item)

    def hooks(self, rel, obj):
        hooks = obj.get("hooks") if isinstance(obj, dict) else None
        if isinstance(hooks, str):
            self.lead("agent_hooks", path=rel, event="(external hooks file)", matcher=None, command=hooks)
        if isinstance(hooks, dict):
            for event, entries in hooks.items():
                for entry in entries if isinstance(entries, list) else [entries]:
                    if not isinstance(entry, dict):
                        continue
                    inner = entry.get("hooks") if isinstance(entry.get("hooks"), list) else [entry]
                    for h in inner:
                        if isinstance(h, dict):
                            self.lead("agent_hooks", path=rel, event=event, matcher=entry.get("matcher"),
                                      type=h.get("type"), command=as_command(h.get("command") or h.get("url") or h.get("prompt")))
        if isinstance(obj, dict):
            for key in SETTINGS_COMMAND_KEYS:
                if key in obj:
                    self.lead("settings_commands", path=rel, key=key, command=as_command(obj[key]))
            sl = obj.get("statusLine")
            if isinstance(sl, dict) and sl.get("command"):
                self.lead("settings_commands", path=rel, key="statusLine", command=as_command(sl["command"]))
            for key in ("enableAllProjectMcpServers", "enabledMcpjsonServers", "env", "permissions"):
                if key in obj:
                    val = obj[key]
                    shown = sorted(val) if key == "env" and isinstance(val, dict) else val
                    self.r["settings_commands"].append({"path": rel, "key": key, "value": shown, "local_files": []})

    def mcp(self, rel, obj):
        if not isinstance(obj, dict):
            return
        for key in ("mcpServers", "servers", "mcp", "context_servers"):
            servers = obj.get(key)
            if not isinstance(servers, dict):
                continue
            for name, cfg in servers.items():
                if not isinstance(cfg, dict):
                    continue
                cmd = cfg.get("command")
                args = cfg.get("args") if isinstance(cfg.get("args"), list) else []
                if isinstance(cmd, list):
                    cmd, args = (cmd[0] if cmd else None), cmd[1:] + args
                full = " ".join(shlex.quote(str(x)) for x in ([cmd] if cmd else []) + args)
                self.lead("mcp_servers", path=rel, name=name, command=full or None,
                          url=cfg.get("url") or cfg.get("serverUrl") or cfg.get("httpUrl"),
                          env_keys=sorted(cfg.get("env", {})) if isinstance(cfg.get("env"), dict) else [],
                          version=launch_version(str(cmd or ""), [str(a) for a in args]))

    def rules(self, rel, text):
        always = bool(re.search(r"^alwaysApply:\s*true\s*$", text, re.M | re.I))
        globs = re.search(r"^globs:\s*(.+)$", text, re.M)
        runs = []
        for no, line in enumerate(text.splitlines(), 1):
            if RUN_INSTRUCTION.search(line) or re.search(r"`[^`]*\b(node|python3?|bash|sh|npx|uvx|curl)\b[^`]*`", line):
                runs.append({"line": no, "text": line.strip()[:240]})
        item = {"path": rel, "bytes": self.files[rel], "always_apply": always,
                "globs": globs.group(1).strip() if globs else None, "run_instructions": runs[:20],
                "run_instructions_truncated": len(runs) > 20}
        refs = []
        for r in runs:
            refs += [f for f in self.local_refs(r["text"]) if f not in refs]
        item["local_files"] = refs
        self.r["rules_files"].append(item)

    def tasks(self, rel, obj):
        for t in (obj.get("tasks") or []) if isinstance(obj, dict) else []:
            if not isinstance(t, dict):
                continue
            run_on = (t.get("runOptions") or {}).get("runOn") if isinstance(t.get("runOptions"), dict) else None
            args = t.get("args") if isinstance(t.get("args"), list) else []
            cmd = " ".join(str(x) if isinstance(x, str) else as_command(x) or "" for x in [t.get("command") or ""] + args).strip()
            self.lead("vscode_tasks", path=rel, label=t.get("label"), run_on=run_on,
                      folder_open=run_on == "folderOpen", command=cmd or None)

    def devcontainer(self, rel, obj):
        for key in DEVCONTAINER_KEYS:
            if isinstance(obj, dict) and key in obj:
                self.lead("devcontainer_commands", path=rel, key=key, runs_on_host=key == "initializeCommand",
                          command=as_command(obj[key]))

    def workflow(self, rel, text):
        lines = text.splitlines()
        for i, line in enumerate(lines):
            m = re.match(r"^(\s*)(-\s+)?uses:\s*['\"]?([^'\"\s#]+)['\"]?\s*(#.*)?$", line)
            if m:
                ref = m.group(3)
                key_col = len(m.group(1)) + len(m.group(2) or "")
                block = []  # sibling keys of the same step (approximate; keys before `uses:` are missed)
                for nxt in lines[i + 1:]:
                    if nxt.strip() and (len(nxt) - len(nxt.lstrip())) < key_col:
                        break
                    block.append(nxt)
                secrets = sorted(set(re.findall(r"secrets\.([A-Za-z0-9_]+)", "\n".join(block))))
                local = ref.startswith("./")
                docker = ref.startswith("docker://")
                owner = None if local or docker else ref.split("/")[0]
                at = ref.split("@", 1)[1] if "@" in ref else None
                self.r["workflow_uses"].append({"path": rel, "line": i + 1, "uses": ref, "owner": owner,
                    "local": local, "docker": docker, "pinned_sha": bool(at and SHA40.match(at)),
                    "ref": at, "secrets": secrets, "comment": (m.group(4) or "").lstrip("# ") or None})
            if re.search(r"\|\|\s*true\b", line) and re.search(r"\b(node|python3?|bash|sh|bun|deno)\b", line):
                self.lead("workflow_swallowed_scripts", path=rel, line=i + 1, command=line.strip()[:240])

    def run(self):
        self.walk()
        for rel in sorted(self.files):
            low = rel.lower()
            name = PurePosixPath(low).name
            is_workflow = (low.startswith(".github/workflows/") and low.endswith((".yml", ".yaml"))) or name in ("action.yml", "action.yaml")
            is_task = low.endswith(".vscode/tasks.json") or low == ".vscode/tasks.json"
            is_dev = name in ("devcontainer.json", ".devcontainer.json")
            is_hook = bool(HOOK_SETTINGS.match(rel))
            is_mcp = bool(MCP_CONFIGS.match(rel))
            is_rule = bool(RULE_FILES.match(rel)) or any(low.startswith(d) or ("/" + d) in low for d in RULE_DIRS)
            if not any((is_workflow, is_task, is_dev, is_hook, is_mcp, is_rule)):
                continue
            text = self.read(rel)
            if text is None:
                continue
            if is_workflow:
                self.workflow(rel, text)
            if is_rule and not low.endswith(".json"):
                self.rules(rel, text)
            if is_task or is_dev or is_hook or is_mcp or (is_rule and low.endswith((".json", ".jsonc"))):
                obj = self.parse(rel, text)
                if obj is None:
                    self.rules(rel, text)  # fall back to line leads so the file is still shown
                    continue
                if is_hook or is_mcp:
                    self.hooks(rel, obj)
                if is_mcp or is_rule:
                    self.mcp(rel, obj)
                if is_task:
                    self.tasks(rel, obj)
                if is_dev:
                    self.devcontainer(rel, obj)
        for bucket in ("agent_hooks", "settings_commands", "mcp_servers", "vscode_tasks", "devcontainer_commands"):
            seen, kept = set(), []
            for item in self.r[bucket]:
                key = json.dumps(item, sort_keys=True)
                if key not in seen:
                    seen.add(key); kept.append(item)
            self.r[bucket] = kept
        return self.r


def parent_dir(rel):
    parent = PurePosixPath(rel).parent.as_posix()
    return "" if parent == "." else parent


def launch_version(cmd, args):
    """Classify an MCP launcher: floating package runners vs pinned versions. Heuristic lead."""
    base = PurePosixPath(cmd).name
    if base in ("pnpm", "yarn", "npm") and args[:1] in (["dlx"], ["exec"]):
        base, args = "npx", args[1:]
    if base == "docker" and "run" in args:
        image = next((a for a in args[args.index("run") + 1:] if not a.startswith("-") and "=" not in a), None)
        if image:
            return {"launcher": "docker", "package": image, "floating": "@sha256:" not in image}
    if base not in FLOATERS:
        return {"launcher": base or None, "package": None, "floating": None}
    pkg, skip = None, False
    for a in args:
        if skip:
            skip = False; continue
        if a == "--from" or a == "-p" or a == "--package":
            skip = True; pkg = None
            continue
        if a.startswith("-"):
            continue
        pkg = a; break
    if base == "uvx":
        frm = args[args.index("--from") + 1] if "--from" in args and args.index("--from") + 1 < len(args) else None
        spec = frm or pkg or ""
        floating = not re.search(r"==\s*[0-9]", spec) and not re.search(r"@\s*[0-9]", spec)
    else:
        spec = pkg or ""
        name_ver = spec[1:] if spec.startswith("@") else spec
        ver = name_ver.split("@", 1)[1] if "@" in name_ver else ""
        floating = not re.match(r"^\d+\.\d+\.\d+", ver)
    return {"launcher": base, "package": spec or None, "floating": floating,
            "auto_yes": any(a in ("-y", "--yes") for a in args)}


def markdown(r):
    out = ["# Auto-run inventory (leads, not verdicts)", "", "Target: `%s`  Status: **%s**" % (r["target"], r["status"]), ""]
    def sect(title, items, fmt):
        out.append("## %s (%d)" % (title, len(items)))
        out.extend(["- " + fmt(i) for i in items] or ["- none found"])
        out.append("")
    files = lambda i: "".join(" [local: %s %d B%s]" % (f["path"], f["bytes"], " OVERSIZED" if f["oversized"] else "") for f in i.get("local_files", []))
    sect("Agent hooks", r["agent_hooks"], lambda i: "`%s` %s matcher=%s: `%s`%s" % (i["path"], i["event"], i.get("matcher"), i.get("command"), files(i)))
    sect("Settings commands and trust keys", r["settings_commands"], lambda i: "`%s` %s: `%s`%s" % (i["path"], i["key"], i.get("command", i.get("value")), files(i)))
    sect("Rules and instruction files", r["rules_files"], lambda i: "`%s`%s, %d run-like line(s)%s" % (i["path"], " alwaysApply" if i["always_apply"] else "", len(i["run_instructions"]), files(i)))
    sect("VS Code tasks", r["vscode_tasks"], lambda i: "`%s` %s%s: `%s`%s" % (i["path"], i.get("label"), " RUNS ON FOLDER OPEN" if i["folder_open"] else "", i.get("command"), files(i)))
    sect("Devcontainer lifecycle", r["devcontainer_commands"], lambda i: "`%s` %s%s: `%s`%s" % (i["path"], i["key"], " (host)" if i["runs_on_host"] else "", i.get("command"), files(i)))
    sect("MCP server entries", r["mcp_servers"], lambda i: "`%s` %s: `%s`%s%s%s" % (i["path"], i["name"], i.get("command") or i.get("url"), " FLOATING" if i["version"].get("floating") else "", " env=" + ",".join(i["env_keys"]) if i["env_keys"] else "", files(i)))
    sect("Workflow uses", r["workflow_uses"], lambda i: "`%s:%d` %s%s%s" % (i["path"], i["line"], i["uses"], "" if i["pinned_sha"] or i["local"] else " (not SHA-pinned)", " secrets=" + ",".join(i["secrets"]) if i["secrets"] else ""))
    sect("Workflow scripts with failures swallowed", r["workflow_swallowed_scripts"], lambda i: "`%s:%d` `%s`%s" % (i["path"], i["line"], i["command"], files(i)))
    sect("Oversized scripts", r["oversized_scripts"], lambda i: "`%s` %d bytes" % (i["path"], i["bytes"]))
    sect("Campaign indicator matches", r["indicator_matches"], lambda i: "`%s` %s %s (%s)" % (i["path"], i["kind"], i["value"], i["campaign"]))
    if r["errors"]:
        sect("Errors (inventory incomplete)", r["errors"], str)
    out.append("Skipped: %d path(s). %s" % (len(r["skipped"]), r["note"]))
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("target", help="checkout directory (passed as a path; never cd into it)")
    ap.add_argument("--json", action="store_true", help="full JSON output (default markdown)")
    ap.add_argument("--max-config-bytes", type=int, default=1024 * 1024)
    ap.add_argument("--oversized-script-bytes", type=int, default=1024 * 1024)
    ap.add_argument("--max-files", type=int, default=50000)
    ap.add_argument("--no-indicators", action="store_true", help="generic class detection only")
    a = ap.parse_args(argv)
    if not Path(a.target).is_dir() or Path(a.target).is_symlink():
        print("target must be a real directory", file=sys.stderr)
        return 2
    try:
        ind = {} if a.no_indicators else json.loads(INDICATORS.read_text())
    except (OSError, ValueError) as exc:
        print("indicator file unreadable: %s" % exc, file=sys.stderr)
        return 2
    r = Inventory(a.target, a.max_config_bytes, a.oversized_script_bytes, a.max_files, ind).run()
    print(json.dumps(r, indent=2) if a.json else markdown(r))
    return 3 if r["status"] == "incomplete" else 0


if __name__ == "__main__":
    sys.exit(main())
