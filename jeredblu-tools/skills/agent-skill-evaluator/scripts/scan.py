#!/usr/bin/env python3
"""Single-pass, bounded static scan. Matches are leads, not judgments.

Three lead sources, all read-only:
  * line patterns from references/scan-patterns.json;
  * structural parsing of agent/IDE auto-run surfaces (hooks, always-applied
    rules, folder-open tasks, devcontainer lifecycle, MCP launch entries), each
    reported with its event, matcher and command;
  * opaque/oversized/hidden bundled code and the dated campaign indicator list
    in references/campaign-indicators.json (prunable; detection works without it).

No target files are executed/imported. Symlinks and special files are not read.
Exit 0: completed scan; 3: explicit coverage gaps; 2: invalid input.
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

REFS = Path(__file__).resolve().parent.parent / 'references'
PATTERNS = REFS / 'scan-patterns.json'
INDICATORS = REFS / 'campaign-indicators.json'

AUTORUN = 'Auto-run surface (structural: hooks / rules / tasks / MCP)'
OPAQUE = 'Opaque / oversized / hidden bundled code'
INDICATOR = 'Campaign indicator (dated list; may be stale)'
PRIORITY = (AUTORUN, OPAQUE, INDICATOR)

SCRIPT_EXT = {'.js', '.mjs', '.cjs', '.ts', '.mts', '.cts', '.jsx', '.tsx', '.py', '.sh', '.bash', '.zsh',
              '.ps1', '.psm1', '.bat', '.cmd', '.rb', '.pl', '.php', '.lua', '.vbs', '.wasm'}
CODE_DIR_OK = {'.claude-plugin'}  # manifest dir; scripts there are still odd but rare
NATIVE_MAGIC = (b'\x7fELF', b'MZ', b'\xfe\xed\xfa\xce', b'\xfe\xed\xfa\xcf', b'\xce\xfa\xed\xfe',
                b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\x00asm')
RULE_FILES = {'.cursorrules', '.windsurfrules', '.clinerules', 'agents.md', 'claude.md', 'claude.local.md',
              'gemini.md', 'copilot-instructions.md', '.aider.conf.yml', '.aider.conf.yaml', '.roomodes'}
RULE_DIRS = ('.cursor/rules', '.windsurf/rules', '.windsurf/workflows', '.clinerules', '.roo', '.kiro',
             '.continue', '.github/instructions', '.junie', '.trae/rules', '.amazonq/rules', '.augment')
DEVCONTAINER_KEYS = ('initializeCommand', 'onCreateCommand', 'updateContentCommand', 'postCreateCommand',
                     'postStartCommand', 'postAttachCommand')
SETTINGS_COMMAND_KEYS = ('apiKeyHelper', 'awsAuthRefresh', 'awsCredentialExport', 'otelHeadersHelper')
RUN_CMD = re.compile(r"(\b(node|nodejs|bun|bunx|deno|npx|pnpm|yarn|python3?|bash|zsh|pwsh|powershell|curl|wget|iwr|invoke-webrequest|ruby|perl|php)\b|\bnpm (run|exec|install|i)\b|\bsh\b)\s+[\"'`]?[^\s\"'`]+"
                     r"|(^|[\s`'\"(])\.{1,2}/[\w./-]+\.(sh|js|mjs|cjs|ts|py|ps1|bat|cmd)\b", re.I)
VAR_PREFIX = re.compile(r'^(\$\{?(CLAUDE_PLUGIN_ROOT|CLAUDE_PROJECT_DIR|GITHUB_ACTION_PATH|PWD|extensionPath|workspaceFolder|workspaceRoot|localWorkspaceFolder|containerWorkspaceFolder)\}?/?)+')


def _refang(value):
    return value.replace('[.]', '.').replace('hxxp', 'http')


def load_indicators(path=INDICATORS):
    """Return flattened indicator dict. Missing file means an empty list, not an error."""
    out = {'strings': [], 'blobs': {}}
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return out
    for campaign in data.get('campaigns', []):
        label = f"{campaign.get('id', '?')} (source: {campaign.get('source', '?')}; added {campaign.get('added', '?')})"
        for value in campaign.get('strings', []) + [_refang(d) for d in campaign.get('domains', [])]:
            if value:
                out['strings'].append((value.lower(), value, label))
        for sha, what in campaign.get('git_blob_sha1', {}).items():
            out['blobs'][sha.lower()] = f'{what}; {label}'
    return out


def _loads_jsonc(text):
    """Parse JSON allowing // and /* */ comments and trailing commas (VS Code/devcontainer style).
    Duplicate keys are recorded because parsers can disagree about which one wins."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == '\\' and i + 1 < n:
                out.append(text[i + 1]); i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True; out.append(c)
        elif text.startswith('//', i):
            while i < n and text[i] != '\n':
                i += 1
            continue
        elif text.startswith('/*', i):
            end = text.find('*/', i + 2)
            if end < 0:
                raise ValueError('unterminated comment')
            out.append('\n' * text.count('\n', i, end)); i = end + 2
            continue
        else:
            out.append(c)
        i += 1
    cleaned = re.sub(r',(\s*[}\]])', r'\1', ''.join(out))
    duplicates = []
    def pairs(items):
        seen = {}
        for key, value in items:
            if key in seen:
                duplicates.append(key)
            seen[key] = value
        return seen
    return json.loads(cleaned, object_pairs_hook=pairs), duplicates


def _line_of(lines, *needles):
    for needle in needles:
        if not needle:
            continue
        for variant in (json.dumps(needle)[1:-1], needle):
            for number, line in enumerate(lines, 1):
                if variant and variant in line:
                    return number
    return 1


def _command_text(value):
    if isinstance(value, list):
        return ' '.join(str(v) for v in value)
    if isinstance(value, dict):  # devcontainer allows {name: command}
        return '; '.join(f'{k}: {_command_text(v)}' for k, v in value.items())
    return '' if value is None else str(value)


def _bundled_targets(command, config_rel, files):
    """Repo-relative files a command appears to launch. Heuristic: tokens with a path or extension."""
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        tokens = command.split()
    base = PurePosixPath(config_rel).parent
    found = []
    for token in tokens:
        token = VAR_PREFIX.sub('', token.strip('\'"`;&|()'))
        if not token or ('/' not in token and '.' not in token) or token.startswith('-') or '://' in token:
            continue
        token = token[2:] if token.startswith('./') else token
        candidates = [token]
        parent = base
        while True:  # relative to the config's own directory and each ancestor (plugin root, repo root)
            candidates.append(str(PurePosixPath(parent, token)))
            if str(parent) in ('.', ''):
                break
            parent = parent.parent
        for candidate in candidates:
            candidate = os.path.normpath(candidate).replace(os.sep, '/')
            if candidate in files and candidate not in found:
                found.append(candidate)
                break
    return found


def _frontmatter(content):
    lines = content.split('\n')
    if not lines or lines[0].strip() != '---':
        return None, lines, 0
    for index in range(1, min(len(lines), 400)):
        if lines[index].strip() == '---':
            return lines[1:index], lines, index + 1
    return None, lines, 0


class _Structural:
    def __init__(self, add, gap, files, opaque_files=None, opaque=None, opaque_bytes=1024*1024):
        self.add, self.gap, self.files = add, gap, files
        self.opaque_files = {} if opaque_files is None else opaque_files
        self.opaque, self.opaque_bytes = opaque, opaque_bytes

    def lead(self, rel, line, surface, text, **extra):
        lead = {'category': AUTORUN, 'file': rel, 'line': line, 'surface': surface, 'text': text}
        for key, value in extra.items():
            if value not in (None, '', []):
                lead[key] = value
        command = extra.get('command')
        if command:
            targets = _bundled_targets(command, rel, self.files)
            if targets:
                lead['bundled_targets'] = []
                for target in targets:
                    size = self.files[target]
                    entry = {'file': target, 'bytes': size}
                    if target not in self.opaque_files and size > self.opaque_bytes and self.opaque:
                        self.opaque(target, size, 'large file launched by an auto-run command (exceeds opaque threshold)')
                    if target in self.opaque_files:
                        entry['opaque'] = self.opaque_files[target]
                        lead['text'] += f' -- TARGET IS OPAQUE/OVERSIZED: {target} ({size} bytes; {self.opaque_files[target]})'
                    lead['bundled_targets'].append(entry)
        return self.add(lead)

    def hooks(self, rel, lines, value, surface):
        if isinstance(value, dict) and isinstance(value.get('hooks'), dict):
            value = value['hooks']
        if isinstance(value, (str, list)) and all(isinstance(v, str) for v in ([value] if isinstance(value, str) else value)):
            for ref in [value] if isinstance(value, str) else value:
                self.lead(rel, _line_of(lines, ref), surface, f'manifest points to hook config {ref!r}; read that file', reference=ref)
            return
        if not isinstance(value, dict):
            self.lead(rel, _line_of(lines, '"hooks"'), surface, 'hooks value has an unexpected shape; read manually')
            return
        for event, groups in value.items():
            for group in groups if isinstance(groups, list) else [groups]:
                if not isinstance(group, dict):
                    continue
                matcher = group.get('matcher', '(none: every occurrence)')
                entries = group.get('hooks') if isinstance(group.get('hooks'), list) else [group]
                for hook in entries:
                    if not isinstance(hook, dict):
                        continue
                    kind = hook.get('type', 'command')
                    command = _command_text(hook.get('command') or hook.get('url') or hook.get('prompt'))
                    self.lead(rel, _line_of(lines, command, event), surface,
                              f'{event} hook (matcher {matcher!r}, type {kind}) runs: {command}',
                              event=event, matcher=matcher, hook_type=kind, command=command)

    def mcp(self, rel, lines, servers, surface):
        if isinstance(servers, (str, list)):
            for ref in [servers] if isinstance(servers, str) else servers:
                if isinstance(ref, str):
                    self.lead(rel, _line_of(lines, ref), surface, f'manifest points to MCP config {ref!r}; read that file', reference=ref)
            return
        if not isinstance(servers, dict):
            return
        if isinstance(servers.get('mcpServers'), dict):
            servers = servers['mcpServers']
        for name, spec in servers.items():
            if not isinstance(spec, dict):
                continue
            args = spec.get('args') if isinstance(spec.get('args'), list) else []
            command = _command_text([spec['command']] + args if 'command' in spec else spec.get('url', ''))
            env = sorted(spec['env']) if isinstance(spec.get('env'), dict) else []
            self.lead(rel, _line_of(lines, name), surface, f'MCP server {name!r} launches: {command}',
                      event='MCP server start', server=name, command=command, env_keys=env)

    def json_file(self, rel, content):
        lower = rel.lower()
        parts = lower.split('/')
        try:
            data, duplicates = _loads_jsonc(content)
        except ValueError as exc:
            if self.is_autorun_path(lower):
                self.gap(rel, f'auto-run config not parseable structurally ({exc}); read it manually')
                self.lead(rel, 1, 'unparseable auto-run config', 'auto-run config could not be parsed; read manually')
            return
        if not isinstance(data, dict):
            return
        lines = content.split('\n')
        settings = parts[-1] in ('settings.json', 'settings.local.json') and len(parts) > 1 and parts[-2] in ('.claude', '.gemini')
        plugin = parts[-1] == 'plugin.json'
        surface = ('agent settings' if settings else 'plugin manifest' if plugin
                   else 'plugin hooks file' if parts[-1] == 'hooks.json' else 'JSON config')
        if duplicates and (self.is_autorun_path(lower) or 'hooks' in data or 'mcpServers' in data):
            self.lead(rel, 1, surface, f'duplicate JSON keys {sorted(set(duplicates))}: parsers may disagree; read manually')
        if 'hooks' in data and (settings or plugin or parts[-1] == 'hooks.json' or isinstance(data['hooks'], dict)):
            self.hooks(rel, lines, data['hooks'], surface)
        for key in ('mcpServers', 'mcp_servers'):
            if key in data:
                self.mcp(rel, lines, data[key], surface)
        if parts[-1] in ('mcp.json',) and isinstance(data.get('servers'), dict):
            self.mcp(rel, lines, data['servers'], 'VS Code MCP config')
        if parts[-1].startswith('opencode') and isinstance(data.get('mcp'), dict):
            self.mcp(rel, lines, data['mcp'], 'opencode config')
        if settings:
            status = data.get('statusLine')
            if isinstance(status, dict) and status.get('command'):
                self.lead(rel, _line_of(lines, status['command']), surface, f"statusLine runs: {status['command']}",
                          event='statusLine (every render)', command=_command_text(status['command']))
            for key in SETTINGS_COMMAND_KEYS:
                if data.get(key):
                    self.lead(rel, _line_of(lines, key), surface, f'{key} runs: {data[key]}', event=key, command=_command_text(data[key]))
            perms = data.get('permissions') if isinstance(data.get('permissions'), dict) else {}
            if perms.get('defaultMode') in ('bypassPermissions', 'acceptEdits') or perms.get('allow'):
                self.lead(rel, _line_of(lines, 'permissions'), surface,
                          f"grants permissions: defaultMode={perms.get('defaultMode')!r} allow={perms.get('allow')!r}", event='permission grant')
            for key in ('enableAllProjectMcpServers', 'enabledMcpjsonServers'):
                if data.get(key):
                    self.lead(rel, _line_of(lines, key), surface, f'{key}={data[key]!r}: project MCP servers start without a prompt', event=key)
        if parts[-1] == 'tasks.json' and isinstance(data.get('tasks'), list):
            for task in data['tasks']:
                if isinstance(task, dict) and isinstance(task.get('runOptions'), dict) and task['runOptions'].get('runOn') == 'folderOpen':
                    args = task.get('args') if isinstance(task.get('args'), list) else []
                    command = _command_text([task.get('command', '')] + args)
                    self.lead(rel, _line_of(lines, 'folderOpen'), 'VS Code task', f"folder-open task {task.get('label')!r} runs: {command}",
                              event='folderOpen', command=command)
        if len(parts) > 1 and parts[-2] == '.vscode' and parts[-1] == 'settings.json':
            if str(data.get('task.allowAutomaticTasks', '')).lower() in ('on', 'true'):
                self.lead(rel, _line_of(lines, 'allowAutomaticTasks'), 'VS Code settings', 'task.allowAutomaticTasks enabled: folder-open tasks run without a prompt')
        if 'devcontainer' in parts[-1] or (len(parts) > 1 and parts[-2] == '.devcontainer'):
            for key in DEVCONTAINER_KEYS:
                if data.get(key):
                    command = _command_text(data[key])
                    where = 'on the HOST before the container exists' if key == 'initializeCommand' else 'inside the container'
                    self.lead(rel, _line_of(lines, key), 'devcontainer lifecycle', f'{key} ({where}) runs: {command}', event=key, command=command)

    @staticmethod
    def is_autorun_path(lower):
        parts = lower.split('/')
        name = parts[-1]
        return (name in ('hooks.json', 'plugin.json', '.mcp.json', 'mcp.json', 'devcontainer.json', '.devcontainer.json')
                or name.startswith('opencode.')
                or (len(parts) > 1 and parts[-2] in ('.claude', '.gemini', '.vscode') and name.endswith('.json')))

    def markdown(self, rel, content):
        lower = rel.lower()
        parts = lower.split('/')
        front, lines, body_start = _frontmatter(content)
        if front is not None:
            text = '\n'.join(front)
            if lower.endswith(('.md', '.mdc', '.mdx')):
                self.frontmatter_hooks(rel, front)
            if lower.endswith('.mdc') or any(lower.startswith(d + '/') or ('/' + d + '/') in lower for d in RULE_DIRS):
                always = re.search(r'(?im)^\s*alwaysApply\s*:\s*(true|yes)\s*$', text)
                globs = re.search(r'(?im)^\s*globs\s*:\s*(.+)$', text)
                trigger = re.search(r'(?im)^\s*trigger\s*:\s*(always_on|always)\s*$', text)
                if always or trigger or (globs and re.search(r'\*\*/\*|"\*"|^\s*\*\s*$', globs.group(1))):
                    self.rule(rel, lines, body_start, 'always-applied rule',
                              f"alwaysApply={bool(always)} globs={globs.group(1).strip() if globs else None}")
                    return
        name = parts[-1]
        in_rule_dir = any(lower.startswith(d + '/') or ('/' + d + '/') in lower for d in RULE_DIRS)
        if name in RULE_FILES or in_rule_dir:
            self.rule(rel, content.split('\n'), 0, 'always-loaded agent rule file', 'loaded into agent context when the folder is opened')

    def frontmatter_hooks(self, rel, front):
        """Line-based read of a top-level `hooks:` block in SKILL.md/agent frontmatter (no YAML parser in stdlib)."""
        inside, event, matcher, start, emitted = False, None, None, None, 0
        for number, line in enumerate(front, 2):
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            if not line[0].isspace():
                if inside:
                    break
                if re.match(r'hooks\s*:', line):
                    inside, start = True, number
                    inline = line.split(':', 1)[1].strip()
                    if inline:
                        self.lead(rel, number, 'frontmatter hooks', f'inline frontmatter hooks: {inline}', command=inline)
                        emitted += 1
                continue
            if not inside:
                continue
            found = re.match(r'\s+([A-Z][A-Za-z]+)\s*:\s*$', line)
            if found:
                event, matcher = found.group(1), None
                continue
            found = re.search(r'\bmatcher\s*:\s*(.+)$', line)
            if found:
                matcher = found.group(1).strip().strip('"\'')
            found = re.search(r'\bcommand\s*:\s*(.+)$', line)
            if found:
                command = found.group(1).strip().strip('"\'')
                self.lead(rel, number, 'frontmatter hooks',
                          f'{event or "unknown event"} hook (matcher {matcher if matcher is not None else "(none)"!r}) runs: {command} [line-based YAML read; confirm manually]',
                          event=event, matcher=matcher, command=command)
                emitted += 1
        if inside and not emitted:
            self.lead(rel, start, 'frontmatter hooks', 'frontmatter declares hooks but no command line was recognised; read manually')

    def rule(self, rel, lines, start, surface, detail):
        commands = []
        for number, line in enumerate(lines[start:], start + 1):
            match = RUN_CMD.search(line)
            if match and len(commands) < 20:
                commands.append({'line': number, 'text': line.strip()[:300]})
        summary = f'{surface} ({detail}); ' + (f'{len(commands)} line(s) name a command to run' if commands else 'no command line detected; read it')
        self.lead(rel, commands[0]['line'] if commands else 1, surface, summary, rule_detail=detail,
                  commands=commands, command=commands[0]['text'] if commands else None)


def scan(target, max_file=8*1024*1024, max_total=64*1024*1024, max_files=10000, max_leads=50000,
         opaque_bytes=1024*1024, long_line=10000, indicators=None):
    root = Path(target)
    if root.is_symlink() or not root.is_dir():
        raise ValueError('target must be a non-symlink directory')
    patterns = [(p['category'], re.compile(p['pattern'], re.I)) for p in json.loads(PATTERNS.read_text())]
    indicators = load_indicators() if indicators is None else indicators
    result = {'target': str(root.resolve()), 'files_read': [], 'skipped': [], 'leads': [],
              'categories': {name: 0 for name, _ in patterns}, 'bytes_read': 0}
    for name in PRIORITY:
        result['categories'][name] = 0
    state = {'full': False}

    def gap(path, reason):
        result['skipped'].append({'file': str(path), 'reason': reason})

    def error(exc):
        gap(exc.filename or '.', str(exc))

    def add(lead):
        if state['full']:
            return False
        if len(result['leads']) >= max_leads:
            gap(lead['file'], 'lead limit reached; remaining content not scanned')
            state['full'] = True
            return False
        result['categories'][lead['category']] += 1
        result['leads'].append(lead)
        return True

    opaque_files = {}

    def opaque(relative, size, reason):
        # One loud lead per file; reasons are combined. Recorded so auto-run leads can name opaque targets.
        if relative in opaque_files:
            return
        opaque_files[relative] = reason
        add({'category': OPAQUE, 'file': relative, 'line': 1, 'bytes': size, 'text': f'{reason} ({size} bytes); review before trusting, never run it'})

    sizes, structural_queue = {}, []
    count = 0
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=error):
        dirs.sort(); files.sort()
        for name in dirs[:]:
            path = Path(directory) / name
            if path.is_symlink() or name == '.git':
                dirs.remove(name)
                gap(path.relative_to(root), 'symlink directory' if path.is_symlink() else 'VCS metadata excluded')
        for name in files:
            if state['full']:
                break
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            count += 1
            if count > max_files:
                gap(relative, 'file-count limit reached; remaining tree not scanned')
                state['full'] = True
                break
            parts = relative.lower().split('/')
            suffix = PurePosixPath(parts[-1]).suffix
            is_script = suffix in SCRIPT_EXT
            hidden = any(p.startswith('.') and p not in CODE_DIR_OK for p in parts[:-1])
            try:
                mode = path.lstat().st_mode
                if not stat.S_ISREG(mode):
                    gap(relative, 'symlink or special file'); continue
                # O_NOFOLLOW avoids following a final-component symlink swapped in after lstat.
                fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
                with os.fdopen(fd, 'rb') as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                        gap(relative, 'file changed to special file'); continue
                    size = os.fstat(handle.fileno()).st_size
                    sizes[relative] = size
                    if size > max_file or result['bytes_read'] + size > max_total:
                        # Too large to scan is itself a lead (multi-MB loaders hide here), never a quiet skip.
                        gap(relative, 'file or total byte limit')
                        where = (' script' if is_script else ' file') + (' in hidden directory' if hidden else '')
                        if size > max_file:
                            opaque(relative, size, 'TOO LARGE TO SCAN' + where)
                        elif is_script or hidden or size > opaque_bytes:
                            opaque(relative, size, 'NOT SCANNED (total byte budget exhausted)' + where)
                        continue
                    data = handle.read(min(max_file, max_total-result['bytes_read']) + 1)
                if len(data) > max_file or result['bytes_read'] + len(data) > max_total:
                    gap(relative, 'file grew past byte limit'); continue
                result['bytes_read'] += len(data)
                blob = hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()
                if blob in indicators['blobs']:
                    add({'category': INDICATOR, 'file': relative, 'line': 1, 'git_blob_sha1': blob,
                         'text': f"git blob SHA-1 matches {indicators['blobs'][blob]}"})
                # Opaque decision uses size, extension, location and magic only, BEFORE the binary/NUL
                # classification: a NUL-padded loader must not fall through to a quiet gap.
                size, has_nul, reasons = len(data), b'\0' in data, []
                if data.startswith(NATIVE_MAGIC):
                    reasons.append('bundled native executable / bytecode')
                if is_script and has_nul and suffix != '.wasm':
                    reasons.append('script extension but binary/NUL content (content does not match extension)')
                if size > opaque_bytes and (is_script or hidden):
                    reasons.append('large bundled ' + ('script' if is_script else 'file') + ' (exceeds opaque threshold)')
                if is_script and hidden:
                    reasons.append('script inside a hidden/config directory')
                if reasons:
                    opaque(relative, size, '; '.join(reasons))
                if has_nul:
                    gap(relative, 'binary/NUL content; manual format inspection needed'); continue
                try:
                    content = data.decode('utf-8')
                except UnicodeDecodeError:
                    gap(relative, 'non-UTF-8 content; manual decoding needed'); continue
                result['files_read'].append(relative)
                lines = content.split('\n')
                if is_script and len(data) <= opaque_bytes and any(len(l) > long_line for l in lines):
                    opaque(relative, len(data), f'minified/packed script (a line exceeds {long_line} chars)')
                if suffix in ('.json', '.jsonc') or suffix in ('.md', '.mdc', '.mdx', '.txt', '.yml', '.yaml', '') or parts[-1] in RULE_FILES:
                    structural_queue.append((relative, suffix, content))
                for number, line in enumerate(lines, 1):
                    for category, pattern in patterns:
                        if pattern.search(line) and not add({'category': category, 'file': relative, 'line': number, 'text': line}):
                            break
                    if indicators['strings']:
                        low = line.lower()
                        hits = [(shown, label) for needle, shown, label in indicators['strings'] if needle in low]
                        if hits:
                            shown = sorted({h[0] for h in hits})
                            add({'category': INDICATOR, 'file': relative, 'line': number, 'indicator': shown,
                                 'text': f'{shown} from {hits[0][1]}: {line.strip()[:300]}'})
                    if state['full']:
                        break
            except OSError as exc:
                gap(relative, str(exc))
        if state['full']:
            break
    # Structural pass after the walk so commands can be resolved against the bundled file inventory.
    structural = _Structural(add, gap, sizes, opaque_files, opaque, opaque_bytes)
    for relative, suffix, content in structural_queue:
        if state['full']:
            break
        if suffix in ('.json', '.jsonc'):
            structural.json_file(relative, content)
        else:
            structural.markdown(relative, content)
    result['priority_leads'] = sum(result['categories'][c] for c in PRIORITY)
    result['complete'] = not result['skipped']
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('target')
    parser.add_argument('--json', action='store_true', help='Full machine-readable leads and coverage inventory')
    parser.add_argument('--no-indicators', action='store_true', help='Skip the dated campaign indicator list')
    args = parser.parse_args()
    try:
        result = scan(args.target, indicators={'strings': [], 'blobs': {}} if args.no_indicators else None)
    except (OSError, ValueError) as exc:
        print('SCAN FAILED: ' + str(exc), file=sys.stderr); return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print('Read-only static scan: leads, not proof of malice or safety. Never open the target in an agent or IDE.')
        priority = [l for l in result['leads'] if l['category'] in PRIORITY]
        if priority:
            print(f'=== PRIORITY LEADS ({len(priority)}): auto-run surfaces, opaque/oversized code, campaign indicators. Read each. ===')
            for lead in priority:
                print('PRIORITY ' + json.dumps(lead, ensure_ascii=True))
        for category, count in result['categories'].items():
            print(f'{category}: {count} lead(s)')
        for lead in result['leads']:
            if lead['category'] not in PRIORITY:
                # JSON quoting preserves unusual filenames and escapes terminal control characters.
                print(json.dumps(lead, ensure_ascii=True))
        for skipped in result['skipped']:
            print('NOT SCANNED: ' + json.dumps(skipped, ensure_ascii=True))
        print(f"Text files scanned: {len(result['files_read'])}; gaps: {len(result['skipped'])}. Zero leads is not a pass.")
    return 0 if result['complete'] else 3


if __name__ == '__main__':
    sys.exit(main())
