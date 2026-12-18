#!/usr/bin/env python3
"""Local personal coding workers. GitHub owns all task and authorization decisions."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit, urlunsplit

HERE = Path(__file__).resolve().parent


def module(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


work = module("work")
gate = module("gate-status")
plan = gate.planner
Error = work.WorkError
CHECK_NAME = re.compile(r"[a-zA-Z0-9._/-]+")
DEFAULT = "opencode:opencode-go/deepseek-v4.1-flash"
SMART = "claudeAgent:claude-opus-5-5"


def require(ok, message):
    if not ok:
        raise Error(message)


def write(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        f.write(value)
    os.replace(f.name, path)


def git(root, *args, authenticated=False):
    # No shell, hooks, ambient helpers or authenticated process for local operations.
    env = clean_env()
    if authenticated and os.environ.get("GH_TOKEN"):
        env["GH_TOKEN"] = os.environ["GH_TOKEN"]
    args = ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
            "-c", "credential.helper=!gh auth git-credential", *args]
    p = subprocess.run(args, cwd=root, env=env, text=True, capture_output=True)
    require(not p.returncode, "git operation failed in " + str(root) + ". Inspect the branch before retrying.")
    return p.stdout.strip()


def remote(cfg):
    # SSH keys, an alternate push URL or a changed origin must not select the writer.
    url = urlunsplit(("https", "github.com", "/" + cfg["repo"] + ".git", "", ""))
    require(git(cfg["root"], "ls-remote", "--get-url", url) == url, "unexpected Git URL rewrite")
    return url


def remote_head(cfg, job):
    return (git(cfg["root"], "ls-remote", "--heads", remote(cfg), "refs/heads/" + branch(job),
                authenticated=True).split() or [None])[0]


def clean_env():
    return {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "USER", "TMPDIR", "CI") if k in os.environ}


def profile(value):
    instance, sep, model = value.partition(":")
    require(sep and CHECK_NAME.fullmatch(instance) and CHECK_NAME.fullmatch(model), "expected provider-instance:model")
    result = {"instanceId": instance, "model": model}
    if value == DEFAULT:
        result["options"] = [{"id": "variant", "value": "max"}]
    return result


def route(cfg, smart):
    model = cfg["smart" if smart else "normal"]
    require(model, "model route disabled")
    settings = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3") / "userdata/settings.json"
    if settings.exists():
        providers = json.loads(settings.read_text()).get("providerInstances", {})
        instance = providers.get(model["instanceId"])
        require(instance is not None and instance.get("enabled", True), "T3 provider instance missing or disabled")


def configure(repo):
    work.use_repo(repo)
    os.environ["GH_REPO"] = work.REPO
    user = work.api(["user"])
    require(user.get("type") == "User" and user.get("id"), "personal GitHub login required")
    info = work.api(["repos/" + work.REPO])
    require(info.get("permissions", {}).get("push"), "the GitHub writer needs push permission")
    return user, info


def merge_protection(cfg, info):
    if cfg.get("autoMergeDocs"):
        require(info.get("allow_auto_merge") and info.get("allow_squash_merge"), "enable native auto-merge and squash merging")
    if cfg.get("autoMergeCode"):
        require(info.get("allow_squash_merge"), "enable squash merging")
        require(not gate.bundling(work.variable("SHERIFF_MERGE_MODE")), "code auto-merge requires serial mode")
    rules = work.api(["repos/" + cfg["repo"] + "/rules/branches/" + cfg["base"]])
    groups = [r["parameters"] for r in rules if r["type"] == "required_status_checks"]
    checks = {(c["context"], str(c.get("integration_id"))) for group in groups for c in group["required_status_checks"]}
    app = work.variable("SHERIFF_APP_ID")
    ci = sorted(name for name, integration in checks if integration == "15368")
    require(ci and app.isdigit() and any(g.get("strict_required_status_checks_policy") for g in groups)
            and any(r["type"] == "pull_request" and r["parameters"].get("required_review_thread_resolution") for r in rules)
            and {("Review", app), (gate.MERGE_CONTEXT, app)} <= checks,
            "automation needs strict branch freshness, resolved conversations and pinned CI and Sheriff checks")
    for rid in {r["ruleset_id"] for r in rules if r["type"] in ("pull_request", "required_status_checks")}:
        detail = work.api([f"repos/{cfg['repo']}/rulesets/{rid}"])
        require(detail.get("enforcement") == "active" and detail.get("current_user_can_bypass") == "never",
                "automation needs active rules without writer bypass")
    return ci


def install(args):
    root = Path(git(".", "rev-parse", "--show-toplevel")).resolve()
    remote = git(root, "remote", "get-url", "origin")
    url = urlsplit(remote)
    slug = url.path.removeprefix("/") if url.scheme == "https" and url.netloc == "github.com" else (
        remote.removeprefix("git@github.com:") if remote.startswith("git@github.com:") else "")
    match = re.fullmatch(r"([\w.-]+/[\w.-]+?)(?:\.git)?", slug) if not url.query and not url.fragment else None
    require(match, "use a GitHub origin without embedded credentials")
    user, info = configure(match[1])
    require(not args.login or args.login.lower() == user["login"].lower(), "wrong GitHub writer")
    require(not args.accept_own or args.login, "name the consenting --login with --accept-own")
    require(work.variable("SHERIFF_PERSONAL") == "on" and work.variable("SHERIFF_PLAN") == "on",
            "personal billing and planning must be enabled")
    slug = work.variable("SHERIFF_APP_SLUG")
    require(slug and work.require(work.schema())["claim"], "missing Sheriff App or claim field")
    result = subprocess.run(["t3", "workflow", "list", "--limit", "1"], capture_output=True)
    require(not result.returncode, "start T3 and enable Workflows in Labs")
    home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    directory = Path(os.environ.get("T3CODE_WORKFLOWS") or home / "workflows")
    name = f"sheriff-{info['id']}-{user['id']}"
    data = home / "sheriff" / name
    config = data / "config.json"
    old = json.loads(config.read_text()) if config.exists() else {}
    require(not old or old["root"] == str(root), "this account already has an installation in another checkout")
    check = shlex.split(args.check) if args.check else []
    require(check or args.observe or args.dry_run, "supply --check with the local project check command")
    if check:
        executable = shutil.which(check[0])
        require(executable, "check program is unavailable")
        check[0] = str(Path(executable).absolute())
    cfg = dict(name=name, root=str(root), repo=info["full_name"], repoId=info["id"], base=info["default_branch"],
               owner=user["id"], login=user["login"], slug=slug, accept=args.accept_own, observe=args.observe,
               only=args.only, check=check, normal=profile(args.model), smart=profile(args.smart) if args.smart else None,
               autoMergeDocs=args.auto_merge_docs, autoUpdate=args.auto_update, runtimeMode=args.runtime_mode, slots=args.slots,
               worker=old.get("worker") or secrets.token_hex(5), refs=args.refs)
    require(not args.include_open_code or args.auto_merge_code, "--include-open-code requires --auto-merge-code")
    if args.auto_merge_code:
        require(all(re.fullmatch(r"(?:[\w-][\w.-]*/)*[\w-][\w.-]*/?", path) for path in args.auto_merge_code),
                "use relative file names or directories ending in / without hidden components")
        require(all(n > 0 for n in args.include_open_code), "expected positive PR numbers")
        cfg.update(autoMergeCode=args.auto_merge_code, includeOpenCode=args.include_open_code)
    if cfg["autoMergeDocs"] or cfg["autoUpdate"] or cfg.get("autoMergeCode"):
        require(args.login, "name the consenting --login with automation options")
        cfg["ci"] = merge_protection(cfg, info)
    if cfg["autoUpdate"]:
        # Verify Git supports the tree comparison before permitting any remote updates.
        git(root, "merge-tree", "--write-tree", "HEAD", "HEAD")
    route(cfg, False)
    if cfg["smart"]:
        route(cfg, True)
    target = save_workflow(cfg, directory, data, "workers.ts", args.dry_run)
    return dict(workflow=str(target), writer=cfg["login"], account=cfg["owner"], repo=cfg["repo"],
                dry_run=args.dry_run, observe=cfg["observe"], accept_own=cfg["accept"], only=args.only,
                auto_merge_docs=cfg["autoMergeDocs"], auto_update=cfg["autoUpdate"],
                auto_merge_code=args.auto_merge_code, include_open_code=args.include_open_code,
                normal=cfg["normal"], smart=cfg["smart"], slots=cfg["slots"], check=check)


def save_workflow(cfg, directory, data, template, dry_run):
    target = directory / (cfg["name"] + ".ts")
    config = data / "config.json"
    require(not target.exists() or config.is_file(), "unmanaged workflow at the target path")
    template = (HERE.parent / "templates" / template).read_text()
    content = template.replace("__CONFIG__", json.dumps(str(config))).replace("__NAME__", json.dumps(cfg["name"]))
    require(not target.exists() or target.read_text() == content,
            f"workflow definition changed. Drain existing runs and move {target} outside the workflow directory before upgrading")
    if not dry_run:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
        for file in ("workers.py", "work.py", "plan.py", "gate-status.py", "accounts.py", "reviewers.py"):
            write(data / file, (HERE / file).read_text())
        write(config, json.dumps(cfg, indent=2))
        if not target.exists():
            write(target, content)
    return target


def install_verifier(args):
    user, info = configure(args.repo)
    require(user["login"] == args.login, "unexpected verifier login")
    work.require(work.schema())
    require(not subprocess.run(["t3", "workflow", "list", "--limit", "1"], capture_output=True).returncode,
            "start T3 and enable Workflows in Labs")
    home = Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3")
    directory = Path(os.environ.get("T3CODE_WORKFLOWS") or home / "workflows")
    name = f"sheriff-{info['id']}-verify"
    data = home / "sheriff" / name
    cfg = dict(name=name, repo=info["full_name"], repoId=info["id"], base=info["default_branch"],
               owner=user["id"], login=user["login"])
    target = save_workflow(cfg, directory, data, "verify.ts", args.dry_run)
    if not args.dry_run:
        (data / "checks").mkdir(mode=0o700, exist_ok=True)
    return dict(workflow=str(target), checks=str(data / "checks"), dry_run=args.dry_run, writer=user["login"])


def live_checks(cfg):
    rows = {i["number"]: i for state in ("OPEN", "CLOSED") for i in work.issues(state, stage="Released")
            if i["stage"] == "Released" and not i["decision"] and (i["open"] or i["reason"] == "COMPLETED")
            and i["verify"] == "Live check"}
    results = [dict(number=i["number"], merge=None, result="manual")
               for i in work.pending_checks() if i["number"] not in rows]
    for number, item in rows.items():
        merges = work.task_merges(item["id"], cfg["base"])
        native = work.closing_merge(item, cfg["base"])
        merge = work.latest_merge(item, merges + ([native] if native else []))
        sha = (merge or {}).get("commit")
        status = dict(number=number, merge=sha, result="manual")
        results.append(status)
        if not work.SHA_RE.fullmatch(sha or ""):
            continue
        # Only an operator can install a check. No code, URLs or arguments from the issue or repository.
        check = HERE / "checks" / f"{number}-{sha}"
        if not check.is_file() or check.is_symlink():
            continue
        try:
            require(check.stat().st_mode & 0o022 == 0, "unsafe check permissions")
            result = subprocess.run([str(check)], env=clean_env(), cwd=HERE, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=150)
            if result.returncode == 75 and (item.get("next") or "").strip():
                status["result"] = "waiting"
                continue
            require(result.returncode == 0 and len(result.stdout) <= 4000, "production check failed")
            fresh = work.lookup(number)
            require(fresh == item, "issue changed during verification")
            work.verify_release(work.require(work.schema()), fresh, result.stdout.decode().strip(), expected=sha)
            status["result"] = "verified"
        except (Error, OSError, UnicodeError, subprocess.TimeoutExpired):
            status["result"] = "failed"
    return results


def eligible(cfg, item):
    labels = set(item["labels"])
    return (item["id"] and item["open"] and not item["decision"] and not item["needs_decision"]
            and not any(l.startswith("agent:") and l != "agent:t3" for l in labels)
            and ("model:smart" not in labels or cfg["smart"])
            and (not cfg["only"] or item["number"] == cfg["only"]))


def binding(cfg, issue):
    if not issue or plan.plannable(issue):
        return None
    comments = issue["comments"]
    acceptance = plan.accounts.acceptance(comments)
    owner = acceptance["user_id"] if acceptance else (issue["author_id"] if cfg["accept"] else None)
    if owner != cfg["owner"]:
        return None
    current = plan.current_plan(comments, cfg["slug"])
    if not current or plan.decision_of(current["body"]) or not plan.section_of(current["body"], "Decision needed"):
        return None
    for c in comments:
        if c["id"] > current["id"] and ((not c["edited"] and plan.REPLAN_COMMAND.match(c["body"]))
                or (c["bot"] and plan.bare(c["author"]) == cfg["slug"] and
                    (plan.START_MARKER.match(c["body"]) or plan.FAILED_MARKER.match(c["body"])))):
            return None
    return dict(acceptance=acceptance["id"] if acceptance else 0, plan=current["id"], version=current["version"])


def read_issue(number):
    return plan.read_issue(number, gate.gh_json)


def scan(cfg):
    items = work.issues()
    ready = work.overview(items, set(work.pull_requests(merged=False)[0]))["ready"]
    found = []
    for item in ready:
        if not eligible(cfg, item) or sum(i["id"] == item["id"] for i in items) != 1:
            continue
        key = binding(cfg, read_issue(item["number"]))
        if key:
            found.append(dict(number=item["number"], task=item["id"], url=item["url"], node=item["node"],
                              smart="model:smart" in item["labels"], autoMergeDocs=cfg.get("autoMergeDocs", False),
                              autoMergeCode=cfg.get("autoMergeCode", []),
                              autoUpdate=cfg.get("autoUpdate", False), **key))
            if len(found) == cfg["slots"]:
                break
    return dict(tasks=found, observing=cfg["observe"])


def branch(job):
    return "ai/" + job["task"]


def holder(cfg, job):
    return f"t3-{cfg['owner']}-{cfg['worker']}-{job['number']}"


def fresh(cfg, job, initial=False):
    require(not cfg["observe"], "installation is in observation mode")
    item = work.lookup(job["number"])
    issue = read_issue(job["number"])
    key = binding(cfg, issue)
    require(eligible(cfg, item) and item["node"] == job["node"] and item["id"] == job["task"]
            and ("model:smart" in item["labels"]) == job["smart"] and key
            and key["plan"] == job["plan"] and key["version"] == job["version"]
            and key["acceptance"] == job["acceptance"], "task, plan, acceptance or routing changed")
    require(item["stage"] in ("Candidate", "In progress") and all(
        not b["open"] or work.lookup(b["number"])["stage"] in ("Released", "Verified")
        for b in item["blocked_by"]), "task blocked or stage changed")
    if initial:
        require(item["stage"] == "Candidate" and not item["asked"] and not item["claimed_by"],
                "task already held or waiting for an answer")
    else:
        require(job["acceptance"] and item["claimed_by"] == holder(cfg, job), "lost claim or acceptance")
    return item, issue


def prepare(cfg, job):
    route(cfg, job["smart"])
    item, _ = fresh(cfg, job, True)
    require(not work.pull_requests(merged=False)[0].get(job["task"]), "task already has a PR")
    path = Path(cfg["root"]) / ".worktrees" / job["task"]
    require(not path.exists() and not path.parent.is_symlink(), "existing worktree needs a handoff")
    require(not remote_head(cfg, job) and not pull(cfg, job), "branch or PR already exists")
    git(cfg["root"], "fetch", remote(cfg), "refs/heads/" + cfg["base"] + ":refs/remotes/origin/" + cfg["base"], authenticated=True)
    item, _ = fresh(cfg, job, True)
    work.personal_claim(work.require(work.schema()), item, holder(cfg, job), None)
    accepted = plan.accounts.acceptance(read_issue(job["number"])["comments"])
    require(accepted and accepted["user_id"] == cfg["owner"], "acceptance missing")
    if not job["acceptance"] and cfg["accept"]:
        job["acceptance"] = accepted["id"]
    fresh(cfg, job)
    git(cfg["root"], "worktree", "add", "-b", branch(job), str(path), "origin/" + cfg["base"])
    return dict(job, path=str(path), base=git(path, "rev-parse", "HEAD"))


def check_path(cfg, job):
    path = Path(cfg["root"]) / ".worktrees" / job["task"]
    require(str(path) == job["path"] and path.resolve() == path and git(path, "branch", "--show-current") == branch(job)
            and git(path, "rev-parse", "--show-toplevel") == str(path), "wrong working tree")
    return path


def pull(cfg, job, *, expected=None):
    query = ["pr", "list", "--head", branch(job), "--state", "all", "--json",
             "number,state,url,headRefOid,headRefName,baseRefName,author,isDraft,isCrossRepository,"
             "closingIssuesReferences,title,autoMergeRequest,reviewDecision,baseRefOid,mergeStateStatus,mergeable"]
    rows = gate.gh_json(query)
    if expected:
        # GitHub can briefly return the old head or an unindexed issue link after a successful write.
        # Only repeat the read. Never retry a push, PR creation or comment here.
        for delay in (2, 4, 8):
            if rows and (len(rows) != 1 or rows[0]["state"] != "OPEN" or
                         (rows[0]["headRefOid"] == expected and rows[0]["closingIssuesReferences"])):
                break
            time.sleep(delay)
            rows = gate.gh_json(query)
        require(len(rows) == 1 and rows[0]["state"] == "OPEN" and rows[0]["headRefOid"] == expected,
                "confirm the new PR head manually")
    if not rows:
        require(not job.get("pr"), "tracked PR missing")
        return None
    require(len(rows) == 1, "ambiguous branch history")
    pr = rows[0]
    refs = pr["closingIssuesReferences"]
    require(not pr["isCrossRepository"] and pr["headRefName"] == branch(job) and pr["baseRefName"] == cfg["base"]
            and pr["author"]["login"].lower() == cfg["login"].lower() and pr["title"].endswith("(" + job["task"] + ")")
            and len(refs) == 1 and plan.closing(refs, cfg["repo"]) == [job["number"]]
            and (not job.get("pr") or job["pr"] == pr["number"]), "PR requires a supervised handoff")
    require(not pr.get("autoMergeRequest") and not pr["isDraft"], "PR is a draft or already armed for merge")
    return pr


def controls(cfg, job):
    item, issue = fresh(cfg, job)
    path = check_path(cfg, job)
    require(git(path, "rev-parse", "HEAD") == job["base"], "local HEAD changed outside this run")
    pr = pull(cfg, job)
    require((not pr and not job.get("pr")) or (pr and pr["state"] == "OPEN" and pr["headRefOid"] == job["base"]),
            "head moved or PR closed")
    return item, issue, pr


def feedback(cfg, job, pr):
    number = pr["number"]
    reviews = gate.gh_pages("repos/{owner}/{repo}/pulls/" + str(number) + "/reviews")
    pending = gate.pending_comments(gate.pull_comments(number, reviews), (), cfg["owner"])
    comments = [{"revision": gate.revision(c), "body": gate.text(c)[:4000]} for c in pending]
    require(all(c["revision"] for c in comments), "unreadable comment revision")
    head = pr["headRefOid"]
    checks = work.api([f"repos/{cfg['repo']}/commits/{head}/check-runs?per_page=100"])
    require(checks["total_count"] <= 100, "too many checks")
    required = set(cfg.get("ci", ["check"]))
    failed_ci = 0
    final = False
    failures, reviewed, passed = [], False, set()
    for c in checks["check_runs"]:
        if c["name"] == "Review" and c["app"]["slug"] == cfg["slug"]:
            if not plan.keyed_to(c["external_id"], job["version"], job["plan"]):
                continue
            reviewed = (c["conclusion"] == "success" and
                        c["external_id"] == plan.review_key(pr["baseRefOid"], job["version"], job["plan"]))
            final = reviewed and ((c.get("output") or {}).get("title") or "").startswith("Sheriff review: clean (final, ")
            if c["conclusion"] == "failure":
                marker = "sheriff-review sha=" + head
                verdict = next((r["body"] for r in reversed(reviews) if gate.is_bot(r)
                                and plan.bare(gate.author(r)) == cfg["slug"] and marker in gate.text(r)), "")
                require("stage=budget " not in verdict and "verdict=blocked" in verdict, "review budget or provider needs attention")
                failures.append(verdict[:6000])
        elif c["conclusion"] in ("timed_out", "action_required", "startup_failure", "cancelled"):
            raise Error("check needs a human retry: " + c["name"])
        elif c["conclusion"] == "failure":
            failures.append(c["name"] + " " + str(c.get("html_url")))
            if c["app"]["slug"] == "github-actions" and c["name"] in required:
                failed_ci += 1
        elif c["app"]["slug"] == "github-actions" and c["conclusion"] == "success":
            passed.add(c["name"])
    ci = required <= passed
    statuses = gate.gh_pages(f"repos/{{owner}}/{{repo}}/commits/{head}/statuses")
    merge = next((s for s in statuses if s["context"] == gate.MERGE_CONTEXT and
                  plan.bare((s.get("creator") or {}).get("login")) == cfg["slug"]), {})
    threads = work.gql("""query($owner:String!,$name:String!,$number:Int!){
        repository(owner:$owner,name:$name){pullRequest(number:$number){
        reviewThreads(first:100){pageInfo{hasNextPage} nodes{isResolved}}}}}""",
                       dict(work.names(), number=number))["repository"]["pullRequest"]["reviewThreads"]
    unresolved = threads["pageInfo"]["hasNextPage"] or any(not t["isResolved"] for t in threads["nodes"])
    return dict(comments=comments, failures=failures, requested=gate.changes_requested(reviews),
                unresolved=unresolved, gate=merge.get("state"), reviewed=reviewed, ci=ci,
                final=final, override=(merge.get("description") or "").startswith("override:"),
                onlyCiFailed=0 < failed_ci == len(failures))


def doc_path(name):
    return (re.fullmatch(r"README\.md|docs/(?:[\w-]+/)*[\w-]+\.md", name)
            and Path(name).name.lower() not in ("agents.md", "claude.md", "gemini.md", "copilot-instructions.md"))


def regular_change(meta):
    old, new, _, _, status = meta.split()
    return (int(new, 8) == (stat.S_IFREG | 0o644) and int(old[1:], 8) in (0, int(new, 8))
            and status in ("A", "M"))


def ordinary_docs(cfg, job, item, pr):
    if (not cfg.get("autoMergeDocs") or not job.get("autoMergeDocs") or job["smart"]
            or item["verify"] != "Release only" or item["priority"] not in ("P2", "P3")
            or item["author_id"] != cfg["owner"] or item["asked"] or pr["mergeStateStatus"] != "CLEAN"):
        return False
    # Inspect the complete reviewed diff, including file modes. Exclude deletes, renames and symlinks.
    base = pr["baseRefOid"]
    if git(job["path"], "merge-base", base, job["base"]) != base:
        return False
    rows = git(job["path"], "diff", "--raw", "--no-renames", base, job["base"]).splitlines()
    for row in rows:
        meta, name = row.split("\t")
        if not regular_change(meta) or not doc_path(name):
            return False
    return bool(rows)


def code_paths(cfg, job):
    # A reinstall can revoke consent. Expanding it for a running task takes its explicit PR number.
    paths = cfg.get("autoMergeCode") or []
    if job.get("pr") in cfg.get("includeOpenCode", []):
        return paths
    return [p for p in paths if p in job.get("autoMergeCode", [])]


def ordinary_code(cfg, job, item, pr, evidence):
    paths = code_paths(cfg, job)
    if (not paths or not job.get("pr") or job["smart"] or item["asked"] or item["author_id"] != cfg["owner"]
            or item["priority"] not in ("P1", "P2", "P3") or item["verify"] not in ("Release only", "Live check")
            or pr["mergeStateStatus"] != "CLEAN" or pr.get("mergeable") != "MERGEABLE"
            or pr["reviewDecision"] == "REVIEW_REQUIRED" or not evidence["final"] or evidence["override"]):
        return False
    base = pr["baseRefOid"]
    if git(job["path"], "merge-base", base, job["base"]) != base or git(job["path"], "status", "--porcelain"):
        return False
    # Use the entire immutable tree diff, not GitHub's truncated file list or the agent's report.
    raw = git(job["path"], "diff", "--raw", "-z", "--no-renames", base, job["base"]).split("\0")
    if raw[-1] or len(raw) % 2 != 1:
        return False
    code = False
    for meta, name in zip(raw[::2], raw[1::2]):
        if (not regular_change(meta)
                or any(part.startswith(".") for part in name.split("/"))
                or Path(name).name.lower() in ("agents.md", "claude.md", "gemini.md", "copilot-instructions.md", "codeowners")
                or not any(name.startswith(p) if p.endswith("/") else name == p for p in paths)):
            return False
        code |= not name.lower().endswith((".md", ".mdx", ".rst"))
    return code


def batch_ahead(cfg, job):
    # Give earlier, explicitly included PRs a chance to land before spending an update.
    # This is scheduling only. Never treat another PR's state as authority to write.
    batch = cfg.get("includeOpenCode", [])
    if job["pr"] not in batch or job.get("docsWaits", 0) >= 3:
        return None
    before = batch[:batch.index(job["pr"])]
    if not before:
        return None
    rows = gate.gh_json(["pr", "list", "--base", cfg["base"], "--author", cfg["login"], "--limit", "100",
                         "--json", "number,isDraft,mergeable,mergeStateStatus,reviewDecision"])
    return next((pr["number"] for pr in rows if pr["number"] in before and not pr["isDraft"]
                 and pr["mergeable"] != "CONFLICTING" and pr["reviewDecision"] != "CHANGES_REQUESTED"
                 and pr["mergeStateStatus"] in ("CLEAN", "BEHIND", "BLOCKED", "UNKNOWN")), None)


def code_ahead(cfg, job):
    # A courtesy delay only. Never arm, reorder or update the other person's PR.
    if job.get("docsWaits", 0) >= 3:
        return None
    prs = gate.gh_json(["pr", "list", "--base", cfg["base"], "--limit", "30", "--json",
                        "number,isDraft,reviewDecision,mergeStateStatus,autoMergeRequest,files,statusCheckRollup"])
    for pr in prs:
        if (pr["number"] == job["pr"] or pr["isDraft"] or pr["reviewDecision"] == "CHANGES_REQUESTED"
                or pr["mergeStateStatus"] in ("DIRTY", "BEHIND", "UNSTABLE")):
            continue
        if not any(not doc_path(f["path"]) for f in pr["files"]):
            continue
        if pr["autoMergeRequest"] or pr["mergeStateStatus"] == "CLEAN" or any(
                check.get("name") == "Review" and check.get("conclusion") == "SUCCESS"
                for check in pr["statusCheckRollup"] or []):
            return pr["number"]
    return None


def inspect(cfg, job):
    if job.get("pr"):
        pr = pull(cfg, job)
        if pr["state"] != "OPEN":
            return {"action": "stop", "reason": pr["state"]}
    item, issue, pr = controls(cfg, job)
    if pr and (pr["mergeStateStatus"] == "DIRTY" or pr.get("mergeable") == "CONFLICTING"):
        return dict(action="help", reason="Resolve the branch conflict manually")
    messages = issue["comments"]
    answer = ""
    if item["asked"]:
        index = next((i for i in reversed(range(len(messages))) if
                      messages[i]["user_id"] == cfg["owner"] and question_tag(job) in messages[i]["body"]), None)
        require(index is not None, "another question is open")
        answer = next((m["body"] for m in messages[index + 1:] if m["user_id"] == cfg["owner"]
                       and not m["edited"] and not m["bot"] and not m["body"].strip().startswith("/sheriff")), "")
        if not answer:
            return {"action": "wait"}
    evidence = feedback(cfg, job, pr) if pr else {}
    # PR checks can fail on the merge with a newer base while the worker still tests the old one.
    update_first = (pr and pr["mergeStateStatus"] == "BEHIND" and cfg.get("autoUpdate")
                    and job.get("autoUpdate") and evidence.get("onlyCiFailed"))
    if pr and not answer and not evidence["comments"] and (not evidence["failures"] or update_first):
        if pr["mergeStateStatus"] == "BEHIND":
            if not (cfg.get("autoUpdate") and job.get("autoUpdate")):
                return dict(action="help", reason="Branch needs a supervised update from the base branch")
            if job.get("updates", 0) >= 2:
                return dict(action="help", reason="Two automatic branch updates used")
            if item["asked"] or evidence["unresolved"] or evidence["requested"] or pr["reviewDecision"] == "CHANGES_REQUESTED":
                return dict(action="help", reason="Resolve open questions and reviews before updating")
            if pr.get("mergeable") != "MERGEABLE":
                return dict(action="wait")
            # The PR's baseRefOid can still refer to the old base after main advances.
            ref = work.api([f"repos/{cfg['repo']}/git/ref/heads/{cfg['base']}"])
            if cfg.get("autoMergeCode"):
                # Avoid spending the whole queue's review budget on the same base. One worker
                # slot serializes updates. A stalled sibling can delay others for at most 30 min.
                turn = HERE / "last-update.json"
                if turn.exists():
                    recent = json.loads(turn.read_text())
                    if recent["base"] == ref["object"]["sha"] and recent["until"] > time.time() and recent["pr"] != job["pr"]:
                        return dict(action="wait", updating=recent["pr"])
                ahead = batch_ahead(cfg, job)
                if ahead:
                    return dict(action="wait", ahead=ahead)
            return dict(action="update", target=ref["object"]["sha"])
        ready = (evidence["gate"] == "success" and evidence["ci"] and evidence["reviewed"]
                 and not evidence["unresolved"] and not evidence["requested"] and pr["reviewDecision"] != "CHANGES_REQUESTED")
        if ready and ordinary_docs(cfg, job, item, pr):
            ahead = code_ahead(cfg, job)
            if ahead:
                return dict(action="wait", ahead=ahead)
            return dict(action="merge")
        if ready and ordinary_code(cfg, job, item, pr, evidence):
            ahead = batch_ahead(cfg, job)
            if ahead:
                return dict(action="wait", ahead=ahead)
            return dict(action="merge", code=True, base=pr["baseRefOid"])
        return dict(action="wait", ready=ready, checks=evidence)
    evidence["answer"] = answer
    actionable = [job["base"], answer, evidence.get("comments"), evidence.get("failures")]
    key = hashlib.sha256(json.dumps(actionable, sort_keys=True).encode()).hexdigest()
    route(cfg, job["smart"])
    current = plan.current_plan(messages, cfg["slug"])
    return dict(action="code", key=key, issue=issue["title"], description=issue["body"][:6000],
                plan=current["body"], evidence=evidence,
                installer="gh sheriff workers install --help\n" + subprocess.check_output(
                    [sys.executable, "-I", __file__, "install", "--help"], text=True))


def refresh(cfg, job, info, target):
    # One conditional write. GitHub updates asynchronously, so only repeat reads.
    require(job.get("pr") and cfg.get("autoUpdate") and job.get("autoUpdate"), "automatic updates disabled")
    require(merge_protection(cfg, info) == cfg["ci"], "required CI changed, repeat worker installation")
    path = check_path(cfg, job)
    require(not git(path, "status", "--porcelain"), "worktree has local edits")
    state = inspect(cfg, job)
    if state["action"] in ("stop", "help") or state.get("ahead") or state.get("updating"):
        return state
    if state.get("action") != "update" or state["target"] != target:
        return dict(action="help", reason="Branch update eligibility changed. Check the PR before retrying.")
    old = job["base"]
    work.api([f"repos/{cfg['repo']}/pulls/{job['pr']}/update-branch", "-X", "PUT", "-f", "expected_head_sha=" + old])
    for delay in (1, 2, 4, 8, 16):
        time.sleep(delay)
        head = remote_head(cfg, job)
        if head and head != old:
            break
    require(head and head != old, "confirm the pending GitHub branch update manually")
    git(path, "fetch", "--no-tags", remote(cfg), "refs/heads/" + branch(job), authenticated=True)
    require(git(path, "show", "-s", "--format=%P", head) == old + " " + target, "unexpected update parents")
    require(git(path, "rev-parse", head + "^{tree}") == git(path, "merge-tree", "--write-tree", old, target),
            "unexpected merge contents")
    updated = dict(job, base=head, updates=job.get("updates", 0) + 1)
    pull(cfg, job, expected=head)
    check_path(cfg, job)
    require(git(path, "rev-parse", "HEAD") == old and not git(path, "status", "--porcelain"), "local branch changed")
    git(path, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", head)
    if code_paths(cfg, job):
        write(HERE / "last-update.json", json.dumps(dict(base=target, pr=job["pr"], until=time.time() + 1800)))
    return dict(action="published", job=updated)


def squash(cfg, job, base):
    # A conditional, synchronous squash. Never leave a request armed for a future head.
    ref = work.api([f"repos/{cfg['repo']}/git/ref/heads/{cfg['base']}"])
    if ref["object"]["sha"] != base:
        return dict(action="wait")
    result = work.api([f"repos/{cfg['repo']}/pulls/{job['pr']}/merge", "-X", "PUT",
                       "-f", "sha=" + job["base"], "-f", "merge_method=squash"])
    require(result and result.get("merged") and work.SHA_RE.fullmatch(result.get("sha") or ""),
            "confirm the conditional merge before resuming")
    return dict(action="stop", reason="MERGED", commit=result["sha"])


def merge(cfg, job, info):
    # This is a separate, non-retrying workflow step. Never authorize a future push.
    require((cfg.get("autoMergeDocs") and job.get("autoMergeDocs")) or code_paths(cfg, job), "auto-merge disabled")
    require(merge_protection(cfg, info) == cfg["ci"], "required CI changed, repeat worker installation")
    state = inspect(cfg, job)
    if state["action"] == "stop" or state.get("ahead") or state.get("updating"):
        return state
    require(state["action"] == "merge", "merge eligibility changed")
    if state.get("code"):
        checks = gate.gh_json(["pr", "checks", str(job["pr"]), "--required", "--json", "name,state"])
        required = set(cfg["ci"]) | {"Review", gate.MERGE_CONTEXT}
        require(required <= {c["name"] for c in checks} and all(c["state"] == "SUCCESS" for c in checks),
                "required checks changed or incomplete")
        return squash(cfg, job, state["base"])
    command = ["pr", "merge", str(job["pr"]), "--repo", cfg["repo"]]
    gate.gh(command + ["--auto", "--squash", "--match-head-commit", job["base"]])
    current = work.api([f"repos/{cfg['repo']}/pulls/{job['pr']}"])
    if current["merged"] and current["head"]["sha"] == job["base"]:
        return dict(action="stop", reason="MERGED")
    # A concurrent base/check change can cause the CLI to arm a later merge instead.
    if ((current.get("auto_merge") or {}).get("enabled_by") or {}).get("id") == cfg["owner"]:
        gate.gh(command + ["--disable-auto"])
    raise Error("confirm PR state and any pending auto-merge before resuming")


def question_tag(job):
    return "<!-- sheriff-question " + str(job["plan"]) + " -->"


def worker_message(text):
    # Only work.ask supplies a deliberate mention. Quoted users and teams are plain text.
    return re.sub(r"(?<!\w)@(?=[a-zA-Z0-9])", "@ ", plan.escape(text))


def ask(cfg, job, question):
    item, issue, _ = controls(cfg, job)
    if item["asked"] and any(c["user_id"] == cfg["owner"] and question_tag(job) in c["body"] for c in issue["comments"]):
        return {"asked": True}
    require(not item["asked"], "question already open")
    require(not any(question_tag(job) in c["body"] for c in issue["comments"]), "additional decision needs supervision")
    return work.ask(item, worker_message(question) + "\n\n" + question_tag(job), [cfg["login"]], False)


def pr_title(job, item):
    prefix = {"Bug": "fix", "Feature": "feat"}.get(item.get("type"), "chore")
    return prefix + ": " + item["title"][:150] + " (" + job["task"] + ")"


def pr_body(job, result):
    report = result.get("report", "").strip()
    require(report and len(report) <= 3000, "verification report must contain 1 to 3000 characters")
    if re.search(r"#\d", report):
        # A paused publication replays the saved report. Render only a single bare
        # number after a prose word, never a directive, qualified link or task link.
        ref = re.search(r"(?<!\S)[a-zA-Z]+[ \t]+#([1-9][0-9]{0,9})(?=[.,;:!?]?(?:\s|$))", report)
        require(ref and report.count("#") == 1 and ref[1] != str(job["number"])
                and not re.search(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[^\n.!?]*#"
                                  r"|://|<!--|<[/!a-z]|\]\(", report, re.I),
                "verification report has an unsafe or ambiguous issue reference. Review it before retrying")
        report = report.replace("#", "No. ")
    # Keep the protocol in local test evidence without linking to a reader's machine.
    report = re.sub(r"""(^|[\s"'=`])(https?)://(localhost|127\.0\.0\.1):([0-9]{1,5})(?=$|[\s"'`])""",
                    r"\1\2[:]//\3:\4", report, flags=re.I)
    require(len(report) <= 3000, "rendered verification report exceeds 3000 characters")
    require(not re.search(r"<!--|@|#\d|https?://|/sheriff\b(?!\.md\b)", report, re.I),
            "verification report contains a link, mention, command or hidden comment. Review it before retrying")
    return (report + "\n\nThe configured local project checks passed on the submitted tree."
            + "\n\nCloses #" + str(job["number"]))


def publish(cfg, job, result, evidence, tested):
    path = check_path(cfg, job)
    require(git(path, "write-tree") == tested and not git(path, "diff", "--name-only"), "untested changes")
    head = git(path, "rev-parse", "HEAD")
    if head != job["base"]:
        # A previous attempt may have committed, pushed, or even opened the PR.
        require(git(path, "show", "-s", "--format=%P", head) == job["base"]
                and git(path, "rev-parse", "HEAD^{tree}") == tested, "unexpected local commit")
    item, _ = fresh(cfg, job)
    require(not item["asked"], "still waiting for a decision")
    pr = pull(cfg, job)
    require(not pr or (pr["state"] == "OPEN" and pr["headRefOid"] in (job["base"], head)), "PR changed")
    body = None if pr else pr_body(job, result)
    changed = tested != git(path, "rev-parse", job["base"] + "^{tree}")
    require(changed or pr, "no initial change to publish")
    title = pr_title(job, item)
    if changed:
        require(not git(path, "diff", "--name-only", job["base"], tested, "--", ".github/workflows"), "workflow edits need supervision")
        if head == job["base"]:
            git(path, "commit", "-m", title)
            head = git(path, "rev-parse", "HEAD")
        require(git(path, "rev-parse", head + "^{tree}") == tested, "tested tree changed")
        upstream = remote_head(cfg, job)
        if upstream != head:
            require(upstream == (job["base"] if pr else None), "remote head changed")
            item, _ = fresh(cfg, job)
            require(not item["asked"] and pull(cfg, job) == pr, "question or PR changed before push")
            work.claim(work.require(work.schema()), item, holder(cfg, job))
            git(path, "push", remote(cfg), head + ":refs/heads/" + branch(job), authenticated=True)
    if not pr:
        item, _ = fresh(cfg, job)
        require(not item["asked"], "still waiting for a decision")
        require(not work.pull_requests(merged=False)[0].get(job["task"]) and remote_head(cfg, job) == head, "recheck branch and linked PRs")
        gate.gh(["pr", "create", "--base", cfg["base"], "--head", branch(job), "--title", title, "--body", body])
    pr = pull(cfg, job, expected=head)
    updated = dict(job, base=head, pr=pr["number"], prUrl=pr["url"])
    for reply in result["answers"]:
        if not any(c["revision"] == reply["revision"] for c in evidence.get("comments", [])):
            continue
        controls(cfg, updated)
        pending = feedback(cfg, updated, pr)["comments"]
        if any(c["revision"] == reply["revision"] for c in pending):
            answer = worker_message(reply["answer"].strip())
            require(answer, "empty answer")
            text = answer + "\n\n<!-- sheriff-answer " + reply["revision"] + " -->"
            work.api([f"repos/{cfg['repo']}/issues/{pr['number']}/comments", "-f", "body=" + text])
    return updated


def test(cfg, job, files):
    path = check_path(cfg, job)
    require(not cfg["observe"] and cfg["check"], "testing disabled")
    require(git(path, "rev-parse", "HEAD") == job["base"], "agent must leave the commit to Sheriff")
    if files:
        require(all(f and not f.startswith(("/", ".", "-")) and ".." not in Path(f).parts and
                    not any(p.startswith(".env") for p in Path(f).parts) for f in files), "unexpected file path")
        git(path, "--literal-pathspecs", "add", "--", *files)
    staged = set(git(path, "diff", "--cached", "--no-renames", "--name-only").splitlines())
    reported = set(files)
    allowed = staged
    if job.get("pr") and staged and reported > staged:
        # A repair may report the whole PR. Only tolerate unchanged paths from its earlier commits.
        prior = git(path, "diff", "--no-renames", "--diff-filter=AM", "--name-only", f"origin/{cfg['base']}...HEAD")
        allowed = staged.union(prior.splitlines())
    require(staged <= reported <= allowed and not git(path, "diff", "--name-only")
            and not git(path, "ls-files", "--others", "--exclude-standard"), "file list differs from edits")
    tree = git(path, "write-tree")
    result = subprocess.run(cfg["check"], cwd=path, env=clean_env(), capture_output=True, timeout=900)
    if result.returncode:
        # Keep test output out of workflow journals. The agent can inspect failures locally.
        return {"failed": True}
    require(tree == git(path, "write-tree") and not git(path, "diff", "--name-only"), "checks changed tracked files")
    return {"tree": tree}


def run(op, payload):
    cfg = json.loads((HERE / "config.json").read_text())
    job = payload.get("job", {})
    if op == "test":
        return test(cfg, job, payload["files"])
    user, info = configure(cfg["repo"])
    require((user["id"], user["login"], info["id"], info["default_branch"]) ==
            (cfg["owner"], cfg["login"], cfg["repoId"], cfg["base"]), "writer, repository or base changed")
    if op == "verify":
        require(cfg["name"] == f"sheriff-{info['id']}-verify", "use a dedicated verifier installation")
        return live_checks(cfg)
    if op == "scan":
        return scan(cfg)
    require(not cfg["observe"], "paused in observation mode")
    require(work.variable("SHERIFF_PERSONAL") == "on" and work.variable("SHERIFF_PLAN") == "on"
            and work.variable("SHERIFF_APP_SLUG") == cfg["slug"], "Sheriff settings changed")
    require(work.ID_RE.fullmatch(job["task"]), "invalid task ID")
    if op == "prepare":
        return prepare(cfg, job)
    if op == "inspect":
        return inspect(cfg, job)
    if op == "update":
        try:
            return refresh(cfg, job, info, payload["target"])
        except (Error, gate.GateError, plan.PlanError, subprocess.TimeoutExpired) as exc:
            return dict(action="help", reason="Check the PR and local branch before retrying. " + str(exc)[:180])
    if op == "merge":
        try:
            return merge(cfg, job, info)
        except (Error, gate.GateError, plan.PlanError, subprocess.TimeoutExpired) as exc:
            return dict(action="help", reason="Confirm the PR and merge result before retrying. " + str(exc)[:180])
    if op == "clear":
        state = inspect(cfg, job)
        require(state.get("key") == payload["key"] and state["evidence"]["answer"], "no current answer")
        return work.ask(work.lookup(job["number"]), "", [], True)
    if op == "ask":
        return ask(cfg, job, payload["question"])
    if op == "publish":
        return publish(cfg, job, payload["result"], payload["evidence"], payload["tree"])
    raise Error("unknown worker action")


def main():
    parser = argparse.ArgumentParser(prog="gh sheriff workers")
    commands = parser.add_subparsers(dest="cmd", required=True)
    verifier = commands.add_parser("install-verifier", help="install one quiet production verification workflow for the repository")
    verifier.add_argument("--repo", required=True, help="owner/name")
    verifier.add_argument("--login", required=True, help="expected GitHub writer")
    verifier.add_argument("--dry-run", action="store_true")
    add = commands.add_parser("install", help="install one local T3 workflow using your personal GitHub account")
    add.add_argument("--dry-run", action="store_true", help="check the writer and print the proposed setup without writing")
    add.add_argument("--observe", action="store_true", help="scan without starting agents or writing to GitHub")
    add.add_argument("--login", help="expected personal GitHub login")
    add.add_argument("--accept-own", action="store_true", help="allow claims to accept your own issues and future AI costs")
    add.add_argument("--auto-merge-docs", action="store_true", help="opt in to native auto-merge of protected release-only documentation")
    add.add_argument("--auto-merge-code", metavar="PATH", action="append", default=[],
                     help="allow protected code merges for an exact file or directory ending in / (repeatable)")
    add.add_argument("--include-open-code", metavar="PR", type=int, nargs="+", default=[],
                     help="also allow these existing worker PR numbers under the same code policy")
    add.add_argument("--auto-update", action="store_true", help="update new worker PRs from the protected base at most twice")
    add.add_argument("--only", type=int, help="restrict the pilot to this issue number")
    add.add_argument("--check", help="test program with arguments, run without a shell in the task worktree")
    add.add_argument("--model", default=DEFAULT, help="T3 provider instance and model, separated by a colon")
    add.add_argument("--smart", default="", nargs="?", const=SMART, help="enable the model:smart route")
    add.add_argument("--runtime-mode", choices=("auto", "auto-accept-edits", "approval-required", "full-access"),
                     default="auto", help="T3 agent permissions. Only enable full access on a trusted host.")
    add.add_argument("--slots", type=int, choices=range(1, 5), default=1)
    add.add_argument("--refs", help="absolute Vaultwarden refs file for GH_TOKEN, used only for GitHub operations")
    runtime = commands.add_parser("run", help=argparse.SUPPRESS)
    runtime.add_argument("op")
    args = parser.parse_args()
    if args.cmd == "install-verifier":
        result = install_verifier(args)
    elif args.cmd == "install":
        if args.refs:
            refs = Path(args.refs).resolve(strict=True)
            args.refs = str(refs)
            entries = [s for s in refs.read_text().splitlines() if s.strip() and not s.startswith("#")]
            require(len(entries) == 1 and entries[0].startswith("GH_TOKEN=vw://"), "expected a GH_TOKEN Vaultwarden reference")
            if not os.environ.get("SHERIFF_WRITER_CHECK"):
                os.environ["SHERIFF_WRITER_CHECK"] = "1"
                os.environ["VW_RUN_LOCK_TIMEOUT_S"] = "60"
                os.execvp("vw-run", ["vw-run", "--env-file=" + args.refs, "--", sys.executable, "-I", __file__, *sys.argv[1:]])
        result = install(args)
    else:
        result = run(args.op, {} if args.op == "verify" else json.load(sys.stdin))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (Error, gate.GateError, plan.PlanError, OSError, subprocess.TimeoutExpired) as exc:
        sys.exit(str(exc)[:400])
