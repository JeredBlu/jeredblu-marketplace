#!/usr/bin/env python3
"""
repo_meta.py — provenance & reputation dump for the repo-evaluator skill.

SAFETY CONTRACT: read-only lookups — GitHub API via `gh api`, HN Algolia, and registry
metadata (npm / PyPI / crates.io JSON). Never installs or runs anything.

Usage: repo_meta.py <github-url | owner/repo> [checkout_dir]
  checkout_dir (optional) enables the registry cross-check: does the published
  package actually point back to THIS repo?
"""
import datetime as dt, json, os, re, stat, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path
FAILURES = []
INDICATORS = Path(__file__).resolve().parent.parent / "references" / "campaign-indicators.json"

try:
    import tomllib
except ImportError:
    tomllib = None


def gh(path, *extra, optional_missing=False):
    try:
        out = subprocess.run(["gh", "api", *extra, path], capture_output=True, text=True, timeout=60)
        if out.returncode == 0 and out.stdout.strip():
            return json.loads(out.stdout)
        if optional_missing and 'HTTP 404' in out.stderr:
            return None
        FAILURES.append(path + ': ' + (out.stderr.strip() or 'empty response'))
        print('  NOT CHECKED: ' + FAILURES[-1])
        return None
    except Exception as exc:
        FAILURES.append(path + ': ' + str(exc))
        print('  NOT CHECKED: ' + FAILURES[-1])
        return None


def http_json(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "repo-evaluator"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except Exception as exc:
        FAILURES.append(url + ': ' + str(exc))
        print('  NOT CHECKED: ' + FAILURES[-1])
        return None


def manifest_data(path, kind):
    """Bounded, non-symlink metadata read; never import code or resolve packages."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise ValueError('symlink/non-regular manifest not opened')
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
        with os.fdopen(fd, 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError('manifest changed to non-regular file')
            data = stream.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise ValueError('manifest size limit exceeded')
        if kind == 'toml' and tomllib is None:
            raise ValueError('TOML parser unavailable; registry linkage not checked')
        result = json.loads(data) if kind == 'json' else tomllib.loads(data.decode('utf-8'))
        if not isinstance(result, dict):
            raise ValueError('manifest must be an object')
        return result
    except (OSError, ValueError) as exc:
        FAILURES.append(path + ': ' + str(exc))
        print('  NOT CHECKED: ' + FAILURES[-1])
        return None


def days_since(iso):
    return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))).days


def sec(t):
    print(f"\n### {t}")


def star_timing():
    """Star history is outside this helper's checked scope; no API claim inferred."""
    sec("Star timing")
    print("  NOT CHECKED: historical stargazer timestamps/growth curve were not queried by this helper.")
    print("  Current totals are not evidence of organic or manipulated growth; no API-availability conclusion is made.")


def load_repo_indicators(path=INDICATORS):
    """Owner-repository name/description indicators from the dated campaign file."""
    data = json.loads(Path(path).read_text())
    names, descs = {}, {}
    for c in data["campaigns"]:
        for n in c.get("repo_names", []):
            names[n.lower()] = c["id"]
        for d in c.get("repo_descriptions", []):
            descs[d.lower()] = c["id"]
    return names, descs


def campaign_repo_check(repos, owner_ok, path=INDICATORS):
    """Exact name / description-substring match of the owner's repos against dated indicators."""
    sec("Campaign indicators: owner repositories (dated data; leads, not verdicts)")
    try:
        names, descs = load_repo_indicators(path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        FAILURES.append("campaign indicator file unusable: " + str(exc))
        print("  NOT CHECKED: " + FAILURES[-1])
        return []
    if not owner_ok:
        print("  NOT CHECKED: owner repository list unavailable (see warnings above)")
        return []
    if not names and not descs:
        print("  no repository indicators loaded (empty campaign list); generic checks are unaffected")
        return []
    hits = []
    for r in repos:
        n = (r.get("name") or "").lower()
        d = (r.get("description") or "").lower()
        for name, cid in names.items():
            if n == name:
                hits.append((r.get("full_name"), "name", name, cid))
        for desc, cid in descs.items():
            if desc in d:
                hits.append((r.get("full_name"), "description", desc, cid))
    for full, kind, value, cid in hits:
        print(f"  !! {full}: {kind} matches {cid} indicator '{value}' (possible stolen-token staging repo; verify)")
    if not hits:
        print(f"  no matches among the {len(repos)} owner repos fetched (first page, sorted by push; not exhaustive)")
    return hits


def local_head(checkout):
    """HEAD sha and committer date of the fetched checkout, read without hooks or fsmonitor."""
    try:
        out = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", checkout,
                              "log", "-1", "--no-show-signature", "--format=%H%x09%cI"],
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    fields = out.stdout.strip().split("\t")
    if out.returncode or len(fields) != 2 or not re.fullmatch(r"[0-9a-f]{40}", fields[0]):
        return None
    return fields[0], fields[1]


def push_vs_commit(R, checkout, branch):
    """Compare GitHub's recorded push time for the checked-out commit with its committer date.
    Prints NOT CHECKED (never a guess) whenever the two cannot be tied to the same commit."""
    sec("Push time vs commit date (backdated commits reuse old dates; only push time reveals them)")
    if not checkout or not os.path.isdir(checkout):
        print("  NOT CHECKED: no checkout path given, so the commit date is unknown")
        return None
    head = local_head(checkout)
    if not head:
        print("  NOT CHECKED: could not read HEAD of the checkout")
        return None
    sha, committed = head
    acts = gh(f"repos/{R}/activity?ref={urllib.parse.quote('refs/heads/' + branch, safe='')}&per_page=100",
              optional_missing=True)
    if not isinstance(acts, list):
        print("  NOT CHECKED: push activity unavailable; push time and commit date not compared")
        return None
    match = next((a for a in acts if isinstance(a, dict) and a.get("after") == sha), None)
    if not match or not match.get("timestamp"):
        print(f"  NOT CHECKED: commit {sha[:12]} not among the {len(acts)} recorded pushes to {branch} "
              "(tag checkout, older push, or activity window); not compared")
        return None
    try:
        delta = (dt.datetime.fromisoformat(match["timestamp"].replace("Z", "+00:00"))
                 - dt.datetime.fromisoformat(committed.replace("Z", "+00:00")))
    except ValueError:
        print("  NOT CHECKED: unparseable timestamps; not compared")
        return None
    hours = delta.total_seconds() / 3600
    if hours > 24:
        print(f"  !! commit {sha[:12]} committed {committed} but pushed {match['timestamp']} ({hours / 24:.1f} days later)."
              " Backdated metadata or a late push of old work; read what that push changed.")
    else:
        print(f"  commit {sha[:12]}: pushed {match['timestamp']}, committed {committed} (consistent within 24 h)")
    return delta.total_seconds()


def parse_spec(s):
    s = re.sub(r"^(https?://)?(www\.)?github\.com/", "", s.strip()).rstrip("/")
    s = re.sub(r"\.git$", "", s)
    parts = s.split("/")
    if len(parts) < 2:
        sys.exit(f"could not parse owner/repo from: {s}")
    return parts[0], parts[1]


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: repo_meta.py <github-url | owner/repo> [checkout_dir]")
    owner, name = parse_spec(sys.argv[1])
    R = f"{owner}/{name}"
    DIR = sys.argv[2] if len(sys.argv) > 2 else None
    if subprocess.run(["gh", "auth", "status"], capture_output=True).returncode != 0:
        print("WARN: gh not authenticated — low rate limits, some sections may be empty")
    print("== repo-evaluator :: provenance & reputation ==")

    sec("Repository")
    m = gh(f"repos/{R}")
    if not m:
        sys.exit(f"  repo not found / inaccessible: {R}")
    age = days_since(m["created_at"])
    print(f"  requested: {R}   resolved: {m['full_name']}")
    if m["full_name"].lower() != R.lower():
        print("  !! NAME MISMATCH — repo was renamed or TRANSFERRED to a new owner; find out when and why")
    print(f"  fork: {m['fork']}   parent: {(m.get('parent') or {}).get('full_name', '-')}")
    print(f"  created: {m['created_at'][:10]} ({age} days ago)   last push: {m['pushed_at'][:10]}")
    stars = m["stargazers_count"]
    print(f"  stars: {stars}  forks: {m['forks_count']}  watchers: {m.get('subscribers_count')}  open issues+PRs: {m['open_issues_count']}")
    print(f"  stars/day of life: {stars / max(age, 1):.1f}   forks per 100 stars: {100 * m['forks_count'] / max(stars, 1):.1f}"
          "   (apps ~2-5, libraries higher; <1 with huge stars = suspicious)")
    print(f"  license: {(m.get('license') or {}).get('spdx_id', 'NONE')}   archived: {m['archived']}   default branch: {m['default_branch']}")
    print(f"  homepage: {m.get('homepage') or '-'}   topics: {', '.join(m.get('topics', []))}")

    sec("Owner")
    u = gh(f"users/{m['owner']['login']}") or {}
    print(f"  {u.get('login')} ({u.get('type')})   name: {u.get('name') or '-'}   company: {u.get('company') or '-'}")
    if u.get("created_at"):
        print(f"  account created: {u['created_at'][:10]} ({days_since(u['created_at'])} days)   followers: {u.get('followers')}   public repos: {u.get('public_repos')}")
    print(f"  blog: {u.get('blog') or '-'}   bio: {(u.get('bio') or '-')[:140]}")
    repos_raw = gh(f"users/{m['owner']['login']}/repos?per_page=100&sort=pushed")
    repos = repos_raw if isinstance(repos_raw, list) else []
    print("  top repos:")
    for r in sorted(repos, key=lambda r: -r["stargazers_count"])[:5]:
        print(f"    {r['stargazers_count']}★  {r['full_name']}{' (fork)' if r['fork'] else ''}")

    campaign_repo_check(repos, isinstance(repos_raw, list))
    push_vs_commit(R, DIR, m["default_branch"])

    sec("Languages")
    langs = gh(f"repos/{R}/languages") or {}
    print("  " + ", ".join(sorted(langs, key=lambda k: -langs[k])))

    sec("Contributors (bus factor / concentration)")
    c = gh(f"repos/{R}/contributors?per_page=100") or []
    tot = sum(x["contributions"] for x in c) or 1
    print(f"  {len(c)}{'+' if len(c) == 100 else ''} contributors")
    for x in c[:6]:
        print(f"    {x['login']:<26} {x['contributions']:>6}  ({100 * x['contributions'] / tot:.0f}%)")

    sec("Releases (uploader is a clue, not proof of build provenance; verify workflow/attestation)")
    rs = gh(f"repos/{R}/releases?per_page=5")
    if rs == []:
        print("  no GitHub releases")
    for r in rs or []:
        print(f"  {r['tag_name']}  {(r.get('published_at') or '')[:10]}  author: {r['author']['login']}{'  (prerelease)' if r['prerelease'] else ''}")
        for a in r["assets"][:8]:
            print(f"      {a['name']}  {a['size'] // 1024} KB  uploader: {(a.get('uploader') or {}).get('login', '?')}  downloads: {a['download_count']}")
        names = " ".join(a["name"].lower() for a in r["assets"])
        flags = [k for k in ("sha256", "checksums", ".sig", ".asc", ".intoto", ".sbom", "attestation", ".pem") if k in names]
        print(f"      integrity files: {', '.join(flags) if flags else 'NONE'}")

    sec("CI workflows")
    wf = gh(f"repos/{R}/actions/workflows") or {}
    for w in wf.get("workflows", []):
        print(f"  {w['path']}  [{w['state']}]")
    if not wf.get("workflows"):
        print("  none / inaccessible")

    sec("Security posture")
    adv = gh(f"repos/{R}/security-advisories")
    print(f"  published repo security advisories: {len(adv) if isinstance(adv, list) else '?'}")
    for a in (adv or [])[:5]:
        print(f"    {a['ghsa_id']} {a.get('severity')} {(a.get('published_at') or '')[:10]} {a.get('summary', '')[:90]}")
    for p in ("SECURITY.md", ".github/SECURITY.md", "docs/SECURITY.md"):
        if gh(f"repos/{R}/contents/{p}", optional_missing=True):
            print(f"  security policy: {p}")
            break
    else:
        print("  security policy: not found in checked locations (see NOT CHECKED warnings for lookup failures)")

    sec("Issue/PR search for trust keywords (counts are noisy — READ the titles)")
    for kw in ["malware", "virus", "trojan", "backdoor", "spyware", "telemetry", '"phones home"',
               "privacy", "miner", "vulnerability", "compromised", "antivirus", "EDR"]:
        q = urllib.parse.quote(f"repo:{R} {kw}")
        res = gh(f"search/issues?q={q}&per_page=3") or {}
        n = res.get("total_count", "?")
        print(f"  {kw:<14} {n}")
        for it in res.get("items", [])[:3]:
            print(f"      [{it['state']}] {it['created_at'][:10]} {it['title'][:95]}  {it['html_url']}")
        time.sleep(2.1)  # search API: 30 req/min

    star_timing()

    sec("Look-alikes (is this the ORIGINAL? copycat forks with near-identical names are a common trap)")
    q = urllib.parse.quote(f"{name} in:name")
    for it in (gh(f"search/repositories?q={q}&sort=stars&per_page=8") or {}).get("items", []):
        tag = "  <== THIS" if it["full_name"].lower() == R.lower() else ""
        print(f"  {it['stargazers_count']}★  {it['full_name']}{' (fork)' if it['fork'] else ''}  created {it['created_at'][:10]}{tag}")

    sec("Hacker News stories linking to this repo")
    hn = http_json("https://hn.algolia.com/api/v1/search?tags=story&restrictSearchableAttributes=url&query="
                   + urllib.parse.quote(f"github.com/{R}"))
    hits = sorted((hn or {}).get("hits", []), key=lambda x: -(x.get("points") or 0))[:6]
    if hn is not None and not hits:
        print("  none")
    for x in hits:
        print(f"  {x.get('points')}pts {x.get('num_comments')}c {x['created_at'][:10]}  {x.get('title', '')[:80]}  https://news.ycombinator.com/item?id={x['objectID']}")

    if DIR and os.path.isdir(DIR):
        sec("Package-registry cross-check (does the published package point back to THIS repo?)")
        found = False
        pj = os.path.join(DIR, "package.json")
        if os.path.isfile(pj):
            found = True
            pkg = (manifest_data(pj, 'json') or {}).get("name")
            if pkg:
                found = True
                # Do not let an untrusted package name become an npm URL/git spec.
                if not re.fullmatch(r'(@[a-z0-9_.-]+/)?[a-z0-9_.-]+', str(pkg)):
                    FAILURES.append('invalid npm package name; registry lookup skipped')
                else:
                    data = http_json('https://registry.npmjs.org/' + urllib.parse.quote(pkg, safe=''))
                    if data is not None:
                        print(f"  npm {pkg}: {json.dumps({k: data.get(k) for k in ('repository', 'dist-tags', 'maintainers')})[:600]}")
        for fn, key, url in (("pyproject.toml", "project", "https://pypi.org/pypi/{}/json"),
                             ("Cargo.toml", "package", "https://crates.io/api/v1/crates/{}")):
            p = os.path.join(DIR, fn)
            if not os.path.isfile(p):
                continue
            found = True
            section = (manifest_data(p, 'toml') or {}).get(key) or {}
            n = section.get("name") if isinstance(section, dict) else None
            if not n:
                continue
            found = True
            d = http_json(url.format(urllib.parse.quote(str(n), safe='')))
            if not d:
                print(f"  {fn} {n}: publication NOT VERIFIED (lookup failed or empty)")
            elif "info" in d:
                print(f"  PyPI {n}: latest {d['info']['version']}  urls: {json.dumps(d['info'].get('project_urls'))[:300]}")
            elif "crate" in d:
                print(f"  crates.io {n}: latest {d['crate']['max_version']}  repo: {d['crate'].get('repository')}")
        if not found:
            print("  no npm/PyPI/crates manifest — check Homebrew tap / app store / install docs manually")

    print("\n== end provenance ==")
    if FAILURES:
        print('STATUS: INCOMPLETE — failed lookups are not negative evidence')
        for failure in FAILURES:
            print('  ' + failure)
    else:
        print('STATUS: retrieved requested metadata (limited pages; not exhaustive reputation research)')
    print("Soft signals (stars, followers) are gameable — weigh below code evidence. Next: web search")
    print(f'(Bright Data CLI/MCP, or built-in web search) for: "{name}" review | "{name}" malware | "{name}" reddit | "{owner}"')
    return 3 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
