# MCP rubric 1.0.0

Use `rubric-v1.json` as the single definition of checks, weights and result criteria. The 14 checks total 100: security 45, privacy 20, launch/supply 15, reliability 10, transparency 10. These are explicit heuristic priorities, not calibrated incident probabilities. MCP tool authorization, transport, input sinks and data destinations are core checks.

## Ledger

Generate the input with `scripts/score.py --template`. Fill `target.identity`, `transport`, `review_basis`, `revision`, and `deployment` with the selected scope. For source review `revision` must be a full 40-hex commit or 64-hex supplied snapshot SHA; a hash identifies the snapshot, not its trustworthiness. For hosted documentation use `hosted_docs`, `remote_http`, and a meaningful date/version label instead. Never invent an immutable revision.

Each check needs:

```json
{"id":"security.inputs","status":"concern","severity":"low","reason":"Intentional general-purpose command tool is disclosed but requires a restricted account.","evidence":[{"source":"src/tools.py @ COMMIT","line_start":20,"line_end":48,"detail":"Handler accepts selected commands and executes with the documented user's authority."}]}
```

- **pass**: full check criterion established in reviewed scope. Evidence required, severity `none`.
- **concern**: concrete, bounded residual issue; half points, severity `low` or `medium`. Not a substitute for missing evidence.
- **fail**: demonstrated criterion failure; zero points, `medium`/`high`/`critical`, respecting the check's severity floor. Severity reflects exploitability, data sensitivity, exposure and impact, not keyword presence. Upgrade to critical for such consequences as demonstrated covert credential exfiltration or destructive control.
- **unknown**: insufficient evidence, declined inspection, failed access, missing dependency results, unread relevant code; no points in assessed denominator and lower coverage. Severity `none`; explain the gap.
- **not_applicable**: only `privacy.hosted` for `stdio`/`local_http`, with evidence establishing local deployment. External API calls by a local server still belong in data-destination/credential checks. Remote servers cannot exclude hosted behavior just because it was not reviewed.

Missing checks become unknown. Duplicate checks/JSON keys, injected weights, unsupported statuses and resolved checks without evidence are rejected. A partial check cannot pass based on the reviewed fragment: use unknown unless available evidence already demonstrates a concrete failure.

## Arithmetic and gates

- Earned = sum(check weight × status credit), with pass 1, concern 0.5, fail 0.
- Applicable = 100 minus permitted N/A weight (6 for a verified local deployment).
- Assessed = applicable minus unknown weight.
- Reviewed-evidence score = 100 × earned / assessed, then severity cap.
- Weighted coverage = 100 × assessed / applicable. This is **not percent of source read**.
- Caps: none/low 100, medium 69, high 49, critical 29. Severe findings cannot be averaged away by polished documentation.
- Critical → DO NOT USE; high → NOT RECOMMENDED. Otherwise any missing core check or zero assessed checks → INCOMPLETE. With resolved core checks: below 30 DO NOT USE; below 50 NOT RECOMMENDED; below 85 USE WITH CAUTION; 85+ with unknowns REVIEWED WITH LIMITATIONS, otherwise NO MAJOR RISKS IDENTIFIED.
- All unknown → no numerical score. Some evidence → numerical score still shown, but marked provisional beside coverage, including when verdict is INCOMPLETE. Verdicts use unrounded values; display uses one decimal place.

Never present `100/100 at 5% coverage` as safe. Repeat the core gap and selected deployment beside a provisional score. Group totals derive directly from their checks; there is no separately invented usability or overall rating. Failed/blocked current advisory or incident research is not negative evidence. Document current source/tool limitations without assuming absent findings prove safety.

## Auto-run, agent config and CI leads: which check they belong to

The rubric is unchanged. Findings from `scripts/autorun_inventory.py` and the "Workspace Auto-Run, Agent Config and CI Injection" section of `mcp_security_patterns.md` map to existing checks. Record each under the most specific check; repeat it under a second check only when it is a separate consequence.

| Lead | Check | Typical result |
|---|---|---|
| Hook, folder-open task, devcontainer command or MCP config entry that runs a repo-local script | `supply.launch` (undisclosed execution on open/install) | Benign and documented (formatter, linter, pinned server): pass evidence. Undisclosed, unrelated to the server, or runs an unread/oversized script: fail, at least `high`. |
| Always-applied rule or agent instruction file telling the agent to run a script or fetch something | `security.tool_trust` (agent-facing content directing covert action) | Fail when it instructs execution the user did not ask for; `critical` if the target script is shown to steal credentials or destroy data. |
| Floating `npx`/`uvx`/container launcher, `@latest`, or launched package differs from reviewed source | `supply.launch` | Concern for floating version with matching name/owner; fail when the package or owner differs without explanation. |
| Settings that auto-approve project MCP servers or broad tool permissions | `security.authorization` | Concern if disclosed; fail if it silently widens what the agent may do. |
| Secrets passed in an MCP config `env` or to a workflow action | `security.credentials` | Concern when scoped and documented; fail when sent to a third-party or personal-account action. |
| Third-party workflow action not SHA-pinned, or receiving publish/deploy secrets; bundled script with `\|\| true` | `supply.dependencies` (suspicious dependency substitution) and, for release workflows, `transparency.identity` (source-to-artifact linkage) | Unpinned well-known actions: concern. Injected unknown-owner action with secrets: fail, at least `high`. |
| Oversized or opaque script named by any auto-run file | the check of the file that runs it | Unknown if unread and nothing runs it; never a pass. Fail when an auto-run surface executes it without disclosure. |
| Campaign indicator match (`campaign-indicators.json`) | the check of the matched file | Corroborate by reading; a match alone is a lead, absence proves nothing. |
| Evidence that the injected commit disguised its date or message | `reliability.maintenance` and `transparency.identity` | Supports a compromise finding; record the dates seen. |

Every fail respects the check's `fail_min_severity` floor in `rubric-v1.json` (high for launch, tool trust, authorization and credentials). If the inventory exits 3 (incomplete), name the unread files in the coverage section and keep the affected checks unknown unless a concrete failure is already shown.
