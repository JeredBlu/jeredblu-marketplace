# Changelog

## 1.3.0 — 2026-12-14
- Agent/IDE auto-run surfaces (prompted by the reported "AI Hulud" agent-config campaign). The agent-file inventory now covers `.gemini/`, `.windsurf/`, `.opencode/`, `.aider*`, `.continue/`, `.roo/`, `.kiro/`, `.vscode/`, `.devcontainer/`, `.claude-plugin/`, plugin `hooks/hooks.json`, `SKILL.md`, `llms.txt`, Copilot instruction/prompt files and agent setup runbooks.
- New structured `autorun_surfaces` inventory parses (as data only) settings/hooks JSON and JSONC, `.mdc`/Markdown frontmatter, `.vscode/tasks.json`, devcontainer lifecycle keys, MCP configs and `.aider` settings, and reports each trigger, event, matcher and the exact command, with a repo-local-script flag. Pattern category 25 is the fallback for files that fail to parse.
- Oversized files are a loud `large_files` lead (path, size, extension, location) instead of a quiet skip, and text files up to 64 MiB are streamed for pattern and indicator leads. They stay recorded as not fully reviewed (exit 3). Large scripts in `.github/`, agent or hidden directories are listed even when under the read limit.
- New `workflow_inventory` for workflows and composite actions: every `uses:` with owner, repository, ref, 40-hex SHA pinning, first-party/third-party/local/ownerless/docker classification, secrets passed, `secrets: inherit`, and `run` steps that execute a bundled script with `|| true`.
- New dated, sourced `references/campaign-indicators.json` (strings, defanged domains, commit messages, git blob SHA-1s, owner-repo names/descriptions) feeding a separate `campaign_indicators` lead category. Class detection works with an empty list.
- `repo_meta.py`: flags owner repositories whose name or description matches indicators, and compares GitHub push time with the checked-out commit's date, printing NOT CHECKED whenever it cannot tie the two to the same commit.
- Docs: core rule forbids opening the checkout in an agent CLI/IDE or starting an agent session inside it; Step 4 lists the new surfaces; red flags 25–28; incident row; mapping of new leads to existing checks (rubric 1.1.0 unchanged).
- 19 new regression tests with inert synthetic fixtures.

## 1.2.1 — 2026-10-12
- Cargo.lock source-less workspace/path records are inventoried separately and never queried as crates.io packages. Git/alternate registry sources stay explicit manual-review gaps rather than being mapped by name to crates.io.
- Star-history output now says NOT CHECKED; removed the unsupported universal claim about GitHub timestamp availability.
- Added regressions for same-name local/registry packages, local-only projects, alternate sources, malformed Cargo records, manifest provenance and truthful star-history status. Rechecked the saved FilmCraft lockfile against live OSV.

## 1.2.0 — 2026-10-12
- Rubric 1.1.0 gives a numeric reviewed-evidence score normalized over assessed checks, with separate coverage, unknowns and scope. Severity caps still apply; no-evidence reviews do not invent a score.
- Partial reviews use REVIEWED WITH LIMITATIONS or an adverse verdict, not an automatic overall INCOMPLETE label.
- Package inspection is explicitly optional; respect a prior decline without asking again or blocking the source-review result.
- Preserve original rubric-1.0.0 ledgers/results when recalculating under the new policy.

## 1.1.0 — 2026-10-12
- Versioned 22-check, 100-point evidence rubric with deterministic calculation, per-check/per-dimension output, explicit unknowns and severity caps. No unqualified SAFE label or extra API key.
- Full JSON lead inventory; explicit skipped/failed checks; agent-instruction review and prompt-injection leads.
- Dependency coverage now distinguishes unsupported formats, parse failures, offline checks and failed OSV responses.
- ZIP/TAR extraction validates all entries first and rejects traversal, links, path aliases and size/count limits.
- Metadata lookup failures are explicit; release uploader is no longer treated as proof of build origin. Public fetch ignores global Git filters/templates.
- Offline inert-fixture regression suite; see references/scoring.md for scope and limitations.


## 1.0.0 — 2026-09-23
- Initial release. Sibling of agent-skill-evaluator / mcp-evaluator for general open-source software.
- `fetch.sh`: non-executing clone (temp dir, no hooks/submodules/LFS, optional tag).
- `scan.sh`: 20 danger categories + domain inventory + build-time code list + recent sensitive-file authors. Pins `/usr/bin/grep`; bash 3.2 compatible.
- `deps.py`: lockfile parsing (npm, PyPI, crates, Go, SwiftPM), git/URL deps, install-script deps, OSV.dev vuln lookup.
- `repo_meta.py`: repo/owner provenance, contributor concentration, release uploader (CI vs human), advisories, trust-keyword issue search, look-alikes, HN, registry cross-check. Historical version reported stargazer timing unavailable; that unsupported assertion was removed in 1.2.1.
- `inspect_artifact.sh`: release zip/tar/dmg/pkg inspection without execution; signature, notarization, entitlements, helpers, dylibs, binary-only hosts vs source.
- Calibrated on nikitabobko/AeroSpace + an inert synthetic malicious fixture (all 11 planted categories detected).
- Requirements & tool strategy section (matches mcp-evaluator / agent-skill-evaluator): `gh` logged in = required, with a preflight check; web search order is Bright Data CLI → Bright Data MCP → other search MCP → built-in; osv-scanner and macOS are optional.
- Test-run fixes (ripgrep, Homebrew, oh-my-zsh): output saved inside the per-run workdir (concurrent runs were mixing `/tmp` output); categories 4–5 exclude docs; category 8 catches hand-rolled analytics; new 8b telemetry off-switch finder; category 14 precision; Homebrew core/cask resolution, multi-repo installers, `curl | sh` URL check, modular-repo read strategy, impostor-site check, repo-archetype noise table; "four scans" → three.
