#!/usr/bin/env python3
"""Sheriff plan: the facts the planner shares, namely the comment markers, an issue read with its comments, the App's
current plan on a task issue, the task issue of a pull request, the pull requests linked to an issue and the review
keys that bind a review to one plan by its version and comment; who may ask for a plan, the budget, the task ID given
to a plain issue a person opens, the reservation comment that the gate App posts before any model runs, and the same
decision rechecked after a post for a command that arrived meanwhile; and writing the plan: the issue prepared as
data, the read-only model run, and the post that turns the reservation into the plan or a failure note and marks the
old version superseded."""
import argparse
import datetime
import html.parser
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

ID = r"[A-Z][A-Z0-9-]+"
# GitHub App registrations cannot supply an avatar in the manifest. Keep the
# public artwork pinned and independent of the consumer's checkout or branch.
ICON_URL = "https://github.com/nick-the-dev/gh-sheriff/raw/57cf02d4cdd0f729fe817aac3dcb2fbbc053423f/assets/sheriff.png"
ICON = '<img src="' + ICON_URL + '" width="24" height="24" alt=""> '
TASK_TITLE = re.compile(r"^(" + ID + r")(?: #\d+)?: ")
PR_TASK = re.compile(r"\((" + ID + r")\)$")
PLAN_MARKER = re.compile(r"<!--\s*sheriff-plan\s+v=(\d+)\s+base=([0-9a-f]{40})(?:\s+superseded-by=(\d+))?\s*-->")
START_MARKER = re.compile(r"<!--\s*sheriff-plan-start\s+v=(\d+)\s*-->")
FAILED_MARKER = re.compile(r"<!--\s*sheriff-plan-failed\s+v=(\d+)\s*-->")
PAUSED_MARKER = "<!-- sheriff-plan-paused -->"
BUDGET_MARKER = "<!-- sheriff-plan-budget -->"
DECISION_MARKER = re.compile(r"<!--\s*sheriff-decision\s+v=(\d+)(?:\s+closed-by=(\d+))?\s*-->")
PLAN_COMMAND = re.compile(r"^\s*/sheriff plan\s*$")
REPLAN_COMMAND = re.compile(r"^\s*/sheriff replan\s+(\S[\s\S]*?)\s*$")
STALE_MINUTES = 30
NAME_WORDS = 3
TITLE_MAX = 256
WORD_LIMIT = 12
STOP_WORDS = {"a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into", "is", "it", "of", "on", "or", "our",
              "should", "the", "this", "to", "we", "when", "with"}
REASON_LIMIT = 2_000
FAILURE_LIMIT = 300
FAILURES_ALLOWED = 2
BUDGET_FAILURES = "plan failed twice in a row"
MAINTAINER_ROLES = ("admin", "maintain")
USAGE_MARKER = re.compile(r"<!--\s*sheriff-usage\s+(\{.*\})\s*-->")
NO_PLAN_LABEL = "sheriff:no-plan"
KEY_SEPARATOR = "/plan-"
DEFAULT_MODEL = "claude:claude-opus-5-5"
SECTIONS = ("Priority", "Decision needed", "Problem", "Solution space", "Chosen approach", "Tests", "Production check", "Out of scope")
PRIORITY_LINE = re.compile(r"[-*_`>\s]*(P[0-3])(?![0-9A-Za-z])")
PRIORITY_LABELS = {"P0": ("b60205", "Production is broken or unsafe now"),
                   "P1": ("d93f0b", "A real problem with a workaround, or blocks other work: this week"),
                   "P2": ("fbca04", "A normal fix or improvement (the default)"),
                   "P3": ("c5def5", "Nice to have, cleanup, someday")}
DECISION_LABEL = "sheriff:needs-decision"
DECISION_STYLE = ("d876e3", "Sheriff's plan waits for a person's decision before any work starts")
DECISION_LIMIT = 2_000
IMAGES_MAX = 10
IMAGE_BYTES = 5_000_000
IMAGE_TIMEOUT = 30
IMAGE_HOSTS = {"private-user-images.githubusercontent.com", "user-images.githubusercontent.com", "objects.githubusercontent.com"}
IMAGE_TYPES = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"))
HTML_ACCEPT = ["-H", "Accept: application/vnd.github.html+json"]
# Leave room for escaped markup, attribution and usage in one issue comment.
PLAN_LIMIT = 30_000
TITLE_LIMIT = 300
BODY_LIMIT = 20_000
COMMENT_LIMIT = 4_000
COMMENTS_SHOWN = 50
SHA = re.compile(r"[0-9a-f]{40}")
MODEL_NAME = re.compile(r"[A-Za-z0-9._:/-]{1,80}")
REQUESTER = re.compile(r"(?:[A-Za-z0-9-]{1,39}(?:\[bot\])?)?")
ISSUE_QUERY = """query($owner:String!,$name:String!,$number:Int!,$cursor:String,$planning:Boolean!){repository(owner:$owner,name:$name){issue(number:$number){
  number title body state author{login __typename ... on User{databaseId}} issueType{name} labels(first:20){nodes{name}}
  blockedBy(first:10) @include(if:$planning){totalCount nodes{repository{nameWithOwner} number state title body}}
  comments(first:100,after:$cursor){pageInfo{hasNextPage endCursor} nodes{databaseId body createdAt lastEditedAt author{login __typename ... on User{databaseId}} editor{login}}}}}}"""
_SPEC = importlib.util.spec_from_file_location("sheriff_reviewers", pathlib.Path(__file__).with_name("reviewers.py"))
reviewers = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(reviewers)


_ACCOUNTS = importlib.util.spec_from_file_location("sheriff_accounts", pathlib.Path(__file__).with_name("accounts.py"))
accounts = importlib.util.module_from_spec(_ACCOUNTS)
_ACCOUNTS.loader.exec_module(accounts)


class PlanError(Exception):
    pass


def run(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode:
        raise PlanError(" ".join(args[:3]) + " failed: " + (result.stderr or result.stdout).strip()[:300])
    return result.stdout


def gh_json(args):
    try:
        return json.loads(run(["gh"] + args))
    except ValueError as exc:
        raise PlanError("gh returned invalid JSON") from exc


def output(**values):
    path = os.environ.get("GITHUB_OUTPUT")
    lines = "".join(key + "=" + str(value) + "\n" for key, value in values.items())
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(lines)
    print(json.dumps({key: value for key, value in values.items() if key != "request"}), flush=True)


def bare(login):
    return str(login or "").removesuffix("[bot]")


def first_line(body):
    return str(body or "").split("\n", 1)[0].strip()


def task_id(title):
    found = TASK_TITLE.match(title or "")
    return found.group(1) if found else None


def name_task(title, number):
    words = [w.upper()[:WORD_LIMIT] for w in re.findall(r"[A-Za-z0-9]+", title or "") if w.lower() not in STOP_WORDS][:NAME_WORDS]
    name = "-".join(words + [str(number)])
    return name if name[0].isalpha() else "ISSUE-" + name


def login_of(actor):
    login = (actor or {}).get("login") or ""
    return login + "[bot]" if login and (actor or {}).get("__typename") == "Bot" else login


def read_issue(number, fetch, *, planning=False):
    owner, name = os.environ["GH_REPO"].split("/", 1)
    issue, comments, cursor = None, [], None
    while True:
        args = ["api", "graphql", "-f", "query=" + ISSUE_QUERY, "-f", "owner=" + owner, "-f", "name=" + name, "-F", "number=" + str(number)]
        args += ["-F", "planning=true" if planning and issue is None else "planning=false"]
        data = fetch(args + (["-f", "cursor=" + cursor] if cursor else []))
        if not isinstance(data, dict):
            raise PlanError("issue response is not an object")
        raw = (((data.get("data") or {}).get("repository")) or {}).get("issue")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise PlanError("issue response cannot be read")
        page = raw.get("comments") or {}
        for node in page.get("nodes") or []:
            author = node.get("author") or {}
            comments.append({"id": node.get("databaseId"), "user_id": author.get("databaseId"), "author": login_of(author), "bot": author.get("__typename") == "Bot",
                             "body": node.get("body") or "", "created": node.get("createdAt") or "",
                             "edited": bool(node.get("lastEditedAt")), "editor": (node.get("editor") or {}).get("login") or ""})
        if issue is None:
            labels = [(label.get("name") or "").lower() for label in (raw.get("labels") or {}).get("nodes") or []]
            kind = ((raw.get("issueType") or {}).get("name") or "").lower()
            author = raw.get("author") or {}
            issue = {"number": raw.get("number"), "title": raw.get("title") or "", "body": raw.get("body") or "",
                     "open": raw.get("state") == "OPEN", "author_id": author.get("databaseId"), "author": login_of(author), "author_bot": author.get("__typename") == "Bot",
                     "decision": kind == "decision" or "decision" in labels, "labels": labels}
            blockers = raw.get("blockedBy")
            if blockers and blockers["totalCount"]:
                issue["blocked_by"] = [
                    {"number": b["number"], "state": b["state"], "title": b["title"][:TITLE_LIMIT],
                     "excerpt": (b["body"] or "")[:600]}
                    for b in blockers["nodes"]
                    if b and b["repository"]["nameWithOwner"].lower() == os.environ["GH_REPO"].lower()
                ]
                issue["blockers_omitted"] = len(issue["blocked_by"]) < blockers["totalCount"]
        if not (page.get("pageInfo") or {}).get("hasNextPage"):
            return dict(issue, comments=comments)
        cursor = page["pageInfo"]["endCursor"]


def plannable(issue):
    if not task_id(issue["title"]):
        return "not a task issue"
    if issue["decision"]:
        return "a decision"
    return "" if issue["open"] else "closed"


def plans(comments, slug):
    found = []
    for comment in comments:
        marker = PLAN_MARKER.match(first_line(comment["body"]))
        if not (marker and comment["bot"] and bare(comment["author"]) == slug):
            continue
        found.append({"id": comment["id"], "version": int(marker.group(1)), "base": marker.group(2),
                      "superseded": marker.group(3) is not None, "body": comment["body"], "created": comment["created"],
                      "tampered": bool(comment["edited"]) and bare(comment["editor"]) != slug})
    return found


def current_plan(comments, slug):
    found = plans(comments, slug)
    newest = max(found, key=lambda item: item["version"], default=None)
    return None if newest is None or newest["superseded"] or newest["tampered"] else newest


def open_reservation(comments, comment_id, version, slug):
    held = next((c for c in comments if str(c["id"]) == str(comment_id)), None)
    marker = START_MARKER.match(first_line(held["body"])) if held else None
    return bool(held and held["bot"] and bare(held["author"]) == slug and marker and marker.group(1) == str(version)
                and not (held["edited"] and bare(held["editor"]) != slug))


def in_repo(ref, repo):
    target = (ref.get("repository") or {})
    return (((target.get("owner") or {}).get("login") or "") + "/" + (target.get("name") or "")).lower() == repo.lower()


def closing(rows, repo):
    return sorted(ref["number"] for ref in rows or [] if in_repo(ref, repo))


def task_issue(view, repo, fetch):
    for number in closing(view.get("closingIssuesReferences"), repo):
        issue = read_issue(number, fetch)
        if issue and not plannable(issue):
            return issue
    wanted = PR_TASK.search(view.get("title") or "")
    if not wanted:
        return None
    pages = fetch(["api", "--paginate", "--slurp", "repos/{owner}/{repo}/issues?state=open&per_page=100"])
    rows = [row for page in pages or [] for row in (page if isinstance(page, list) else [page]) if isinstance(row, dict)]
    for number in sorted(row["number"] for row in rows if "pull_request" not in row and task_id(row.get("title")) == wanted.group(1)):
        issue = read_issue(number, fetch)
        if issue and not plannable(issue):
            return issue
    return None


def linked_prs(number, task, rows, repo):
    return sorted(row["number"] for row in rows
                  if number in closing(row.get("closingIssuesReferences"), repo) or (row.get("title") or "").endswith("(" + task + ")"))


def planning_on(value):
    return str(value or "").strip().lower() == "on"


def review_key(base, version, plan_id=0):
    return base + KEY_SEPARATOR + str(version) + "." + str(plan_id) if version else base


def keyed_to(external_id, version, plan_id):
    return str(external_id or "").partition(KEY_SEPARATOR)[2] == str(version) + "." + str(plan_id)


def escape(text):
    return str(text or "").replace("<!--", "&lt;!--")


def supersede(body, newer):
    head, _, rest = str(body).partition("\n")
    closed = " Its question is closed: v" + str(newer) + " holds the current answer." if decision_of(body) else ""
    return head.rstrip().removesuffix("-->").rstrip() + " superseded-by=" + str(newer) + " -->\n**Superseded by v" + str(newer) + ".**" + closed + "\n" + rest


def run_link():
    server, repo, run_id = (os.environ.get(name, "").strip() for name in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return " ([workflow run](" + server + "/" + repo + "/actions/runs/" + run_id + "))" if server and repo and run_id else ""


def failure_note(version, why, planned=False, issue=None, paused=False):
    if paused:
        return (f"<!-- sheriff-plan-failed v={version} --> {PAUSED_MARKER}\n"
                f"**Planning paused before calling the model.** {escape(str(why))[:FAILURE_LIMIT]}" + run_link()
                + f". Ask the runner operator to check the account and receipt `plan-{issue}-{version}`. "
                "A repeat command cannot clear a receipt. This pause does not count against the failure limit.")
    body = ("<!-- sheriff-plan-failed v=" + str(version) + " -->\nSheriff could not write plan v" + str(version) + ": "
            + escape(str(why))[:FAILURE_LIMIT])
    if issue is not None and accounts.enabled():
        return (body + run_link() + f". Before retrying, have the runner operator check receipt `plan-{issue}-{version}` "
                "and reconcile any provider usage. An existing receipt blocks a repeat call.")
    retry = "`/sheriff replan <reason>`" if planned else "`/sheriff plan` (or `/sheriff replan <reason>`)"
    return body + ". Comment " + retry + " to try again." + run_link()


def usage_of(body):
    lines = str(body or "").rstrip().splitlines()
    found = USAGE_MARKER.fullmatch(lines[-1].strip()) if lines else None
    try:
        data = json.loads(found.group(1)) if found else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def priority_of(text):
    section = re.search(r"^#{1,3}\s*Priority\s*$\s*^\s*(\S.*)$", str(text or ""), re.I | re.M)
    found = PRIORITY_LINE.match(section.group(1)) if section else None
    return found.group(1) if found else None


def section_of(text, name):
    found = re.search(r"^#{1,3}\s*" + re.escape(name) + r"\s*$\n?(.*?)(?=^#{1,3}\s|\Z)", str(text or ""), re.I | re.M | re.S)
    return found.group(1).strip() if found else ""


def decision_of(text):
    question = section_of(text, "Decision needed")
    return "" if re.match(r"[-*_`>\s]*none\b", question, re.I) else question


def closed_note(question, version, newer, asks_again, requester):
    lead = ("**Replaced.** Plan v" + str(newer) + " asks the question again, in a new comment." if asks_again else
            "**Answered.** Plan v" + str(newer) + " follows the answer" + (" from " + bare(requester) if requester else "") + ", so no decision is open.")
    return ("<!-- sheriff-decision v=" + str(version) + " closed-by=" + str(newer) + " -->\n" + lead + "\n\n<details><summary>The question plan v"
            + str(version) + " asked</summary>\n\n" + escape(question)[:DECISION_LIMIT].strip() + "\n\n</details>")


def decision_note(version, question, who):
    mention = " ".join("@" + login for login in who)
    lead = (mention + " Sheriff plan v" + str(version) + " needs your decision" if who else "Sheriff plan v" + str(version) + " needs a decision")
    return ("<!-- sheriff-decision v=" + str(version) + " -->\n" + lead + " before any work starts:\n\n" + escape(question)[:DECISION_LIMIT].strip()
            + "\n\nReply on this issue with your answer (or comment `/sheriff replan <your answer>`). Sheriff then writes plan v" + str(version + 1)
            + " from it, and work starts from that plan. Until then the issue carries the `" + DECISION_LABEL + "` label.")


def check_plan(text):
    missing = [name for name in SECTIONS if not re.search(r"^#{1,3}\s*" + re.escape(name) + r"\s*$", text, re.I | re.M)]
    if missing:
        return "missing sections: " + ", ".join(missing)
    if not priority_of(text):
        return "the Priority section must start with P0, P1, P2 or P3"
    if not section_of(text, "Decision needed"):
        return "the Decision needed section must contain a question or None."
    return "longer than " + str(PLAN_LIMIT) + " characters" if len(text) > PLAN_LIMIT else ""


def plan_comment(record):
    version, requester = str(record["version"]), record.get("requester") or ""
    numbers = {key: value for key, value in record["usage"].items()
               if re.fullmatch(r"[a-z_]{1,32}", str(key)) and isinstance(value, (int, float)) and not isinstance(value, bool)}
    usage = json.dumps({"provider": record["provider"], "model": record["model"], "usage": numbers})
    return ("<!-- sheriff-plan v=" + version + " base=" + record["base"] + " -->\n" + ICON + "**Sheriff plan v" + version + "** (`" + record["model"]
            + "`, default branch `" + record["base"][:12] + "`" + (", replan requested by @" + requester if requester else "") + ")\n\n"
            + reviewers.advisor_note(numbers) + escape(record["text"]).strip() + "\n\n<!-- sheriff-usage " + usage + " -->")


def trusted(login, bot, role, ack):
    return bool(bot or (login and (role(login) in MAINTAINER_ROLES or login.lower() in ack)))


def moment(text):
    return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def is_budget(comment):
    lines = str(comment["body"]).rstrip().splitlines()
    return bool(lines) and lines[-1].strip() == BUDGET_MARKER


def command(comment, pattern, role, ack):
    found = None if comment["edited"] else pattern.match(comment["body"])
    return found if found and trusted(comment["author"], comment["bot"], role, ack) else None


def newest_replan(comments, after, role, ack):
    for comment in reversed(comments):
        found = command(comment, REPLAN_COMMAND, role, ack) if comment["created"] > after else None
        if found:
            return comment, found.group(1)[:REASON_LIMIT]
    return None, ""


def unlocks_of(comments, budgets, marks, role, unlockers):
    found = []
    for comment in comments:
        earlier = [b for b in budgets if b["created"] < comment["created"]]
        if not (earlier and not comment["edited"] and not comment["bot"] and PLAN_COMMAND.match(comment["body"])):
            continue
        budget = earlier[-1]
        before = max([at for at, _ in marks if at < budget["created"]], default="")
        asked = {c["author"] for c in comments if before < c["created"] < comment["created"] and not c["edited"] and REPLAN_COMMAND.match(c["body"])}
        if comment["author"] not in asked and (comment["author"].lower() in unlockers or role(comment["author"]) in MAINTAINER_ROLES):
            found.append((budget, comment))
    return found


def answer_of(comments, found, slug, role, deciders, since):
    if not decision_of(found["body"]):
        return None
    asked = [c["created"] for c in comments if c["bot"] and bare(c["author"]) == slug
             and (DECISION_MARKER.match(first_line(c["body"])) or [None, ""])[1] == str(found["version"])]
    after = max(asked + [since])
    for comment in reversed(comments):
        if comment["created"] <= after:
            return None
        if (comment.get("edited") or PLAN_COMMAND.match(comment["body"]) or REPLAN_COMMAND.match(comment["body"])
                or re.match(r"^\s*/sheriff (accept|sponsor|authorize)\b", comment["body"])):
            continue
        if not comment["bot"] and (comment["author"].lower() in deciders or role(comment["author"]) in MAINTAINER_ROLES):
            return comment
    return None


def decide(issue, slug, role, ack, unlockers, rounds, now, opened=False, deciders=()):
    def result(action, why, version=0, reason="", requester=""):
        return {"action": action, "why": why, "version": version, "reason": reason, "requester": requester}
    why = plannable(issue)
    if why:
        return result("skip", why)
    comments = issue["comments"]
    mine = [c for c in comments if c["bot"] and bare(c["author"]) == slug]
    found = plans(comments, slug)
    latest = max((item["version"] for item in found), default=0)
    plan_at = max((item["created"] for item in found), default="")
    # Keep a pause as a boundary so the post job cannot dispatch the same
    # command again. No provider call was made, so it is not another failure.
    marks = sorted([(item["created"], "plan") for item in found]
                   + [(c["created"], "paused" if first_line(c["body"]).endswith(PAUSED_MARKER) else "failed")
                      for c in mine if FAILED_MARKER.match(first_line(c["body"]))]
                   + [(c["created"], "budget") for c in mine if is_budget(c)])
    since = marks[-1][0] if marks else ""
    budgets = sorted((c for c in mine if is_budget(c)), key=lambda c: c["created"])
    failures = sum(1 for at, kind in marks if kind == "failed" and at > max(plan_at, budgets[-1]["created"] if budgets else ""))
    unlocked = unlocks_of(comments, budgets, marks, role, unlockers)
    reason, requester = "", ""
    if marks and marks[-1][1] == "budget":
        asks = [c for b, c in unlocked if b is budgets[-1]]
        if not asks:
            return result("skip", "plan budget used")
        replan, reason = newest_replan(comments, plan_at, role, ack)
        requester = replan["author"] if replan else ""
    elif current_plan(comments, slug):
        replan, reason = newest_replan(comments, since, role, ack)
        answer = None if replan else answer_of(comments, current_plan(comments, slug), slug, role, deciders, since)
        if not (replan or answer):
            return result("skip", "already planned")
        requester = (replan or answer)["author"]
        if answer:
            reason = ("answer to the open decision from @" + requester + ": " + answer["body"].strip())[:REASON_LIMIT]
    else:
        asks = [c for c in comments if c["created"] > since and command(c, PLAN_COMMAND, role, ack)]
        replan, reason = newest_replan(comments, since, role, ack)
        if replan:
            requester = replan["author"]
        elif not (asks or (opened and not since and trusted(issue["author"], issue["author_bot"], role, ack))):
            return result("skip", "waiting for /sheriff plan from a maintainer")
    version = latest + 1
    if latest >= rounds + len(unlocked) or failures >= FAILURES_ALLOWED:
        return result("budget", BUDGET_FAILURES if failures >= FAILURES_ALLOWED else "plan budget used", version, reason, requester)
    started = [c for c in mine if (START_MARKER.match(first_line(c["body"])) or [None, 0])[1] == str(version)]
    if any(now - moment(c["created"]) < datetime.timedelta(minutes=STALE_MINUTES) for c in started):
        return result("skip", "a plan is being written")
    return result("plan", "", version, reason, requester)


def make_role():
    cache = {}

    def role(login):
        if login not in cache:
            try:
                cache[login] = str((gh_json(["api", "repos/{owner}/{repo}/collaborators/" + login + "/permission"]) or {}).get("role_name") or "")
            except PlanError:
                cache[login] = ""
        return cache[login]
    return role


def logins(text):
    return tuple(name.strip().lower() for name in (text or "").split(",") if name.strip())


def post_comment(number, body):
    created = gh_json(["api", "-X", "POST", "repos/{owner}/{repo}/issues/" + str(number) + "/comments", "-f", "body=" + body]) or {}
    comment_id = str(created.get("id") or "")
    if not comment_id.isdigit():
        raise PlanError("GitHub returned no id for the comment")
    return comment_id


def reserve(args):
    login = os.environ.get("GH_ACTOR_LOGIN", "").strip()
    if not login:
        raise PlanError("GH_ACTOR_LOGIN is not set: run plan.py reserve through app-token.py as the gate App")
    slug = bare(login)
    empty = {"version": "", "comment_id": "", "request": "", "app": slug}
    issue = read_issue(args.issue, gh_json)
    if issue is None:
        return output(skip="issue not found", **empty)
    role, now, opened = make_role(), datetime.datetime.now(datetime.timezone.utc), args.event == "opened"
    named = "" if task_id(issue["title"]) or issue["author_bot"] else name_task(issue["title"], issue["number"])
    candidate = dict(issue, title=(named + ": " + issue["title"])[:TITLE_MAX]) if named else issue
    decided = decide(candidate, slug, role, logins(args.ack_authors), logins(args.unlock_authors), args.rounds, now, opened, logins(args.deciders))
    named = named if decided["action"] == "plan" else ""
    if named:
        gh_json(["api", "-X", "PATCH", "repos/{owner}/{repo}/issues/" + str(args.issue), "-f", "title=" + candidate["title"]])
    binding = None
    if decided["action"] == "plan" and accounts.enabled():
        try:
            binding = accounts.resolve(issue)
        except accounts.Paused as exc:
            body = "**Planning paused before calling the model.** " + escape(str(exc)) + "."
            if decided["version"] == 1:
                flag_decision(issue)
                body += ("\n\nAsk a maintainer to check enrollment and automatic planning consent. "
                         "Before acceptance, an enrolled person can instead volunteer their own account by commenting "
                         "`/sheriff sponsor`. Once an account is available, a maintainer comments `/sheriff plan` "
                         "separately on this issue. No new issue is needed.")
            else:
                body += "\n\nAsk a maintainer to check the responsible account and request `/sheriff replan <reason>`."
            if not any(c["body"] == body and c["bot"] and bare(c["author"]) == slug for c in issue["comments"]):
                post_comment(args.issue, body)
            return output(skip=str(exc), **empty)
    if decided["action"] == "skip":
        return output(skip=decided["why"], **empty)
    if decided["action"] == "budget":
        if decided["why"] == BUDGET_FAILURES:
            text = "Sheriff failed to write a plan " + str(FAILURES_ALLOWED) + " times in a row. A maintainer comments `/sheriff plan` to try again."
        else:
            text = ("Sheriff has written " + str(decided["version"] - 1) + " plans for this issue, the limit. A maintainer who did not ask "
                    "for this replan comments `/sheriff plan` to allow one more.")
        post_comment(args.issue, text + "\n\n" + BUDGET_MARKER)
        return output(skip="plan budget used", **empty)
    link = run_link()
    version = decided["version"]
    lead = "Sheriff named this task `" + named + "`. " if named else ""
    if binding:
        lead += accounts.payer_notice(issue, binding) + " "
    comment_id = post_comment(args.issue, "<!-- sheriff-plan-start v=" + str(version) + " -->\n" + lead + "Sheriff is writing plan v" + str(version) + " for this issue" + link)
    payload = {"version": version, "reason": decided["reason"], "requester": decided["requester"]}
    if binding:
        payload.update(account=binding, comment_id=comment_id, app=slug)
    request = json.dumps(payload, separators=(",", ":"))
    return output(skip="", version=version, comment_id=comment_id, request=request, app=slug)


def recheck(args):
    login = os.environ.get("GH_ACTOR_LOGIN", "").strip()
    if not login:
        raise PlanError("GH_ACTOR_LOGIN is not set: run plan.py decide through app-token.py as the gate App")
    issue = read_issue(args.issue, gh_json)
    if issue is None:
        return output(action="skip", why="issue not found")
    decided = decide(issue, bare(login), make_role(), logins(args.ack_authors), logins(args.unlock_authors), args.rounds,
                     datetime.datetime.now(datetime.timezone.utc), deciders=logins(args.deciders))
    return output(action=decided["action"], why=decided["why"])


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2))


def attachment(url):
    parts = urllib.parse.urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host in IMAGE_HOSTS or (host == "github.com" and parts.path.startswith("/user-attachments/assets/")))


class ImageFinder(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        source = dict(attrs).get("src") if tag == "img" else None
        if attachment(source) and source not in self.found:
            self.found.append(source)


def image_urls(text):
    finder = ImageFinder()
    finder.feed(str(text or ""))
    return finder.found


def image_type(data):
    found = next((kind for magic, kind in IMAGE_TYPES if data.startswith(magic)), None)
    return found or ("webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None)


class AttachmentRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not attachment(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect outside GitHub's attachment hosts", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_image(url):
    opener = urllib.request.build_opener(AttachmentRedirects)
    with opener.open(urllib.request.Request(url, headers={"User-Agent": "gh-sheriff"}), timeout=IMAGE_TIMEOUT) as response:
        return response.read(IMAGE_BYTES + 1)


def issue_html(number, ids):
    path = "repos/{owner}/{repo}/issues/" + str(number)
    issue = gh_json(["api", *HTML_ACCEPT, path]) or {}
    sources = [("the issue", str((issue if isinstance(issue, dict) else {}).get("body_html") or ""))]
    pages = gh_json(["api", *HTML_ACCEPT, "--paginate", "--slurp", path + "/comments?per_page=100"]) or []
    for row in (row for page in pages if isinstance(page, list) for row in page if isinstance(row, dict)):
        if row.get("id") in ids:
            sources.append(("a comment by " + str((row.get("user") or {}).get("login") or "someone"), str(row.get("body_html") or "")))
    return sources


def save_images(sources, out, fetch):
    images, unread = [], 0
    for origin, text in sources:
        for url in image_urls(text):
            try:
                data = fetch(url) if len(images) < IMAGES_MAX else b""
            except (OSError, ValueError):
                data = b""
            kind = image_type(data) if len(data) <= IMAGE_BYTES else None
            if not kind:
                unread += 1
                continue
            name = str(len(images) + 1) + "." + kind
            (out / "images").mkdir(parents=True, exist_ok=True)
            (out / "images" / name).write_bytes(data)
            images.append({"file": out.name + "/images/" + name, "from": origin})
    return images, unread


def prepare(args):
    out, request = pathlib.Path(args.out), json.loads(args.request)
    version = int(request["version"])

    def skip(why):
        write_json(out / "plan.json", {"issue": args.issue, "version": version, "ok": False, "failure": why})
        return output(skip=why, base="")
    issue = read_issue(args.issue, gh_json, planning=True)
    if issue is None:
        return skip("issue not found")
    why = plannable(issue)
    if why:
        return skip(why)
    newer = max((item["version"] for item in plans(issue["comments"], args.app)), default=0)
    if newer >= version:
        return skip("plan v" + str(newer) + " already exists")
    if not open_reservation(issue["comments"], args.comment_id, version, args.app):
        return skip("the reservation of plan v" + str(version) + " is no longer open")
    base = run(["git", "rev-parse", "HEAD"], cwd=args.checkout).strip()
    role, ack = make_role(), logins(args.ack_authors)
    kept = [c for c in issue["comments"] if not (c["bot"] and bare(c["author"]) == args.app) and trusted(c["author"], c["bot"], role, ack)][-COMMENTS_SHOWN:]
    shown = [{"author": c["author"], "created": c["created"], "body": c["body"][:COMMENT_LIMIT]} for c in kept]
    try:
        images, unread = save_images(issue_html(args.issue, {c["id"] for c in kept}), out, fetch_image)
    except (PlanError, OSError, ValueError):
        images, unread = [], -1
    data = {"number": issue["number"], "title": issue["title"][:TITLE_LIMIT], "body": issue["body"][:BODY_LIMIT],
            "author": issue["author"], "comments": shown, "images": images}
    if "blocked_by" in issue:
        data.update(blocked_by=issue["blocked_by"], blockers_omitted=issue["blockers_omitted"])
    if unread:
        data["images_note"] = "the attached images could not be read" if unread < 0 else str(unread) + " attached image(s) could not be read"
    write_json(out / "issue.json", data)
    write_json(out / "request.json", {"issue": args.issue, "version": version, "reason": str(request.get("reason") or ""),
                                      "requester": str(request.get("requester") or ""), "base": base})
    current = current_plan(issue["comments"], args.app)
    if current:
        (out / "previous.md").write_text(current["body"])
    return output(skip="", base=base)


def run_plan(args):
    request = json.loads(args.request)
    binding = request.get("account")
    record = {"issue": args.issue, "version": int(request["version"]), "ok": False}
    try:
        spec = accounts.model(binding, "plan", reviewers.parse_spec(args.model or DEFAULT_MODEL))
        web = reviewers.web_tools(args.web, args.fetch_domains)

        def check():
            issue = read_issue(args.issue, gh_json)
            if not issue or not open_reservation(issue["comments"], request["comment_id"], record["version"], request["app"]):
                raise accounts.Paused("plan reservation is no longer open")
            current = accounts.resolve(issue)
            # An opted-in author can claim their own issue while the planner starts.
            # Pin the first explicit acceptance for the next check and the receipt.
            if binding and binding["acceptance"] == 0 and binding["payer"] == issue["author_id"]:
                changes = [c for c in issue["comments"] if not c["edited"] and c.get("user_id")
                           and c["body"].strip() in ("/sheriff accept", "/sheriff sponsor")]
                if (len(changes) == 1 and accounts.acceptance(changes)
                        and current == dict(binding, acceptance=changes[0]["id"])):
                    binding["acceptance"] = current["acceptance"]
            return current
        operation = "plan-" + str(args.issue) + "-" + str(record["version"])
        invoke = accounts.runner(reviewers, binding, check, lambda: operation)
        result = invoke(spec, pathlib.Path(args.prompt).read_text(), args.workdir, turns=args.turns, web=web if spec[0] == "claude" else ())
    except accounts.Paused as exc:
        record["paused"] = True
        record["failure"] = str(exc)
    except reviewers.ReviewerError as exc:
        record["failure"] = "the planner ended without a result: " + str(exc)
    else:
        text = result["text"].strip()
        record["failure"] = check_plan(text)
        if not record["failure"]:
            record = {"issue": args.issue, "version": record["version"], "base": args.base, "provider": result["provider"], "model": result["model"],
                      "ok": True, "text": text, "usage": result["usage"], "requester": str(request.get("requester") or "")}
    write_json(pathlib.Path(args.out), record)
    return output(ok=str(record["ok"]).lower(), issue=args.issue, version=record["version"])


def record_problem(record, issue, version):
    if not (isinstance(record, dict) and record.get("issue") == issue and record.get("version") == version and type(record.get("version")) is int
            and isinstance(record.get("ok"), bool)):
        return "the planning run produced a malformed result"
    if not record["ok"]:
        return ""
    if not (SHA.fullmatch(str(record.get("base"))) and MODEL_NAME.fullmatch(str(record.get("model"))) and record.get("provider") in reviewers.SECRETS
            and REQUESTER.fullmatch(str(record.get("requester") or "")) and isinstance(record.get("usage"), dict) and isinstance(record.get("text"), str)):
        return "the planning run produced a malformed result"
    return check_plan(record["text"])


def apply_priority(number, level, slug):
    issue = "repos/{owner}/{repo}/issues/" + str(number)
    current = [str(label.get("name") or "") for label in gh_json(["api", issue + "/labels"]) or [] if isinstance(label, dict)]
    present = [name for name in current if name.lower().startswith("priority:")]
    if present:
        setters = {}
        pages = gh_json(["api", "--paginate", "--slurp", issue + "/events?per_page=100"]) or []
        for event in (event for page in pages if isinstance(page, list) for event in page):
            if isinstance(event, dict) and event.get("event") == "labeled":
                setters[str((event.get("label") or {}).get("name") or "").lower()] = str((event.get("actor") or {}).get("login") or "")
        if any(setters.get(name.lower(), "") != slug + "[bot]" for name in present):
            return "kept"
    wanted = "priority:" + level
    if present == [wanted]:
        return "same"
    color, description = PRIORITY_LABELS[level]
    run(["gh", "label", "create", wanted, "--color", color, "--description", description, "--force"])
    if wanted not in present:
        gh_json(["api", "-X", "POST", issue + "/labels", "-f", "labels[]=" + wanted])
    for name in present:
        if name != wanted:
            gh_json(["api", "-X", "DELETE", issue + "/labels/" + urllib.parse.quote(name, safe="")])
    return "set"


def warning(text):
    print(json.dumps({"ok": False, "warning": text}), file=sys.stderr, flush=True)


def flag_decision(issue):
    if DECISION_LABEL in issue.get("labels", []):
        return
    path = "repos/{owner}/{repo}/issues/" + str(issue["number"])
    try:
        run(["gh", "label", "create", DECISION_LABEL, "--color", DECISION_STYLE[0], "--description", DECISION_STYLE[1], "--force"])
        gh_json(["api", "-X", "POST", path + "/labels", "-f", "labels[]=" + DECISION_LABEL])
    except PlanError as exc:
        warning("decision of issue " + str(issue["number"]) + ": the label was not set: " + str(exc))


def apply_decision(issue, version, question, deciders):
    if not question:
        if DECISION_LABEL in issue.get("labels", []):
            path = "repos/{owner}/{repo}/issues/" + str(issue["number"])
            gh_json(["api", "-X", "DELETE", path + "/labels/" + urllib.parse.quote(DECISION_LABEL, safe="")])
        return
    flag_decision(issue)
    who = [login for login in deciders if not login.endswith("[bot]")]
    if not deciders and issue["author"] and not issue["author_bot"]:
        who = [issue["author"]]
    post_comment(issue["number"], decision_note(version, question, who))


def patch_comment(comment_id, body):
    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "body.md"
        path.write_text(body)
        run(["gh", "api", "-X", "PATCH", "repos/{owner}/{repo}/issues/comments/" + str(comment_id), "-F", "body=@" + str(path)])


def describe_issue(issue, record, comment_id):
    if record["version"] != 1 or issue["body"].strip() or not issue["open"]:
        return
    paragraph = re.split(r"\n\s*\n", section_of(record["text"], "Problem"), maxsplit=1)[0]
    summary = " ".join(paragraph.split())
    # Do not promote mentions, links, task commands or hidden markup into the author's text.
    if not summary or len(summary) > 600 or re.search(r"[@<>\[\]#]|://|(?<!\w)/sheriff\b", summary, re.I):
        summary = issue["title"].partition(": ")[2] or issue["title"]
        summary = re.sub(r"([\\`*_{}\[\]()<>#+!|~])", r"\\\1", summary).replace("@", "@ ")
    path = "repos/{owner}/{repo}/issues/" + str(issue["number"])
    # A person may have added a description while the planner was working.
    latest = gh_json(["api", path])
    if latest["state"] != "open" or (latest["body"] or "").strip() or latest["title"] != issue["title"]:
        return
    link = latest["html_url"] + "#issuecomment-" + str(comment_id)
    body = summary + "\n\n[Read the original Sheriff plan](" + link + ")"
    gh_json(["api", "-X", "PATCH", path, "-f", "body=" + body])


def post(args):
    login = os.environ.get("GH_ACTOR_LOGIN", "").strip()
    if not login:
        raise PlanError("GH_ACTOR_LOGIN is not set: run plan.py post through app-token.py as the gate App")
    slug = bare(login)
    issue = read_issue(args.issue, gh_json)
    if not open_reservation((issue or {}).get("comments", []), args.comment_id, args.version, slug):
        raise PlanError("comment " + str(args.comment_id) + " is not this run's open reservation; nothing is posted")
    refused = ""
    try:
        record = json.loads(pathlib.Path(args.record).read_text())
    except (OSError, ValueError):
        record, why = None, "the planning run ended without a result"
    else:
        refused = record_problem(record, args.issue, args.version)
        why = refused or ("" if record["ok"] else str(record.get("failure") or "the planner gave no reason"))
    newer = max((item["version"] for item in plans(issue["comments"], slug)), default=0)
    if not why and newer >= args.version:
        why = "overtaken by plan v" + str(newer)
    old = current_plan(issue["comments"], slug)
    if why:
        paused = not refused and record is not None and record.get("paused") is True and accounts.enabled()
        patch_comment(args.comment_id, failure_note(args.version, why, bool(old), args.issue, paused))
        output(posted="false", prs="")
        if refused:
            raise PlanError("the record is refused: " + refused)
        if newer < args.version:
            status = "paused before the model call" if paused else "failed"
            raise PlanError(f"Planning {status}. See the updated comment on issue #{args.issue} for details.")
        return
    patch_comment(args.comment_id, plan_comment(record))
    try:
        describe_issue(issue, record, args.comment_id)
    except PlanError:
        warning(f"plan posted but could not fill in the description of issue #{args.issue}")
    if old:
        try:
            patch_comment(old["id"], supersede(old["body"], args.version))
        except PlanError as exc:
            print(json.dumps({"ok": False, "warning": str(exc)}), file=sys.stderr, flush=True)
    level = priority_of(record["text"])
    if level:
        try:
            apply_priority(args.issue, level, slug)
        except PlanError as exc:
            print(json.dumps({"ok": False, "warning": "priority label of issue " + str(args.issue) + ": " + str(exc)}), file=sys.stderr, flush=True)
    question = decision_of(record["text"])
    earlier = {str(item["version"]): decision_of(item["body"]) for item in plans(issue["comments"], slug)}
    for asked in issue["comments"]:
        found = DECISION_MARKER.match(first_line(asked["body"])) if asked["bot"] and bare(asked["author"]) == slug else None
        if found and not found.group(2) and int(found.group(1)) < args.version:
            try:
                patch_comment(asked["id"], closed_note(earlier.get(found.group(1), ""), found.group(1), args.version, bool(question), record.get("requester")))
            except PlanError as exc:
                warning("decision of issue " + str(args.issue) + ": the earlier question was not closed: " + str(exc))
    try:
        apply_decision(issue, args.version, question, logins(args.deciders))
    except PlanError as exc:
        warning("decision of issue " + str(args.issue) + ": " + str(exc))
    prs = ""
    try:
        rows = gh_json(["pr", "list", "--state", "open", "--limit", "200", "--json", "number,title,closingIssuesReferences"])
        task = task_id(issue["title"])
        prs = " ".join(str(n) for n in linked_prs(args.issue, task, rows, os.environ["GH_REPO"])) if task else ""
    except PlanError as exc:
        print(json.dumps({"ok": False, "warning": "linked pull requests of issue " + str(args.issue) + " could not be listed: " + str(exc)}), file=sys.stderr, flush=True)
    return output(posted="true", prs=prs)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="plan.py")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("reserve")
    r.add_argument("--issue", type=int, required=True)
    r.add_argument("--rounds", type=int, default=3)
    r.add_argument("--ack-authors", default="")
    r.add_argument("--unlock-authors", default="")
    r.add_argument("--event", default="")
    r.add_argument("--deciders", default="")
    d = sub.add_parser("decide")
    d.add_argument("--issue", type=int, required=True)
    d.add_argument("--rounds", type=int, default=3)
    d.add_argument("--ack-authors", default="")
    d.add_argument("--unlock-authors", default="")
    d.add_argument("--deciders", default="")
    q = sub.add_parser("prepare")
    q.add_argument("--issue", type=int, required=True)
    q.add_argument("--request", required=True)
    q.add_argument("--app", required=True)
    q.add_argument("--comment-id", required=True)
    q.add_argument("--ack-authors", default="")
    q.add_argument("--checkout", required=True)
    q.add_argument("--out", required=True)
    w = sub.add_parser("run")
    w.add_argument("--issue", type=int, required=True)
    w.add_argument("--request", required=True)
    w.add_argument("--base", required=True)
    w.add_argument("--workdir", required=True)
    w.add_argument("--prompt", required=True)
    w.add_argument("--model", default=DEFAULT_MODEL)
    w.add_argument("--turns", type=int, default=40)
    w.add_argument("--web", default="search")
    w.add_argument("--fetch-domains", default="")
    w.add_argument("--out", required=True)
    s = sub.add_parser("post")
    s.add_argument("--record", required=True)
    s.add_argument("--issue", type=int, required=True)
    s.add_argument("--version", type=int, required=True)
    s.add_argument("--comment-id", required=True)
    s.add_argument("--deciders", default="")
    args = parser.parse_args(argv)
    try:
        {"reserve": reserve, "decide": recheck, "prepare": prepare, "run": run_plan, "post": post}[args.command](args)
    except (PlanError, reviewers.ReviewerError, accounts.Paused) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
