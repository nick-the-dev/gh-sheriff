#!/usr/bin/env python3
"""Sheriff review: reserve a round as the gate App, prepare a pull request for the reviewer, read its verdict, and
publish it as the gate App.

The verdict that counts is the App's `Review` check run on the head (only that App can change it); the pull request
review that reserves the round and then carries the verdict is for people and agent tools to read."""
import argparse
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

VERDICT_LINE = re.compile(r"^\s*VERDICT:\s*(CLEAN|BLOCKED)\s*$")
DIFF_LIMIT = 800_000
BODY_LIMIT = 8_000
COMMENT_LIMIT = 60_000
CHECK_NAME = "Review"
SHA = re.compile(r"[0-9a-f]{40}")
DEFAULT_FINAL = ("claude", "claude-opus-5-5")
MARKER = re.compile(r"<!--\s*sheriff-review\s+sha=([0-9a-f]{40})\s+base=([0-9a-f]{40})(?:\s+patch=[0-9a-f]{40})?\s+stage=(first|final|budget|reuse)\s+model=(\S+)\s+verdict=(clean|blocked)\s*-->")
START = re.compile(r"<!--\s*sheriff-start\s+sha=([0-9a-f]{40})\s+base=([0-9a-f]{40})\s+plan=(first|final)\s*-->")
FAILED = re.compile(r"<!-- sheriff-failed sha=([0-9a-f]{40}) base=([0-9a-f]{40}) calls=(none|first|final|both) resume=(first|final) -->")
RESERVATION = re.compile(r"<!-- sheriff-run id=([0-9]+) attempt=([0-9]+) plan=([0-9]+\.[0-9]+) acceptance=([0-9]+) -->")
UNLOCK = re.compile(r"\s*/sheriff review\s*")
FIRST_PASS = "<!-- sheriff-first-pass -->"
DOCS_SUFFIXES = (".md", ".mdx", ".rst")
RULE_FILES = ("agents.md", "claude.md", "gemini.md", "copilot-instructions.md")
REVIEWS_QUERY = """query($owner:String!,$name:String!,$number:Int!,$cursor:String){repository(owner:$owner,name:$name){pullRequest(number:$number){
  author{login} reviews(first:100,after:$cursor){pageInfo{hasNextPage endCursor} nodes{author{login} body lastEditedAt editor{login}}}}}}"""
_SPEC = importlib.util.spec_from_file_location("sheriff_reviewers", pathlib.Path(__file__).with_name("reviewers.py"))
reviewers = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(reviewers)
_PLAN_SPEC = importlib.util.spec_from_file_location("sheriff_plan", pathlib.Path(__file__).with_name("plan.py"))
planner = importlib.util.module_from_spec(_PLAN_SPEC)
_PLAN_SPEC.loader.exec_module(planner)
accounts = planner.accounts


class ReviewError(Exception):
    pass


class FailedReview(ReviewError):
    """Deliver the failed attempt to the App instead of stranding its reservation."""
    def __init__(self, record, stage, reason, calls):
        body = f"{stage} review failed: {reason}"
        super().__init__(body)
        self.record = dict(record, stage="failed", model="none", verdict="blocked", body=body,
                           calls="both" if len(calls) == 2 else next(iter(calls), "none"),
                           resume=stage)


def run(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode:
        raise ReviewError(" ".join(args[:3]) + " failed: " + (result.stderr or result.stdout).strip()[:300])
    return result.stdout


def gh_json(args):
    try:
        return json.loads(run(["gh"] + args))
    except ValueError as exc:
        raise ReviewError("gh returned invalid JSON") from exc


def output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    lines = "".join(key + "=" + str(value) + "\n" for key, value in values.items())
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(lines)
    print(json.dumps({key: value for key, value in values.items() if key not in ("verdict", "stage", "counts")}), flush=True)


def bare(login):
    return str(login or "").removesuffix("[bot]")


def verdict_stage(check):
    output = check.get("output") or {}
    try:
        stage = (json.loads(output.get("text") or "{}") or {}).get("stage")
    except (ValueError, AttributeError):
        stage = None
    found = re.search(r"\((first|final|budget|reuse), ", str(output.get("title") or ""))
    return stage or (found.group(1) if found else "")


def verdict_stages(head, key, slug):
    try:
        data = gh_json(["api", "repos/{owner}/{repo}/commits/" + head + "/check-runs?check_name=" + CHECK_NAME + "&per_page=100"])
    except ReviewError as exc:
        if accounts.enabled():
            raise
        print("::warning title=Sheriff review::cannot read earlier Review check runs (" + str(exc)[:160] + "); reviewing anyway", flush=True)
        return set()
    return {verdict_stage(check) for check in (data or {}).get("check_runs", [])
            if (check.get("app") or {}).get("slug") == slug and check.get("status") == "completed" and check.get("external_id") == key}


def reviewed(head, key, slug):
    return bool(verdict_stages(head, key, slug) - {"budget"})


def pr_plan(view, slug):
    issue = planner.task_issue(view, os.environ["GH_REPO"], gh_json)
    found = issue and planner.current_plan(issue["comments"], slug)
    return (issue["number"], found["version"], found["id"]) if found else (0, 0, 0)


def prepare(number, checkout, out, default_branch, head, base_sha, plan_issue=0, plan_version=0, app="", plan_id=0):
    if run(["git", "rev-parse", "HEAD"], cwd=checkout).strip() != head or \
            run(["git", "merge-base", "origin/" + default_branch, "HEAD"], cwd=checkout).strip() != base_sha:
        return output(skip="head moved", pr=number, head=head, base=base_sha)
    current = None
    if plan_issue:
        issue = planner.read_issue(plan_issue, gh_json)
        current = issue and planner.current_plan(issue["comments"], app)
        if not current or current["version"] != plan_version or current["id"] != plan_id:
            return output(skip="plan moved", pr=number, head=head, base=base_sha)
    # The action checks out base/ separately, possibly after pr/ fetched the default branch.
    rules_sha = run(["git", "rev-parse", "HEAD"], cwd=pathlib.Path(checkout).with_name("base")).strip()
    view = gh_json(["pr", "view", str(number), "--json", "title,body,url"])
    diff = run(["git", "diff", "--no-color", "--stat", "--patch", base_sha + ".." + head], cwd=checkout)
    out.mkdir(parents=True, exist_ok=True)
    truncated = len(diff) > DIFF_LIMIT
    if current:
        (out / "plan.md").write_text(current["body"])
    (out / "diff.patch").write_text(diff[:DIFF_LIMIT] + ("\n[diff truncated by Sheriff]\n" if truncated else ""))
    (out / "pr.json").write_text(json.dumps({"number": number, "url": view.get("url"), "base": default_branch, "base_sha": base_sha, "head": head,
                                             "rules_sha": rules_sha, "rules_at_merge_base": rules_sha == base_sha,
                                             "diff_truncated": truncated,
                                             "title": str(view.get("title") or "")[:300],
                                             "body": str(view.get("body") or "")[:BODY_LIMIT]}, indent=2))
    return output(skip="", pr=number, head=head, base=base_sha)


def is_bot(row):
    user = row.get("user") or {}
    return user.get("type") == "Bot" or str(user.get("login") or "").endswith("[bot]")


def flat(pages):
    return [row for page in (pages or []) for row in (page if isinstance(page, list) else [page]) if isinstance(row, dict)]


def app_reviews(number, slug):
    owner, name = os.environ["GH_REPO"].split("/", 1)
    rows, cursor, author = [], None, ""
    while True:
        args = ["api", "graphql", "-f", "query=" + REVIEWS_QUERY, "-F", "owner=" + owner, "-F", "name=" + name, "-F", "number=" + str(number)]
        data = gh_json(args + (["-f", "cursor=" + cursor] if cursor else []))
        pull = (((data or {}).get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        author = ((pull.get("author") or {}).get("login")) or author
        page = pull.get("reviews") or {}
        rows += [node for node in page.get("nodes") or [] if bare((node.get("author") or {}).get("login")) == slug]
        if not (page.get("pageInfo") or {}).get("hasNextPage"):
            return author, rows
        cursor = page["pageInfo"]["endCursor"]


def unlocker(login, author, listed):
    if not login or login == author or login.endswith("[bot]"):
        return False
    if login.lower() in listed:
        return True
    try:
        role = gh_json(["api", "repos/{owner}/{repo}/collaborators/" + login + "/permission"]).get("role_name")
    except ReviewError:
        return False
    return role in ("admin", "maintain")


def active_attempt(run_id, attempt):
    try:
        run = gh_json(["api", "repos/{owner}/{repo}/actions/runs/" + run_id])
    except ReviewError as exc:
        if "(HTTP 404)" in str(exc):  # A deleted workflow run cannot still own this round.
            return False
        raise
    if not isinstance(run, dict) or not run.get("status") or not run.get("run_attempt"):
        raise ReviewError("cannot determine the status of Sheriff workflow run " + run_id)
    return str(run["run_attempt"]) == attempt and run["status"] != "completed"


def history(number, slug, listed=(), target=None):
    """Count prior rounds, or return None if a live attempt already owns this target."""
    author, reviews = app_reviews(number, slug)
    counts = {"first": 0, "final": 0, "unlocks": 0, "edited": False}
    last_edit = ""
    for review in reviews:
        if review.get("lastEditedAt") and bare((review.get("editor") or {}).get("login")) != slug:
            last_edit = max(last_edit, review["lastEditedAt"])
            counts["final"] += 1
            continue
        lines = str(review.get("body") or "").rstrip().splitlines()
        failed = FAILED.fullmatch(lines[-1].strip()) if lines else None
        if failed:
            for stage in ("first", "final"):
                if failed[3] in (stage, "both"):
                    counts[stage] += 1
            held = RESERVATION.fullmatch(lines[-2]) if len(lines) >= 2 else None
            if held and failed[3] in ("first", "both") and failed[4] == "final" and (failed[1], failed[2], held[3], held[4]) == target:
                counts["resume_final"] = True
            continue
        match = (MARKER.fullmatch(lines[-1].strip()) or START.fullmatch(lines[-1].strip())) if lines else None
        # Reserve jobs are serialized per PR. A second review job would cancel the original.
        if target and match and match.re is START and len(lines) >= 2 and not review.get("lastEditedAt"):
            held = RESERVATION.fullmatch(lines[-2])
            if held and (match[1], match[2], held[3], held[4]) == target and active_attempt(held[1], held[2]):
                return None
        if match and match.group(3) in ("first", "final"):
            counts[match.group(3)] += 1
        if match and match.re is MARKER and match.group(3) != "first" and lines[-2:-1] == [FIRST_PASS]:
            counts["first"] += 1
            held = RESERVATION.fullmatch(lines[-3]) if len(lines) >= 3 else None
            if match[3] == "budget" and held and (match[1], match[2], held[3], held[4]) == target:
                counts["resume_final"] = True
    comments = flat(gh_json(["api", "--paginate", "--slurp", "repos/{owner}/{repo}/issues/" + str(number) + "/comments"]))
    unlocks = [row["created_at"] for row in comments if UNLOCK.fullmatch(str(row.get("body") or ""))
               and row.get("created_at") and row.get("updated_at") == row.get("created_at")
               and unlocker(str((row.get("user") or {}).get("login") or ""), author, listed)]
    counts["unlocks"] = len(unlocks)
    counts["edited"] = bool(last_edit) and not any(at >= last_edit for at in unlocks)
    return counts


def docs_only(name_status):
    entries = [line.split("\t") for line in name_status.splitlines() if line.strip()]
    if not entries:
        return False
    for entry in entries:
        status, path = entry[0], entry[-1]
        lowered = path.lower()
        if status not in ("A", "M") or not lowered.endswith(DOCS_SUFFIXES) or lowered.rsplit("/", 1)[-1] in RULE_FILES:
            return False
        if lowered.startswith((".github/", ".sheriff/", ".claude/", ".cursor/")):
            return False
    return True


def plan(counts, first_spec, docs, first_rounds, final_rounds):
    first = first_spec is not None and counts["first"] < first_rounds
    final = counts["final"] < final_rounds + counts["unlocks"]
    return {"first": first, "final": final, "docs": docs}


def verdict_of(text):
    lines = text.rstrip().splitlines()
    match = VERDICT_LINE.match(lines[-1]) if lines else None
    if not match:
        raise ReviewError("the reviewer's last line is not 'VERDICT: CLEAN' or 'VERDICT: BLOCKED'")
    return match.group(1).lower(), "\n".join(lines[:-1]).strip()[:COMMENT_LIMIT]


def review_run(pr, head, base_sha, workdir, prompt, first_spec, final_spec, first_rounds, final_rounds, counts, docs, runner=None, plan_version=0,
               plan_id=0):
    runner = runner or reviewers.run
    steps = plan(counts, first_spec, docs, first_rounds, final_rounds)
    record = {"pr": int(pr), "head": head, "base": base_sha, "usage": [], "docs_only": docs, "plan": plan_version, "plan_id": plan_id}
    calls = []
    notice = "Resuming the final review after a previous attempt.\n\n" if counts.get("resume_final") else ""

    def run_pass(stage, spec):
        nonlocal notice
        calls.append(stage)
        try:
            result = runner(spec, prompt, workdir)
        except accounts.Paused as exc:
            calls.pop()  # The personal runner stopped before invoking the provider.
            raise FailedReview(record, stage, notice + str(exc), calls) from None
        except reviewers.EmptyResult as exc:
            record["usage"].append({"stage": stage, "provider": spec[0], "model": spec[1], "usage": exc.usage})
            if stage == "first":
                notice = f"First review returned no answer. {exc}.\n\n"
                return None
            raise FailedReview(record, stage, notice + str(exc), calls) from None
        except reviewers.ReviewerError as exc:
            raise FailedReview(record, stage, notice + str(exc), calls) from None
        record["usage"].append({"stage": stage, "provider": result["provider"], "model": result["model"], "usage": result["usage"]})
        try:
            verdict, body = verdict_of(result["text"])
        except ReviewError as exc:
            raise FailedReview(record, stage, notice + str(exc), calls) from None
        return dict(record, stage=stage, model=result["model"], verdict=verdict, body=notice + body)

    if counts.get("edited"):
        return dict(record, stage="budget", model="none", verdict="blocked",
                    body="An earlier Sheriff review on this pull request was edited, so the rounds already used cannot be counted. "
                         "A maintainer decides: comment `/sheriff review` to allow a fresh review, then push.")
    if steps["first"]:
        first = run_pass("first", first_spec)
        if first and (first["verdict"] == "blocked" or docs):
            return first
    if steps["final"]:
        return run_pass("final", final_spec)
    return dict(record, stage="budget", model="none", verdict="blocked",
                body=notice + "Review budget used: " + str(counts["first"] + len(calls)) + " cheap and " + str(counts["final"]) + " final reviews on this "
                     "pull request. A person decides now: comment `/sheriff review` to allow one more final review. It runs on the next push, "
                     "or start it at once with `gh workflow run sheriff.yml -f pr=" + str(pr) + " -f review=true`.")


PERSONAL_PR = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
 pullRequest(number:$number){state isDraft headRefOid baseRefName title author{... on User{databaseId}}
 closingIssuesReferences(first:2){totalCount nodes{number repository{nameWithOwner}}}}}}"""


def review_account(pr, head, branch, slug, version, plan_id):
    repo = os.environ["GH_REPO"]
    owner, name = repo.split("/")
    data = gh_json(["api", "graphql", "-f", "query=" + PERSONAL_PR, "-f", "owner=" + owner,
                    "-f", "name=" + name, "-F", "number=" + str(pr)])
    view = data["data"]["repository"]["pullRequest"]
    if not view or view["headRefOid"] != head or view["state"] != "OPEN" or view["isDraft"] or view["baseRefName"] != branch:
        raise accounts.Paused("the pull request changed")
    links = view["closingIssuesReferences"]
    if links["totalCount"] != 1 or len(links["nodes"]) != 1 or links["nodes"][0]["repository"]["nameWithOwner"].lower() != repo.lower():
        raise accounts.Paused("include exactly one closing reference to a task in this repository")
    issue = planner.read_issue(links["nodes"][0]["number"], gh_json)
    named = planner.PR_TASK.search(view["title"])
    if not issue or planner.plannable(issue) or (named and planner.task_id(issue["title"]) != named.group(1)):
        raise accounts.Paused("the pull request must match the linked task")
    current = planner.current_plan(issue["comments"], slug)
    if version and (not current or (current["version"], current["id"]) != (version, plan_id)):
        raise accounts.Paused("the plan changed")
    return accounts.resolve(issue, pr, head, (view.get("author") or {}).get("databaseId")), issue


def review_models(args, counts):
    binding = counts.get("account")
    return (None if counts.get("resume_final") else accounts.model(binding, "first", reviewers.parse_spec(args.first_pass)),
            accounts.model(binding, "final", reviewers.parse_spec(args.final) or DEFAULT_FINAL))


def reserve(args):
    login = os.environ.get("GH_ACTOR_LOGIN", "").strip()
    if not login:
        raise ReviewError("GH_ACTOR_LOGIN is not set: run review.py reserve through app-token.py as the gate App")
    slug, planning = bare(login), planner.planning_on(args.plan)
    empty = {"head": "", "base": "", "review_id": "", "counts": "", "plan_issue": 0, "plan_version": 0, "plan_id": 0, "app": slug}
    view = gh_json(["pr", "view", str(args.pr), "--json", "state,isDraft,baseRefName,headRefOid" + (",title,closingIssuesReferences" if planning else "")])
    if str(view.get("state") or "").upper() != "OPEN":
        return output(skip="not open", **empty)
    if view.get("isDraft"):
        return output(skip="draft", **empty)
    if not args.default_branch or view.get("baseRefName") != args.default_branch:
        return output(skip="not into the default branch", **empty)
    head = str(view.get("headRefOid") or "")
    if not SHA.fullmatch(head):
        raise ReviewError("the pull request head is malformed")
    compare = gh_json(["api", "repos/{owner}/{repo}/compare/" + args.default_branch + "..." + head]) or {}
    base_sha = str((compare.get("merge_base_commit") or {}).get("sha") or "")
    if not SHA.fullmatch(base_sha):
        raise ReviewError("the merge base is malformed")
    plan_issue, plan_version, plan_id = 0, 0, 0
    if planning:
        try:
            plan_issue, plan_version, plan_id = pr_plan(view, slug)
        except planner.PlanError:
            known = planner.closing(view.get("closingIssuesReferences"), os.environ["GH_REPO"])
            return output(skip="could not read the plan on #" + str(known[0] if known else args.pr), **dict(empty, head=head, base=base_sha))
    empty = dict(empty, head=head, base=base_sha, plan_issue=plan_issue, plan_version=plan_version, plan_id=plan_id)
    stages = verdict_stages(head, planner.review_key(base_sha, plan_version, plan_id), slug)
    if stages - {"budget"}:
        return output(skip="already reviewed at this head and base", **empty)
    listed = tuple(name.strip().lower() for name in (args.unlock_authors or "").split(",") if name.strip())
    binding = None
    if accounts.enabled():
        try:
            if planning and not plan_version:
                raise accounts.Paused("the linked task needs a current plan")
            binding, issue = review_account(args.pr, head, args.default_branch, slug, plan_version, plan_id)
        except accounts.Paused as exc:
            body = "Sheriff paused review. " + str(exc) + "."
            _, reviews = app_reviews(args.pr, slug)
            if not any(row["body"] == body for row in reviews):
                gh_json(["api", "-X", "POST", "repos/{owner}/{repo}/pulls/" + str(args.pr) + "/reviews",
                         "-f", "event=COMMENT", "-f", "commit_id=" + head, "-f", "body=" + body])
            return output(skip=str(exc), **empty)
    plan_ref = f"{plan_version}.{plan_id}"
    acceptance = str(binding["acceptance"]) if binding else "0"
    counts = history(args.pr, slug, listed, (head, base_sha, plan_ref, acceptance))
    if counts is None:
        return output(skip="review already in progress", **empty)
    if binding:
        counts.update(account=binding, app=slug, branch=args.default_branch)
    first_spec, final_spec = review_models(args, counts)
    steps = plan(counts, first_spec, False, args.first_rounds, args.final_rounds)
    packed = json.dumps(counts, separators=(",", ":"))
    if counts["edited"] or not (steps["first"] or steps["final"]):
        if "budget" in stages:
            return output(skip="review budget used at this head", **empty)
        record = review_run(args.pr, head, base_sha, "", "", first_spec, final_spec, args.first_rounds, args.final_rounds, counts, False,
                            plan_version=plan_version, plan_id=plan_id)
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "verdict.json"
            path.write_text(json.dumps(record))
            post(path, args.default_branch)
        return output(skip="decided", **dict(empty, counts=packed))
    stage = "first" if steps["first"] else "final"
    server, repo, run_id = (os.environ.get(name, "").strip() for name in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    link = " ([workflow run](" + server + "/" + repo + "/actions/runs/" + run_id + "))" if server and repo and run_id else ""
    if counts.get("account"):
        link += ". " + accounts.payer_notice(issue, binding) + " If interrupted, check the workflow before retrying."
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    reservation = f"<!-- sheriff-run id={run_id} attempt={attempt} plan={plan_ref} acceptance={acceptance} -->\n" if run_id else ""
    body = ("Sheriff review reserved at head `" + head[:12] + "`" + link
            + "\nIf the run has ended and this notice is still here, no verdict was posted.\n\n" + reservation
            + "<!-- sheriff-start sha=" + head + " base=" + base_sha + " plan=" + stage + " -->")
    created = gh_json(["api", "-X", "POST", "repos/{owner}/{repo}/pulls/" + str(args.pr) + "/reviews",
                       "-f", "event=COMMENT", "-f", "commit_id=" + head, "-f", "body=" + body]) or {}
    review_id = str(created.get("id") or "")
    if not review_id.isdigit():
        raise ReviewError("GitHub returned no id for the reservation review")
    return output(skip="", **dict(empty, review_id=review_id, counts=packed))


def round_counts(text):
    try:
        counts = json.loads(text)
    except ValueError:
        counts = None
    if not isinstance(counts, dict) or not all(type(counts.get(key)) is int for key in ("first", "final", "unlocks")):
        raise ReviewError("the round counts from the reservation are malformed")
    return counts


def run_reviews(args):
    counts = round_counts(args.counts)

    def check():
        try:
            binding, _ = review_account(args.pr, args.head, counts["branch"], counts["app"], args.plan_version, args.plan_id)
        except (ReviewError, planner.PlanError):
            raise accounts.Paused("could not verify review authorization on GitHub") from None
        return binding

    operation = f"review-{args.pr}-{args.head}-{args.base}-{args.plan_id}-"
    first, final = review_models(args, counts)
    stages = iter(["first", "final"] if first and counts["first"] < args.first_rounds else ["final"])
    invoke = accounts.runner(reviewers, counts.get("account"), check, lambda: operation + next(stages))
    try:
        record = review_run(args.pr, args.head, args.base, args.workdir, pathlib.Path(args.prompt).read_text(),
                            first, final,
                            args.first_rounds, args.final_rounds, counts,
                            docs_only(run(["git", "diff", "--name-status", "--no-renames", args.base + "..HEAD"], cwd=args.checkout)),
                            invoke, plan_version=args.plan_version, plan_id=args.plan_id)
    except FailedReview as exc:
        record = exc.record
        print(json.dumps({"error": str(exc)}), file=sys.stderr, flush=True)
    pathlib.Path(args.out).write_text(json.dumps(record))
    return output(verdict=record["verdict"], stage=record["stage"], pr=args.pr, head=args.head)


def failure_comment(record, held):
    reservation = RESERVATION.fullmatch(held[-2]) if len(held) >= 2 else None
    calls, resume = record.get("calls"), record.get("resume")
    if not reservation or reservation[3] != f"{record.get('plan', 0)}.{record.get('plan_id', 0)}" or \
            calls not in ("none", "first", "final", "both") or resume not in ("first", "final"):
        raise ReviewError("the failure does not match the reserved review")
    run_id = reservation[1]
    if os.environ.get("GITHUB_RUN_ID", run_id) != run_id or os.environ.get("GITHUB_RUN_ATTEMPT", reservation[2]) != reservation[2]:
        raise ReviewError("this failure belongs to another run or attempt")
    server = os.environ.get("GITHUB_SERVER_URL", "")
    link = f"[Workflow run]({server}/{os.environ['GH_REPO']}/actions/runs/{run_id})"
    note = "No provider call was made in this attempt. " if calls == "none" else ""
    if reservation[4] != "0":
        note += "Check the personal usage receipt before retrying a failed call. "
    return (f"**Sheriff review stopped** at head `{record['head'][:12]}`. {link}.\n\n"
            + planner.escape(record["body"])[:1000] + "\n\n" + note + "No verdict was issued.\n\n" + held[-2] + "\n"
            + f"<!-- sheriff-failed sha={record['head']} base={record['base']} calls={calls} resume={resume} -->")


def comment(record, reservation=""):
    head = record["head"]
    first = record["stage"] != "first" and any(step["stage"] == "first" for step in record.get("usage", []))
    advisor = "".join(reviewers.advisor_note(step.get("usage", {})) for step in record.get("usage", []) if step["stage"] == "final")
    return (planner.ICON + "**Sheriff review** (" + record["stage"] + ", `" + record["model"] + "`, head `" + head[:12] + "`): **" + record["verdict"] + "**\n\n"
            + advisor
            + (record["body"] or "No findings.").replace("<!--", "&lt;!--")[:COMMENT_LIMIT] + "\n\n"
            + (reservation + "\n" if first and reservation and record["stage"] == "budget" else "")
            + (FIRST_PASS + "\n" if first else "") + "<!-- sheriff-review sha=" + head + " base=" + record["base"]
            + " stage=" + record["stage"] + " model=" + record["model"]
            + " verdict=" + record["verdict"] + " -->")


def post(path, default_branch, review_id=""):
    record = json.loads(pathlib.Path(path).read_text())
    if not all(re.fullmatch(r"[0-9a-f]{40}", str(record.get(key) or "")) for key in ("head", "base")) or record.get("verdict") not in ("clean", "blocked"):
        raise ReviewError("the verdict file is malformed")
    failed = record.get("stage") == "failed"
    if failed and (not review_id or record["verdict"] != "blocked"):
        raise ReviewError("a failed attempt requires an open reservation and cannot approve")
    if record.get("stage") not in ("first", "final", "budget", "failed"):
        raise ReviewError("the review stage is malformed")
    if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,80}", str(record.get("model") or "")):
        raise ReviewError("the model name is malformed")
    if review_id and not re.fullmatch(r"[0-9]{1,20}", str(review_id)):
        raise ReviewError("the review id is malformed")
    plan_version, plan_id = record.get("plan", 0), record.get("plan_id", 0)
    if type(plan_version) is not int or plan_version < 0:
        raise ReviewError("the plan version is malformed")
    if type(plan_id) is not int or plan_id < 0 or (plan_id > 0) != (plan_version > 0):
        raise ReviewError("the plan comment id is malformed")
    slug = bare(os.environ.get("GH_ACTOR_LOGIN", "").strip())
    if not slug:
        raise ReviewError("GH_ACTOR_LOGIN is not set: run review.py post through app-token.py as the gate App")
    reviews = "repos/{owner}/{repo}/pulls/" + str(record["pr"]) + "/reviews"
    if review_id:
        held = gh_json(["api", reviews + "/" + str(review_id)]) or {}
        lines = str(held.get("body") or "").rstrip().splitlines()
        marker = START.fullmatch(lines[-1].strip()) if lines else None
        if (bare(str((held.get("user") or {}).get("login") or "")) != slug or not marker
                or marker.group(1) != record["head"] or marker.group(2) != record["base"]):
            raise ReviewError("review " + str(review_id) + " is not this round's open reservation; nothing is posted")
    current = gh_json(["pr", "view", str(record["pr"]), "--json", "headRefOid,state,baseRefName"])
    moved = current.get("headRefOid") != record["head"]
    body = pathlib.Path(path).with_suffix(".md")
    held_run = lines[-2] if review_id and len(lines) >= 2 and RESERVATION.fullmatch(lines[-2]) else ""
    message = failure_comment(record, lines) if failed else comment(record, held_run)
    body.write_text(("This review is of an earlier head; the pull request has moved on.\n\n" if moved else "") + message)
    if review_id:
        run(["gh", "api", "-X", "PUT", reviews + "/" + str(review_id), "-F", "body=@" + str(body)])
    else:
        run(["gh", "api", "-X", "POST", reviews, "-f", "event=COMMENT", "-F", "body=@" + str(body)]
            + ([] if moved else ["-f", "commit_id=" + record["head"]]))
    if moved:
        return output(posted="false", reason="head moved; the round is recorded")
    key = planner.review_key(record["base"], plan_version, plan_id)
    if reviewed(record["head"], key, slug):
        return output(posted="false", reason="this head and base already have a Review verdict")
    if failed:
        # A failed check blocks merging but cannot satisfy the plan or prevent a later real verdict.
        key += "/failed"
    check = pathlib.Path(path).with_suffix(".check.json")
    check.write_text(json.dumps({
        "name": CHECK_NAME, "head_sha": record["head"], "status": "completed",
        "conclusion": "success" if record["verdict"] == "clean" else "failure", "external_id": key,
        "output": {"title": "Sheriff review stopped without a verdict" if failed else "Sheriff review: " + record["verdict"] + " (" + record["stage"] + ", " + record["model"] + ")",
                   "summary": (record["body"] or "No findings.")[:COMMENT_LIMIT],
                   "text": json.dumps({"sheriff_usage": 1, "stage": record["stage"], "usage": record.get("usage", [])})}}))
    run(["gh", "api", "-X", "POST", "repos/{owner}/{repo}/check-runs", "--input", str(check)])
    if failed:
        raise ReviewError("review stopped without a verdict; see the failure on the pull request")
    return output(posted="true", reason="")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="review.py")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("reserve")
    v.add_argument("--pr", type=int, required=True)
    v.add_argument("--default-branch", default=os.environ.get("SHERIFF_DEFAULT_BRANCH", ""))
    v.add_argument("--first-pass", default="")
    v.add_argument("--final", default="")
    v.add_argument("--first-rounds", type=int, default=3)
    v.add_argument("--final-rounds", type=int, default=3)
    v.add_argument("--unlock-authors", default="")
    v.add_argument("--plan", default="")
    p = sub.add_parser("prepare")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--checkout", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--default-branch", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--plan-issue", type=int, default=0)
    p.add_argument("--plan-version", type=int, default=0)
    p.add_argument("--app", default="")
    p.add_argument("--plan-id", type=int, default=0)
    r = sub.add_parser("run")
    r.add_argument("--pr", type=int, required=True)
    r.add_argument("--head", required=True)
    r.add_argument("--base", required=True)
    r.add_argument("--checkout", required=True)
    r.add_argument("--workdir", required=True)
    r.add_argument("--prompt", required=True)
    r.add_argument("--first-pass", default="")
    r.add_argument("--final", default="")
    r.add_argument("--first-rounds", type=int, default=3)
    r.add_argument("--final-rounds", type=int, default=3)
    r.add_argument("--out", required=True)
    r.add_argument("--counts", required=True)
    r.add_argument("--plan-version", type=int, default=0)
    r.add_argument("--plan-id", type=int, default=0)
    s = sub.add_parser("post")
    s.add_argument("--verdict", required=True)
    s.add_argument("--default-branch", required=True)
    s.add_argument("--review-id", default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "reserve":
            reserve(args)
        elif args.command == "prepare":
            prepare(args.pr, args.checkout, pathlib.Path(args.out), args.default_branch, args.head, args.base,
                    args.plan_issue, args.plan_version, args.app, args.plan_id)
        elif args.command == "run":
            run_reviews(args)
        else:
            post(args.verdict, args.default_branch, args.review_id)
    except (ReviewError, reviewers.ReviewerError, planner.PlanError, accounts.Paused) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
