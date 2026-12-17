#!/usr/bin/env python3
"""Sheriff work state: one issue per task; its Stage, Verify by and Next action issue fields move with pull requests and releases, and Claimed by names who works on it."""
import argparse
import http.client
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

_SPEC = importlib.util.spec_from_file_location("sheriff_accounts", pathlib.Path(__file__).with_name("accounts.py"))
accounts = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(accounts)

STAGES = ("Candidate", "In progress", "Merged", "Released", "Verified", "Parked")
FORWARD = STAGES[:5]
DERIVED = ("In progress", "Merged", "Released")
VERIFY = ("Release only", "Live check", "Awaits event")
TYPES = ("Task", "Bug", "Feature", "Decision")
FIELDS = {"stage": "Stage", "verify": "Verify by", "next": "Next action"}
CLAIM_FIELD = "Claimed by"
CLAIM_SETTLE = 3
ID = r"[A-Z][A-Z0-9-]+"
ID_RE = re.compile(ID)
ISSUE_TITLE_RE = re.compile(r"^(" + ID + r")(?: #\d+)?: ")
PR_TITLE_RE = re.compile(r"\((" + ID + r")\)$")
SHA_RE = re.compile(r"[0-9a-f]{40}")
AGENT_MARK = "<!-- sheriff-ack -->"
VERIFIED_MARK = "<!-- sheriff-verified sha={} -->"
VERIFIED_RE = re.compile(r"<!-- sheriff-verified sha=([0-9a-f]{40}|none) -->")
NO_MERGE = "none"
DECISION_LABEL = "decision"
NEEDS_DECISION_LABEL = "sheriff:needs-decision"
ASK_LABEL = "sheriff:needs-person"
PRIORITIES = ("P0", "P1", "P2", "P3")
DEFAULT_PRIORITY = "P2"
REVERT_WHY = "Verified without recorded evidence"
ABANDONED_WHY = "its pull requests were closed without merging"
STOP_WORDS = frozenset("a an and as at be by for from in into is it of on or the to with".split())
PAGES = 2
RESERVE = 100
MAX_PAGES = 50
SHOWN = 40
TEXT_LIMIT = 1024
BODY_LIMIT = 65000
EVIDENCE_MIN = 40
REPO = ""
VARIABLES = {}


class WorkError(Exception):
    pass


def setting(name):
    return (os.environ.get(name) or "").strip()


def variable(name):
    if setting(name):
        return setting(name)
    if name not in VARIABLES:
        found = gh(["variable", "get", name, "--repo", REPO]) if REPO else None
        VARIABLES[name] = found.stdout.strip() if found and found.returncode == 0 else ""
    return VARIABLES[name]


def gh(args, stdin=None):
    try:
        return subprocess.run(["gh"] + list(args), input=stdin, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise WorkError("cannot run gh: " + str(exc)) from exc


def gh_out(args, stdin=None):
    result = gh(args, stdin)
    if result.returncode:
        raise WorkError("gh " + " ".join(args[:2]) + " failed: " + (result.stderr or result.stdout or "").strip()[:300])
    return result.stdout


def api(args, stdin=None):
    out = gh_out(["api"] + list(args), stdin)
    try:
        return json.loads(out) if out.strip() else None
    except ValueError as exc:
        raise WorkError("gh returned invalid JSON") from exc


def gql(query, variables=None):
    result = gh(["api", "graphql", "--input", "-"], json.dumps({"query": query, "variables": variables or {}}))
    try:
        body = json.loads(result.stdout) if result.stdout.strip() else {}
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    errors = [str(error.get("message")) for error in body.get("errors") or [] if isinstance(error, dict)]
    if errors or result.returncode or not isinstance(body.get("data"), dict):
        raise WorkError("GitHub: " + ("; ".join(errors) or (result.stderr or "no data").strip())[:300])
    return body["data"]


def use_repo(explicit=None):
    global REPO
    REPO = explicit or setting("GH_REPO")
    if not REPO:
        found = gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"])
        REPO = found.stdout.strip() if found.returncode == 0 else ""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", REPO):
        raise WorkError("run this inside a GitHub repository or pass --repo owner/name")
    VARIABLES.clear()
    return REPO


def names():
    owner, name = REPO.split("/", 1)
    return {"owner": owner, "name": name}


def paged(query, variables, pick, pages):
    cursor, nodes, data = None, [], {}
    for _ in range(pages):
        data = gql(query, dict(variables, cursor=cursor))
        connection = pick(data)
        nodes.extend(connection["nodes"])
        if not connection["pageInfo"]["hasNextPage"]:
            break
        cursor = connection["pageInfo"]["endCursor"]
    return data, nodes


SCHEMA_QUERY = """query($owner:String!,$name:String!){rateLimit{remaining} repository(owner:$owner,name:$name){id
 issueTypes(first:50){nodes{id name}}
 issueFields(first:50){nodes{__typename ... on IssueFieldSingleSelect{id name options{id name}} ... on IssueFieldText{id name}}}}}"""


def schema():
    data = gql(SCHEMA_QUERY, names())
    repository = data["repository"]
    fields = {node["name"]: node for node in repository["issueFields"]["nodes"] if node.get("name")}
    return {"repo": repository["id"], "types": {node["name"]: node["id"] for node in repository["issueTypes"]["nodes"]},
            "fields": {key: fields.get(label) for key, label in FIELDS.items()}, "claim": fields.get(CLAIM_FIELD),
            "missing": [label for label in FIELDS.values() if label not in fields], "remaining": (data.get("rateLimit") or {}).get("remaining")}


def require(known):
    if known["missing"]:
        raise WorkError("the repository has no issue fields " + ", ".join(known["missing"]) + ": run gh sheriff update (gh sheriff install on a new repository)")
    return known


ISSUE = """id number title author{login ... on User{databaseId}} state stateReason url createdAt updatedAt closedAt issueType{name} labels(first:20){nodes{name}}
 assignees(first:10){nodes{login}}
 issueFieldValues(first:20){nodes{__typename
  ... on IssueFieldSingleSelectValue{name field{... on IssueFieldSingleSelect{name}}}
  ... on IssueFieldTextValue{value field{... on IssueFieldText{name}}}}}
 blockedBy(first:30){nodes{number state title}}
 comments(last:1){nodes{author{login __typename} body}}"""
# A closing reference can be authoritative even when neither title has a task ID.
CLOSURE = """ timelineItems(last:1,itemTypes:[CLOSED_EVENT]){nodes{... on ClosedEvent{closer{__typename
 ... on PullRequest{number state isCrossRepository baseRefName repository{nameWithOwner} mergedAt mergeCommit{oid}}}}}}
 closedByPullRequestsReferences(first:1,includeClosedPrs:true){totalCount}"""
ISSUES_QUERY = ("query($owner:String!,$name:String!,$states:[IssueState!],$field:IssueOrderField!,$direction:OrderDirection!,$cursor:String,$filter:IssueFilters){"
                "repository(owner:$owner,name:$name){issues(first:100,after:$cursor,states:$states,filterBy:$filter,orderBy:{field:$field,direction:$direction}){"
                "pageInfo{hasNextPage endCursor} nodes{" + ISSUE + "}}}}")
CLOSED_QUERY = ISSUES_QUERY.replace(ISSUE, ISSUE + CLOSURE)
NUMBER_QUERY = "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){issue(number:$number){" + ISSUE + CLOSURE + "}}}"
SEARCH_QUERY = "query($q:String!){search(query:$q,type:ISSUE,first:50){nodes{... on Issue{" + ISSUE + CLOSURE + "}}}}"
FRESH_QUERY = """query($id:ID!){node(id:$id){... on Issue{state stateReason updatedAt issueFieldValues(first:20){nodes{__typename
 ... on IssueFieldSingleSelectValue{name field{... on IssueFieldSingleSelect{name}}}
 ... on IssueFieldTextValue{value field{... on IssueFieldText{name}}}}}}}}"""


def field_values(node):
    out = {}
    for value in (node.get("issueFieldValues") or {}).get("nodes") or []:
        label = (value.get("field") or {}).get("name")
        if label:
            out[label] = value.get("name") if "name" in value else value.get("value")
    return out


def awaits_reply(comments):
    if not comments:
        return None
    last = comments[-1]
    author = last.get("author") or {}
    listed = {name.strip().lower() for name in os.environ.get("SHERIFF_ACK_AUTHORS", "").split(",") if name.strip()}
    trailer = (last.get("body") or "").rstrip().endswith(AGENT_MARK)
    if author.get("__typename") == "Bot" or (trailer and str(author.get("login") or "").lower() in listed):
        return None
    return author.get("login") or "someone"


def to_item(node):
    values = field_values(node)
    title = node.get("title") or ""
    match = ISSUE_TITLE_RE.match(title)
    kind = (node.get("issueType") or {}).get("name")
    labels = [label.get("name") for label in (node.get("labels") or {}).get("nodes") or []]
    events = (node.get("timelineItems") or {}).get("nodes") or []
    return {"id": match.group(1) if match else None, "node": node["id"], "number": node["number"],
            "author": (node.get("author") or {}).get("login"), "author_id": (node.get("author") or {}).get("databaseId"),
            "title": title[len(match.group(0)):] if match else title, "open": node.get("state") == "OPEN",
            "reason": node.get("stateReason"), "url": node.get("url"), "created": node.get("createdAt") or "",
            "updated": node.get("updatedAt") or "", "closed": node.get("closedAt"), "type": kind, "labels": sorted(filter(None, labels)),
            "closer": events[0].get("closer") if events and node.get("state") == "CLOSED" else None,
            "linked_pr": node.get("state") == "CLOSED" and (node.get("closedByPullRequestsReferences") or {}).get("totalCount") != 0,
            "priority": next((level for level in PRIORITIES if "priority:" + level in labels), None),
            "decision": kind == "Decision" or DECISION_LABEL in labels, "needs_decision": NEEDS_DECISION_LABEL in labels,
            "asked": ASK_LABEL in labels, "stage": values.get(FIELDS["stage"]), "verify": values.get(FIELDS["verify"]),
            "next": values.get(FIELDS["next"]), "claimed_by": values.get(CLAIM_FIELD),
            "assignees": [person.get("login") for person in (node.get("assignees") or {}).get("nodes") or [] if person],
            "blocked_by": [{"number": b["number"], "open": b.get("state") == "OPEN", "title": b.get("title")}
                           for b in (node.get("blockedBy") or {}).get("nodes") or []],
            "awaits_reply": awaits_reply((node.get("comments") or {}).get("nodes") or [])}


def priority_key(item):
    return PRIORITIES.index(item.get("priority") or DEFAULT_PRIORITY), item.get("created") or ""


def issues(state="OPEN", pages=MAX_PAGES, stage=None):
    field, direction = ("CREATED_AT", "ASC") if state == "OPEN" else ("UPDATED_AT", "DESC")
    variables = dict(names(), states=[state], field=field, direction=direction)
    if stage:
        variables["filter"] = {"issueFieldValues": [{"fieldName": FIELDS["stage"], "singleSelectOptionValue": stage}]}
    query = CLOSED_QUERY if state == "CLOSED" else ISSUES_QUERY
    return [to_item(node) for node in paged(query, variables, lambda data: data["repository"]["issues"], pages)[1]]


def closed_matches(task):
    query = "repo:" + REPO + ' is:issue is:closed in:title "' + task + '"'
    return [item for item in (to_item(node) for node in gql(SEARCH_QUERY, {"q": query})["search"]["nodes"] if node) if item["id"] == task]


def lookup(task):
    text = str(task).strip().lstrip("#")
    if text.isdigit():
        node = gql(NUMBER_QUERY, dict(names(), number=int(text)))["repository"]["issue"]
        if not node:
            raise WorkError("no issue #" + text)
        return to_item(node)
    found = [item for item in issues("OPEN") if item["id"] == text] or closed_matches(text)
    if not found:
        raise WorkError("no issue for " + text)
    if len(found) > 1:
        raise WorkError(text + " matches issues " + ", ".join("#" + str(item["number"]) for item in found))
    return found[0]


PRS_QUERY = """query($owner:String!,$name:String!,$states:[PullRequestState!],$cursor:String){repository(owner:$owner,name:$name){
 defaultBranchRef{name} pullRequests(first:100,after:$cursor,states:$states,orderBy:{field:UPDATED_AT,direction:DESC}){
 pageInfo{hasNextPage endCursor} nodes{number title state headRefName baseRefName isCrossRepository mergedAt closedAt mergeCommit{oid}}}}}"""
TASK_PRS_QUERY = """query($q:String!){search(query:$q,type:ISSUE,first:100){nodes{... on PullRequest{
 number title state headRefName baseRefName isCrossRepository mergedAt mergeCommit{oid}}}}}"""


def pr_task(pr):
    match = PR_TITLE_RE.search((pr.get("title") or "").strip())
    if match:
        return match.group(1)
    tail = (pr.get("headRefName") or "").rsplit("/", 1)[-1]
    return tail if ID_RE.fullmatch(tail) else None


def pull_requests(pages=PAGES, merged=True):
    groups, default = {}, None
    for state, limit in (("OPEN", MAX_PAGES), ("MERGED", pages if merged else 0), ("CLOSED", pages if merged else 0)):
        if not limit:
            continue
        data, nodes = paged(PRS_QUERY, dict(names(), states=[state]), lambda found: found["repository"]["pullRequests"], limit)
        default = ((data.get("repository") or {}).get("defaultBranchRef") or {}).get("name") or default
        for pr in nodes:
            task = pr_task(pr)
            if not task or pr.get("isCrossRepository") or (state == "MERGED" and pr.get("baseRefName") != default):
                continue
            groups.setdefault(task, []).append({"number": pr["number"], "state": state, "merged_at": pr.get("mergedAt"),
                                                "closed_at": pr.get("closedAt"), "commit": (pr.get("mergeCommit") or {}).get("oid")})
    return groups, default


def task_merges(task, branch):
    if not task:
        return []
    nodes = gql(TASK_PRS_QUERY, {"q": "repo:" + REPO + ' is:pr is:merged "' + task + '"'})["search"]["nodes"]
    return [{"number": pr["number"], "state": "MERGED", "merged_at": pr.get("mergedAt"), "commit": (pr.get("mergeCommit") or {}).get("oid")}
            for pr in nodes if pr and pr.get("number") and pr_task(pr) == task and not pr.get("isCrossRepository") and pr.get("baseRefName") == branch]


def closing_merge(item, branch):
    pr = item.get("closer") or {}
    if (item["open"] or item.get("reason") != "COMPLETED" or pr.get("__typename") != "PullRequest"
            or pr.get("state") != "MERGED" or pr.get("isCrossRepository") is not False
            or (pr.get("repository") or {}).get("nameWithOwner", "").lower() != REPO.lower()
            or not branch or pr.get("baseRefName") != branch or not pr.get("mergedAt")):
        return None
    return dict(number=pr["number"], state="MERGED", merged_at=pr["mergedAt"], commit=(pr.get("mergeCommit") or {}).get("oid"))


def served_sha(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8", "replace")) if response.getcode() == 200 else None
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return None
    sha = body.get("sha") if isinstance(body, dict) else None
    return sha if isinstance(sha, str) and SHA_RE.fullmatch(sha) else None


def answers(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=10) as response:
            return response.getcode() == 200
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return False


def compare(commit, sha, cache):
    if commit == sha:
        return "identical"
    if not (SHA_RE.fullmatch(commit or "") and SHA_RE.fullmatch(sha or "")):
        return ""
    if (commit, sha) not in cache:
        found = gh(["api", "repos/" + REPO + "/compare/" + commit + "..." + sha + "?per_page=1", "--jq", ".status"])
        cache[(commit, sha)] = found.stdout.strip() if found.returncode == 0 else ""
    return cache[(commit, sha)]


def deploy_runs(workflow, branch):
    args = ["run", "list", "--repo", REPO, "--workflow", workflow, "--limit", "30", "--json", "databaseId,headSha,status,conclusion,createdAt"]
    try:
        rows = json.loads(gh_out(args + (["--branch", branch] if branch else [])) or "[]")
    except (WorkError, ValueError):
        return []
    runs = [row for row in rows if isinstance(row, dict) and row.get("conclusion") != "skipped"]
    return sorted(runs, key=lambda row: (str(row.get("createdAt") or ""), str(row.get("databaseId") or "")), reverse=True)


def release_check(branch):
    check, health = facts_check(branch), variable("SHERIFF_HEALTH_URL")
    if not health:
        return check
    if not answers(health):
        return lambda commit: ""
    return lambda commit: (check(commit) + ", and " + health + " answers 200") if check(commit) else ""


def facts_check(branch):
    url, workflow, cache = variable("SHERIFF_VERSION_URL"), variable("SHERIFF_DEPLOY_WORKFLOW"), {}
    if url:
        sha = served_sha(url)
        return lambda commit: ("production serves `" + sha + "`, which contains `" + commit + "`"
                               if sha and compare(commit, sha, cache) in ("ahead", "identical") else "")
    if workflow:
        runs = deploy_runs(workflow, branch)

        def check(commit):
            for run in runs:
                status = compare(commit, str(run.get("headSha") or ""), cache)
                if status == "behind":
                    return ""
                if status in ("ahead", "identical"):
                    done = run.get("status") == "completed" and run.get("conclusion") == "success"
                    return ("deploy run " + str(run.get("databaseId")) + " of " + workflow + " succeeded on `" + str(run.get("headSha")) +
                            "`, which contains `" + commit + "`") if done else ""
            return ""
        return check
    return lambda commit: "`" + commit + "` is merged and no release check is configured, so the merge is the release"


def latest_merge(item, prs):
    counted = item["stage"] in ("Merged", "Released", "Verified")
    merged = [pr for pr in prs if pr["state"] == "MERGED" and (counted or (pr["merged_at"] or "") >= item["created"])]
    return max(merged, key=lambda pr: pr["merged_at"] or "") if merged else None


def derive(item, prs, released):
    stage = item["stage"]
    if item["decision"] or stage == "Verified":
        return None
    rank = FORWARD.index(stage) if stage in FORWARD else -1
    if any(pr["state"] == "OPEN" for pr in prs):
        return "In progress" if stage == "Parked" or rank < 1 else None
    merge = None if stage == "Parked" else latest_merge(item, prs)
    best = "Verified" if item["verify"] == "Release only" else "Released"
    if not merge or rank >= FORWARD.index(best):
        return None
    target = best if merge["commit"] and released(merge["commit"]) else "Merged"
    return target if FORWARD.index(target) > rank else None


EVIDENCE_QUERY = """query($ids:[ID!]!,$before:String){nodes(ids:$ids){... on Issue{id
 comments(last:100,before:$before){pageInfo{hasPreviousPage startCursor} nodes{body}}}}}"""


def marked_sha(body):
    lines = (body or "").strip().splitlines()
    match = VERIFIED_RE.fullmatch(lines[-1].strip()) if lines else None
    return match.group(1) if match else None


def recorded(items):
    found = {}
    for start in range(0, len(items), 100):
        for node in filter(None, gql(EVIDENCE_QUERY, {"ids": [item["node"] for item in items[start:start + 100]]})["nodes"]):
            markers = found[node["id"]] = set()
            page = node.get("comments") or {}
            while True:
                markers.update(filter(None, (marked_sha((entry or {}).get("body")) for entry in page.get("nodes") or [])))
                if not (page.get("pageInfo") or {}).get("hasPreviousPage"):
                    break
                variables = {"ids": [node["id"]], "before": page["pageInfo"]["startCursor"]}
                page = gql(EVIDENCE_QUERY, variables)["nodes"][0]["comments"]
    return found


def unproven(item, prs, released, shas):
    if item["decision"] or item["stage"] != "Verified":
        return None
    merge = latest_merge(item, prs)
    if shas and (not merge or merge["commit"] in shas):
        return None
    if merge:
        return "Released" if merge["commit"] and released(merge["commit"]) else "Merged"
    return "In progress" if any(pr["state"] == "OPEN" for pr in prs) else "Candidate"


REVERT_NOTE = ("Stage was Verified without valid recorded evidence, so it was set back to {stage}{reopened}. Verified needs evidence recorded with "
               "`gh sheriff task verify {task} --evidence-file <file>`, or by the automatic release verification for \"Release only\" work.")
SET_MUTATION = "mutation($issue:ID!,$fields:[IssueFieldCreateOrUpdateInput!]!){setIssueFieldValue(input:{issueId:$issue,issueFields:$fields}){issue{number}}}"
COMMENT_MUTATION = "mutation($id:ID!,$body:String!){addComment(input:{subjectId:$id,body:$body}){clientMutationId}}"
CLOSE_MUTATION = "mutation($id:ID!,$reason:IssueClosedStateReason){closeIssue(input:{issueId:$id,stateReason:$reason}){clientMutationId}}"
REOPEN_MUTATION = "mutation($id:ID!){reopenIssue(input:{issueId:$id}){clientMutationId}}"
CREATE_MUTATION = "mutation($input:CreateIssueInput!){createIssue(input:$input){issue{id number url}}}"
BLOCK_MUTATION = "mutation($issue:ID!,$blocking:ID!){addBlockedBy(input:{issueId:$issue,blockingIssueId:$blocking}){clientMutationId}}"
ADD_LABEL = "mutation($id:ID!,$labels:[ID!]!){addLabelsToLabelable(input:{labelableId:$id,labelIds:$labels}){clientMutationId}}"
REMOVE_LABEL = "mutation($id:ID!,$labels:[ID!]!){removeLabelsFromLabelable(input:{labelableId:$id,labelIds:$labels}){clientMutationId}}"
LABEL_QUERY = "query($owner:String!,$name:String!,$label:String!){repository(owner:$owner,name:$name){label(name:$label){id}}}"


def field_inputs(known, stage=None, verify=None, next_action=None):
    out = []
    for key, value, allowed in (("stage", stage, STAGES), ("verify", verify, VERIFY)):
        if value is None:
            continue
        if value not in allowed:
            raise WorkError(FIELDS[key] + " must be one of: " + ", ".join(allowed))
        options = {option["name"]: option["id"] for option in known["fields"][key].get("options") or []}
        if value not in options:
            raise WorkError("the issue field " + FIELDS[key] + " has no option " + value)
        out.append({"fieldId": known["fields"][key]["id"], "singleSelectOptionId": options[value]})
    if next_action is not None:
        if len(next_action) > TEXT_LIMIT:
            raise WorkError(FIELDS["next"] + " holds at most " + str(TEXT_LIMIT) + " characters; put the detail in a comment")
        field = known["fields"]["next"]["id"]
        out.append({"fieldId": field, "textValue": next_action} if next_action else {"fieldId": field, "delete": True})
    return out


def set_fields(known, item, **values):
    inputs = field_inputs(known, **values)
    if inputs:
        gql(SET_MUTATION, {"issue": item["node"], "fields": inputs})
    mirror_status(item["node"], values.get("stage"))


def comment(item, body, mark=AGENT_MARK):
    gql(COMMENT_MUTATION, {"id": item["node"], "body": body + "\n\n" + mark})


def close(item, reason="COMPLETED"):
    gql(CLOSE_MUTATION, {"id": item["node"], "reason": reason})


def reopen(item):
    gql(REOPEN_MUTATION, {"id": item["node"]})


def unchanged(item):
    node = gql(FRESH_QUERY, {"id": item["node"]})["node"] or {}
    values = field_values(node)
    return (node.get("state") == ("OPEN" if item["open"] else "CLOSED")
            and (item["open"] or (node.get("stateReason") == item["reason"] and node.get("updatedAt") == item["updated"]))
            and values.get(FIELDS["stage"]) == item["stage"] and values.get(FIELDS["verify"]) == item["verify"]
            and values.get(CLAIM_FIELD) == item.get("claimed_by") and values.get(FIELDS["next"]) == item.get("next"))


def audited(item, since):
    return item["open"] or bool(since) and (item.get("closed") or "") >= since


def closed_early(item):
    return (not item["open"] and item["reason"] == "COMPLETED" and not item["decision"]
            and item["stage"] in (None, "Candidate", "In progress"))


def pending_checks():
    since = variable("SHERIFF_WORK_STATE_SINCE")
    if not since:
        return []
    return [row for row in issues("CLOSED", PAGES) if closed_early(row) and audited(row, since)]


def tracked(item, since):
    if item["decision"]:
        return False
    if item["open"]:
        return bool(item["id"])
    if item["reason"] != "COMPLETED":
        return False
    # Keep the existing adoption boundary for tasks without a Sheriff ID or Stage.
    return bool((item["id"] and item["stage"]) or (audited(item, since) and item.get("closer")))


def abandoned(item, prs):
    return (item["stage"] == "In progress" and bool(prs) and all(pr["state"] == "CLOSED" for pr in prs)
            and any((pr.get("closed_at") or "") >= item["created"] for pr in prs))


def sync(apply, only=None, pages=PAGES):
    known = schema()
    if known["missing"]:
        return {"skipped": "no issue fields " + ", ".join(known["missing"]) + " on this repository (gh sheriff update adds them)", "changes": []}
    if isinstance(known["remaining"], int) and known["remaining"] < RESERVE:
        return {"skipped": "only " + str(known["remaining"]) + " GraphQL points left this hour; a later run catches up", "changes": []}
    since = variable("SHERIFF_WORK_STATE_SINCE")
    items = [item for item in issues("OPEN") + issues("CLOSED", pages)
             if tracked(item, since) and (not only or item["id"] == only or str(item["number"]) == only.lstrip("#"))]
    prs, branch = pull_requests(pages)
    released = release_check(branch)
    proofs = recorded([item for item in items if item["stage"] == "Verified" and not item["decision"] and audited(item, since)])
    changes = []
    for item in items:
        found = prs.get(item["id"], [])
        native = closing_merge(item, branch)
        if native:
            found = found + [native]
        elif not item["id"] or (not item["open"] and not item["stage"]):
            continue
        back = unproven(item, found, released, proofs.get(item["node"])) if audited(item, since) else None
        target, why = back or derive(item, found, released), REVERT_WHY if back else None
        if not target and item["open"] and not item["decision"]:
            if not item["stage"]:
                target, why = "Candidate", "it had no stage"
            elif abandoned(item, found):
                target, why = "Candidate", ABANDONED_WHY
        if not target:
            continue
        changes.append(dict({"id": item["id"], "number": item["number"], "open": item["open"], "from": item["stage"], "to": target},
                            **({"why": why} if why else {})))
        if not apply:
            continue
        if not unchanged(item):
            changes[-1]["skipped"] = "changed since it was read"
            continue
        if back:
            comment(item, REVERT_NOTE.format(stage=target, task=item["id"] or item["number"], reopened="" if item["open"] else " and the issue reopened"))
        if target == "Verified":
            commit = latest_merge(item, found)["commit"]
            comment(item, "Verified by release: " + released(commit) + ". Verify by is \"Release only\", so no live check is owed.",
                    VERIFIED_MARK.format(commit))
        values = {"stage": target}
        if (target == "Candidate" or native) and not item["verify"]:
            values["verify"] = "Live check"
        set_fields(known, item, **values)
        if why == ABANDONED_WHY and item.get("claimed_by") and known.get("claim"):
            release_claim(known, item)
        if back and not item["open"]:
            reopen(item)
        if target == "Verified" and item["open"]:
            close(item)
    return {"changes": changes, "applied": bool(apply), "audits_closed_since": since or None}


def reverts(result):
    return sum(1 for change in result.get("changes") or [] if change.get("why") == REVERT_WHY)


def sync_text(result):
    if result.get("skipped"):
        return result["skipped"]
    lines = [("" if result["applied"] else "would move ") + "#" + str(change["number"]) + " " + (change["id"] or "-") + ": " +
             str(change["from"] or "no stage") + " -> " + change["to"] + (" (" + change["why"] + ")" if change.get("why") else "") +
             (" (skipped: " + change["skipped"] + ")" if change.get("skipped") else "") for change in result["changes"]]
    if reverts(result):
        lines.append(str(reverts(result)) + " Verified task(s) without recorded evidence " + ("were" if result["applied"] else "would be") + " set back")
    return "\n".join(lines)


def make_id(title, taken):
    words = [word for word in re.findall(r"[A-Za-z0-9]+", title) if word.lower() not in STOP_WORDS]
    base = "-".join(word.upper() for word in words[:3])[:24].strip("-")
    base = base if len(base) > 1 else "TASK"
    base = base if base[0].isalpha() else "T-" + base
    candidate, number = base, 2
    while taken(candidate):
        candidate, number = base + "-" + str(number), number + 1
    return candidate


def label_id(name, description="Waits for a person's decision"):
    found = gql(LABEL_QUERY, dict(names(), label=name))["repository"]["label"]
    if found:
        return found["id"]
    return api(["repos/" + REPO + "/labels", "-X", "POST", "-f", "name=" + name, "-f", "color=d4c5f9",
                "-f", "description=" + description])["node_id"]


def read_text(path):
    return sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()


BOARD_QUERY = """query($login:String!,$title:String!,$cursor:String){repositoryOwner(login:$login){
 ... on ProjectV2Owner{projectsV2(first:100,query:$title,after:$cursor){pageInfo{hasNextPage endCursor} nodes{id number title url}}}}}"""
ADD_ITEM = """mutation($project:ID!,$content:ID!){addProjectV2ItemById(input:{projectId:$project,contentId:$content}){item{id}}}"""


def default_board(repo):
    return repo.split("/", 1)[1] + " work"


def board_title(repo):
    return variable("SHERIFF_PROJECT") or default_board(repo)


def matching_board(login, title, optional=False):
    cursor, match = None, None
    while True:
        try:
            owner = gql(BOARD_QUERY, {"login": login, "title": title, "cursor": cursor}).get("repositoryOwner") or {}
        except WorkError:
            if optional:
                return None
            raise
        page = owner.get("projectsV2") or {}
        for node in page.get("nodes") or []:
            if node["title"] != title:
                continue
            if match:
                raise WorkError("multiple projects named '" + title + "'. Choose a unique project title")
            match = node
        if not (page.get("pageInfo") or {}).get("hasNextPage"):
            return match
        cursor = page["pageInfo"]["endCursor"]


def board_id(title):
    return (matching_board(REPO.split("/")[0], title, optional=True) or {}).get("id")


ITEMS_QUERY = """query($id:ID!,$cursor:String){node(id:$id){... on ProjectV2{title
 status:field(name:"Status"){... on ProjectV2SingleSelectField{id options{id name}}}
 items(first:100,after:$cursor){pageInfo{hasNextPage endCursor}
  nodes{id isArchived status:fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}
   content{... on Issue{id repository{nameWithOwner} issueFieldValues(first:20){nodes{__typename
    ... on IssueFieldSingleSelectValue{name field{... on IssueFieldSingleSelect{name}}}
    ... on IssueFieldTextValue{value field{... on IssueFieldText{name}}}}}}}}}}}}"""
STATUS_QUERY = """query($id:ID!){node(id:$id){... on ProjectV2{status:field(name:"Status"){... on ProjectV2SingleSelectField{id options{id name}}}}}}"""
ITEM_QUERY = """query($issue:ID!){node(id:$issue){... on Issue{projectItems(first:20){nodes{id project{id title}
 status:fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}}"""
SET_STATUS = "mutation($project:ID!,$item:ID!,$field:ID!,$option:String!){updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,fieldId:$field,value:{singleSelectOptionId:$option}}){projectV2Item{id}}}"
WARNED = set()
BOARDS = {}


def warn(text):
    if text not in WARNED:
        WARNED.add(text)
        print("warning: " + text, file=sys.stderr)


def status_state(project, field):
    field = field or {}
    return {"project": project, "field": field.get("id"), "options": {option["name"]: option["id"] for option in field.get("options") or []}}


def board_state(project):
    if project not in BOARDS:
        try:
            state = status_state(project, gql(STATUS_QUERY, {"id": project})["node"].get("status"))
        except (WorkError, KeyError, TypeError, AttributeError):
            state = status_state(project, None)
        BOARDS[project] = state
        if not state["field"]:
            warn("the board has no readable Status field, so Status is not mirrored")
    return BOARDS[project]


def mirror_status(issue_node, stage, board=None):
    if not stage:
        return
    try:
        board = board or board_id(board_title(REPO))
        if not board:
            return
        nodes = ((gql(ITEM_QUERY, {"issue": issue_node}).get("node") or {}).get("projectItems") or {}).get("nodes") or []
        for entry in nodes:
            if entry["project"]["id"] != board or (entry.get("status") or {}).get("name") == stage:
                continue
            state = board_state(entry["project"]["id"])
            if not state["field"]:
                continue
            if stage not in state["options"]:
                warn("the board's Status has no option named " + stage + ", so Status is not mirrored (gh sheriff update adds it)")
                continue
            gql(SET_STATUS, {"project": state["project"], "item": entry["id"], "field": state["field"], "option": state["options"][stage]})
    except WorkError as error:
        warn("the board refused the Status write, so Status is not mirrored: " + str(error)[:120])


ENROLL_QUERY = """query($owner:String!,$name:String!,$cursor:String){
 repository(owner:$owner,name:$name){issues(first:100,after:$cursor,orderBy:{field:CREATED_AT,direction:DESC}){
 pageInfo{hasNextPage endCursor} nodes{id number createdAt}}}}"""
MEMBERSHIP_QUERY = """query($owner:String!,$name:String!,$number:Int!,$cursor:String){
 repository(owner:$owner,name:$name){issue(number:$number){createdAt issueFieldValues(first:20){nodes{
 ... on IssueFieldSingleSelectValue{name field{... on IssueFieldSingleSelect{name}}}}}
 id projectItems(first:100,after:$cursor,includeArchived:true){pageInfo{hasNextPage endCursor}
 nodes{id isArchived project{id} status:fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}}}}}}"""


def missing_issues(present, since):
    cursor = None
    while True:
        page = gql(ENROLL_QUERY, dict(names(), cursor=cursor))["repository"]["issues"]
        for issue in page["nodes"]:
            if issue["createdAt"] < since:
                return
            if issue["id"] not in present:
                yield issue["number"]
        if not page["pageInfo"]["hasNextPage"]:
            return
        cursor = page["pageInfo"]["endCursor"]


def issue_membership(board, number):
    cursor = None
    while True:
        issue = gql(MEMBERSHIP_QUERY, dict(names(), number=number, cursor=cursor))["repository"]["issue"]
        page = issue["projectItems"]
        for entry in page["nodes"]:
            if entry["project"]["id"] == board:
                return issue, entry
        if not page["pageInfo"]["hasNextPage"]:
            return issue, None
        cursor = page["pageInfo"]["endCursor"]


def board_status(title, apply, enroll_since=None, numbers=None):
    if enroll_since is not None:
        try:
            pattern = "%Y-%m-%dT%H:%M:%SZ"
            if time.strftime(pattern, time.strptime(enroll_since, pattern)) != enroll_since:
                raise ValueError
        except ValueError:
            raise WorkError("enrollment needs the work-state start time in UTC (YYYY-MM-DDTHH:MM:SSZ)")
    board = board_id(title)
    if not board:
        raise WorkError("no board '" + title + "' owned by " + REPO.split("/")[0] + ", or this token cannot read projects (gh auth refresh -s project)")
    cursor, rows, total, present = None, [], 0, set()
    if numbers:
        node = gql(STATUS_QUERY, {"id": board})["node"]
    else:
        while True:
            node = gql(ITEMS_QUERY, {"id": board, "cursor": cursor})["node"]
            total += len(node["items"]["nodes"])
            for entry in node["items"]["nodes"]:
                issue = entry.get("content") or {}
                if entry.get("isArchived") or (issue.get("repository") or {}).get("nameWithOwner", "").lower() != REPO.lower():
                    continue
                present.add(issue.get("id"))
                stage = field_values(issue).get(FIELDS["stage"])
                if stage and (entry.get("status") or {}).get("name") != stage:
                    rows.append((entry["id"], stage))
            if not node["items"]["pageInfo"]["hasNextPage"]:
                break
            cursor = node["items"]["pageInfo"]["endCursor"]
    state = status_state(board, node.get("status"))
    if not state["field"]:
        raise WorkError("the board has no Status field")
    missing = 0
    candidates = sorted(set(numbers or []))
    if not numbers and enroll_since:
        candidates = missing_issues(present, enroll_since)
    for number in candidates:
        issue, entry = issue_membership(board, number)
        stage = field_values(issue).get(FIELDS["stage"])
        if entry:
            if numbers:
                total += 1
            if not entry["isArchived"] and stage and (entry.get("status") or {}).get("name") != stage:
                rows.append((entry["id"], stage))
        elif enroll_since and issue["createdAt"] >= enroll_since:
            missing += 1
            if apply:
                result = gql(ADD_ITEM, {"project": board, "content": issue["id"]})
                entry_id = result["addProjectV2ItemById"]["item"]["id"]
                if stage:
                    rows.append((entry_id, stage))
    counts = {}
    for _, stage in rows:
        counts[stage] = counts.get(stage, 0) + 1
    if apply:
        for entry_id, stage in rows:
            if stage in state["options"]:
                gql(SET_STATUS, {"project": board, "item": entry_id, "field": state["field"], "option": state["options"][stage]})
    return {"board": title, "items": total, "missing": missing, "added": missing if apply else 0,
            "differ": len(rows), "by_stage": counts,
            "no_status_option": sorted(stage for stage in counts if stage not in state["options"]), "applied": bool(apply)}


BOARD_ISSUES_QUERY = """query($id:ID!,$cursor:String){node(id:$id){... on ProjectV2{items(first:100,after:$cursor){
 pageInfo{hasNextPage endCursor} nodes{content{... on Issue{id}}}}}}}"""


def board_issues(board):
    return {(entry.get("content") or {}).get("id") for entry in paged(BOARD_ISSUES_QUERY, {"id": board}, lambda data: data["node"]["items"], MAX_PAGES)[1]}


def add_to_board(board, items):
    added = 0
    for item in items:
        gql(ADD_ITEM, {"project": board, "content": item["node"]})
        added += 1
    return added


def new_task(known, args):
    body = read_text(args.body_file) if args.body_file else ""
    if len(body) > BODY_LIMIT:
        raise WorkError("the body is " + str(len(body)) + " characters; an issue holds " + str(BODY_LIMIT))
    open_ids = {item["id"] for item in issues("OPEN") if item["id"]}

    def taken(task):
        return task in open_ids or bool(closed_matches(task))
    if args.id:
        if not ID_RE.fullmatch(args.id):
            raise WorkError("a task id is capitals, digits and hyphens, starting with a capital")
        if taken(args.id):
            raise WorkError(args.id + " already names an issue")
    task = args.id or make_id(args.title, taken)
    blockers, blocked = [lookup(name) for name in args.blocked_by], [lookup(name) for name in args.blocks]
    decision = args.type == "Decision"
    payload = {"repositoryId": known["repo"], "title": (task + ": " + args.title.strip())[:256], "body": body,
               "issueFields": field_inputs(known, **({} if decision else {"stage": "Candidate", "verify": args.verify}))}
    if args.type in known["types"]:
        payload["issueTypeId"] = known["types"][args.type]
    else:
        payload["labelIds"] = [label_id(args.type.lower())]
    board = board_id(args.project or board_title(REPO))
    if board:
        payload["projectV2Ids"] = [board]
    made = gql(CREATE_MUTATION, {"input": payload})["createIssue"]["issue"]
    links = [(made["id"], entry["node"]) for entry in blockers] + [(entry["node"], made["id"]) for entry in blocked]
    for issue, blocking in links:
        gql(BLOCK_MUTATION, {"issue": issue, "blocking": blocking})
    if not decision and board:
        mirror_status(made["id"], "Candidate", board)
    return {"id": task, "number": made["number"], "url": made["url"], "on_board": bool(board),
            "blocked_by": [entry["number"] for entry in blockers], "blocks": [entry["number"] for entry in blocked]}


def claimant(by):
    who = (by or setting("SHERIFF_AGENT")).strip()
    if not who:
        found = gh(["api", "user", "--jq", ".login"])
        who = found.stdout.strip() if found.returncode == 0 else ""
    if not who:
        raise WorkError("cannot tell who you are: pass --by <name> or set SHERIFF_AGENT (a GitHub App token has no user login)")
    return who


def claim_field(known):
    if not known["claim"]:
        raise WorkError("the repository has no issue field " + CLAIM_FIELD + ": run gh sheriff update")
    return known["claim"]["id"]


def claim(known, item, who):
    field, number = claim_field(known), "#" + str(item["number"])
    if not item["open"]:
        raise WorkError(number + " is closed")
    if item["claimed_by"] and item["claimed_by"] != who:
        raise WorkError(number + " is claimed by " + item["claimed_by"] + "; pick another task")
    if item["claimed_by"] != who:
        gql(SET_MUTATION, {"issue": item["node"], "fields": [{"fieldId": field, "textValue": who}]})
        time.sleep(CLAIM_SETTLE)
        holder = field_values(gql(FRESH_QUERY, {"id": item["node"]})["node"] or {}).get(CLAIM_FIELD)
        if holder != who:
            raise WorkError(number + " was claimed by " + str(holder or "someone else") + " at the same time; pick another task")
    return {"ok": True, "number": item["number"], "claimed_by": who}


def release_claim(known, item):
    gql(SET_MUTATION, {"issue": item["node"], "fields": [{"fieldId": claim_field(known), "delete": True}]})


def release(known, item, by, force):
    claim_field(known)
    holder = item["claimed_by"]
    if holder and not force and holder != claimant(by):
        raise WorkError("#" + str(item["number"]) + " is claimed by " + holder + "; --force releases it anyway")
    if holder:
        release_claim(known, item)
    return {"ok": True, "number": item["number"], "released": holder}


def drop(known, item, reason):
    if not item["open"]:
        raise WorkError("#" + str(item["number"]) + " is closed")
    comment(item, "Dropped: " + reason.strip())
    if item["claimed_by"] and known["claim"]:
        release_claim(known, item)
    close(item, "NOT_PLANNED")
    return {"ok": True, "number": item["number"], "released": item["claimed_by"]}


def ask(item, question, people, clear):
    if clear:
        if item["asked"]:
            gql(REMOVE_LABEL, {"id": item["node"], "labels": [label_id(ASK_LABEL, "Waits for a person's answer")]})
        return {"ok": True, "number": item["number"], "asked": False}
    if not item["open"]:
        raise WorkError("#" + str(item["number"]) + " is closed")
    people = [name.strip().lstrip("@") for entry in (people or [variable("SHERIFF_DECIDERS")]) for name in re.split(r"[\s,]+", entry or "") if name.strip("@ ")]
    if not people:
        raise WorkError("whom to ask: pass --to <login> or set SHERIFF_DECIDERS")
    if not (question or "").strip():
        raise WorkError("the question is empty")
    gql(ADD_LABEL, {"id": item["node"], "labels": [label_id(ASK_LABEL, "Waits for a person's answer")]})
    comment(item, " ".join("@" + name for name in people) + " " + question.strip() + "\n\nReply on this issue; the work waits for your answer.")
    api(["repos/" + REPO + "/issues/" + str(item["number"]) + "/assignees", "-X", "POST"] + [arg for name in people for arg in ("-f", "assignees[]=" + name)])
    return {"ok": True, "number": item["number"], "asked": True, "to": people}


def blocker_met(blocker, by_number):
    return not blocker["open"] or (by_number.get(blocker["number"]) or {}).get("stage") in ("Released", "Verified")


def overview(items, busy=frozenset()):
    by_number = {item["number"]: item for item in items if item["open"]}
    work = [item for item in items if item["open"] and not item["decision"] and (item["id"] or item["stage"])]
    blocked = [item for item in work if item["stage"] in ("Candidate", "In progress", None)
               and any(not blocker_met(blocker, by_number) for blocker in item["blocked_by"])]
    ready = [item for item in work if item["stage"] == "Candidate" and item not in blocked and not item["claimed_by"] and not item["needs_decision"]
             and not item.get("asked") and item["id"] not in busy]
    asking = [item for item in items if item["open"] and (item["decision"] or item.get("asked") or item["needs_decision"])]
    return {"replies_waiting": [item for item in items if item["open"] and item["awaits_reply"]],
            "needs_you": sorted(asking, key=priority_key),
            "blocked": blocked,
            "ready": sorted(ready, key=priority_key),
            "stages": {stage: [item for item in work if item["stage"] == stage] for stage in STAGES},
            "no_stage": [item for item in work if item["stage"] not in STAGES]}


def render(view):
    sections = [("A person commented last: read it and reply", view["replies_waiting"]), ("Needs human", view["needs_you"]),
                ("Closed before verification", view.get("pending_checks", [])),
                ("Blocked", view["blocked"]), ("Ready: unclaimed, unblocked candidates without an open pull request", view["ready"])] + [(stage, view["stages"][stage]) for stage in STAGES] + [("No stage", view["no_stage"])]
    lines = []
    for heading, rows in sections:
        lines.append(heading + ": " + str(len(rows)) + (" (first " + str(SHOWN) + " shown; --json lists all)" if len(rows) > SHOWN else ""))
        for row in rows[:SHOWN]:
            lines.append("  #" + str(row["number"]) + " " + (row["id"] or "-") + ": " + row["title"][:90] +
                         ("  [claimed by " + row["claimed_by"] + "]" if row.get("claimed_by") else "") + ("  -> " + row["next"] if row.get("next") else ""))
    return "\n".join(lines)


OWNERSHIP = """query($id:ID!,$cursor:String){node(id:$id){... on Issue{
 comments(first:100,after:$cursor){pageInfo{hasNextPage endCursor}
 nodes{body lastEditedAt author{... on User{databaseId}}}}}}}"""


def accepted_by(item):
    cursor = owner = None
    while True:
        page = gql(OWNERSHIP, {"id": item["node"], "cursor": cursor})["node"]["comments"]
        rows = [{"user_id": (row.get("author") or {}).get("databaseId"), "edited": bool(row.get("lastEditedAt")),
                 "body": row["body"]} for row in page["nodes"]]
        accepted = accounts.acceptance(rows)
        if accepted:
            owner = accepted["user_id"]
        if not page["pageInfo"]["hasNextPage"]:
            return owner
        cursor = page["pageInfo"]["endCursor"]


def user_id():
    user = api(["user"])
    if user.get("type") != "User" or not user.get("id"):
        raise WorkError("use your personal GitHub identity to accept work")
    return user["id"]


def own_tasks(view, person, shared):
    seen = {}

    def eligible(item):
        if item["number"] not in seen:
            seen[item["number"]] = accepted_by(item)
        owner = seen[item["number"]]
        item["owner_id"] = owner
        return (owner or (None if shared else item.get("author_id"))) == person

    for section in ("ready", "needs_you", "replies_waiting", "blocked", "no_stage", "pending_checks"):
        if section in view:
            view[section] = [row for row in view[section] if eligible(row)]
    ready = {row["number"] for row in view["ready"]}
    for stage, rows in view["stages"].items():
        if stage in ("Candidate", "In progress"):
            rows = [row for row in rows if row["number"] in ready or row["claimed_by"]]
        view["stages"][stage] = [row for row in rows if eligible(row)]
    return view


def accept(item, person):
    if not item["open"] or item["decision"]:
        raise WorkError("only an open task can be accepted")
    gql(COMMENT_MUTATION, {"id": item["node"], "body": "/sheriff accept"})
    if accepted_by(item) != person:
        raise WorkError("could not confirm ownership after acceptance")
    return {"ok": True, "number": item["number"], "owner_id": person}


def personal_claim(known, item, who, owner_id):
    person = owner_id if owner_id is not None else user_id()
    accepted = accepted_by(item)
    if person <= 0 or (accepted or (None if owner_id is not None else item.get("author_id"))) != person:
        raise WorkError("another owner or no eligible author; the new owner must explicitly accept this task")
    result = claim(known, item, who)
    current = accepted_by(item)
    if not current and not accepted:
        accept(item, person)
    elif current != person:
        raise WorkError("ownership changed during claim; stop work")
    return dict(result, owner_id=person)


def worker_options(command):
    group = command.add_mutually_exclusive_group()
    group.add_argument("--mine", action="store_true", help="use my GitHub identity for my own issues and accepted tasks")
    group.add_argument("--owner-id", type=int, help="shared worker routing only, for tasks already accepted by this numeric GitHub user ID")


def verify_release(known, item, evidence, expected=None):
    manual = expected is None and closed_early(item) and not item.get("closer") and item.get("linked_pr") is False
    if item["stage"] != "Released" and not manual:
        raise WorkError("#" + str(item["number"]) + " is at " + str(item["stage"]) + "; only released work can be verified")
    if len(evidence) < EVIDENCE_MIN:
        raise WorkError("the evidence must say what was exercised in production and what was observed")
    prs, branch = pull_requests()
    found = prs.get(item["id"], [])
    merges = {pr["number"]: pr for pr in [pr for pr in found if pr["state"] == "MERGED"] + task_merges(item["id"], branch)}
    native = closing_merge(item, branch)
    if native:
        merges[native["number"]] = native
    elif item.get("closer") and not merges:
        raise WorkError("cannot confirm a released closing pull request in this repository")
    merge = latest_merge(item, list(merges.values()))
    every = pull_requests(MAX_PAGES)[0].get(item["id"], []) if not merge and item["id"] else []
    merge = merge or latest_merge(item, [pr for pr in every if pr["state"] == "MERGED"])
    if manual and (found or merges or every or not unchanged(item)):
        raise WorkError("the issue changed or has pull requests; check the task and its release before verifying")
    if not merge and (every or item.get("linked_pr")):
        raise WorkError("#" + str(item["number"]) + " has pull requests but no merge known to be released, so there is nothing released to verify")
    if merge and not (merge["commit"] and release_check(branch)(merge["commit"])):
        raise WorkError("#" + str(item["number"]) + " has no merge into the default branch known to be released, so there is no released commit to verify")
    if expected is not None:
        if (not merge or merge["commit"] != expected or any(pr["state"] == "OPEN" for pr in found)
                or not unchanged(item) or expected in recorded([item])[item["node"]]):
            raise WorkError("the task, merge or evidence changed during verification")
    comment(item, "## Verified in production\n\n" + evidence, VERIFIED_MARK.format(merge["commit"] if merge else NO_MERGE))
    set_fields(known, item, stage="Verified", next_action="")
    if item["open"]:
        close(item)


def run(args):
    use_repo(args.repo)
    command = args.task_command
    if command == "sync":
        result = sync(args.apply, args.task, args.pages)
        if args.apply and setting("GITHUB_OUTPUT"):
            with open(setting("GITHUB_OUTPUT"), "a", encoding="utf-8") as output:
                print("changed=" + " ".join(str(row["number"]) for row in result["changes"] if not row.get("skipped")), file=output)
        return sync_text(result)
    if command == "board-status":
        expected = setting("SHERIFF_BOARD_APP")
        if expected and setting("GH_ACTOR_LOGIN") != expected + "[bot]":
            raise WorkError("the installed board App does not match SHERIFF_BOARD_APP")
        return board_status(args.project or board_title(REPO), args.apply, args.enroll_since, args.issue)
    if command == "status":
        active = issues("OPEN")
        view = overview(active, set(pull_requests(merged=False)[0]))
        view["pending_checks"] = pending_checks()
        # A closing reference can close the issue before production verification.
        # Include it in its stage only, never in the worker's ready or reply queues.
        seen = {row["number"] for row in active}
        for stage in ("Merged", "Released"):
            for row in issues("CLOSED", stage=stage):
                if (row["number"] not in seen and row["stage"] == stage and not row["decision"]
                        and not row["open"] and row["reason"] == "COMPLETED"):
                    view["stages"][stage].append(row)
                    seen.add(row["number"])
        if args.mine or args.owner_id is not None:
            own_tasks(view, args.owner_id if args.owner_id is not None else user_id(), args.owner_id is not None)
        return view if args.json else render(view)
    if command == "accept":
        return accept(lookup(args.task), user_id())
    if command == "show":
        return lookup(args.task)
    if command == "reply":
        body = read_text(args.body_file).strip()
        if not body:
            raise WorkError("the reply is empty")
        item = lookup(args.task)
        comment(item, body)
        return {"ok": True, "number": item["number"]}
    known = require(schema())
    if command == "new":
        return new_task(known, args)
    item = lookup(args.task)
    if not item["open"] and item["reason"] != "COMPLETED":
        raise WorkError("#" + str(item["number"]) + " is closed as " + str(item["reason"] or "not planned").lower().replace("_", " "))
    if command == "claim":
        if args.mine or args.owner_id is not None:
            return personal_claim(known, item, claimant(args.by), args.owner_id)
        return claim(known, item, claimant(args.by))
    if command == "release":
        return release(known, item, args.by, args.force)
    if command == "drop":
        return drop(known, item, args.reason)
    if command == "ask":
        return ask(item, args.question, args.to, args.clear)
    if command == "set":
        if args.stage is None and args.verify is None and args.next is None:
            raise WorkError("nothing to set: pass --stage, --next or --verify")
        if args.stage == "Verified":
            raise WorkError("use the verify command, which records the evidence")
        if args.stage in DERIVED and item["id"] in pull_requests(merged=False)[0]:
            raise WorkError(item["id"] + " has an open pull request, so its stage follows the pull request and the release; do not set " + args.stage + " by hand")
        set_fields(known, item, stage=args.stage, verify=args.verify, next_action=args.next)
    if command == "verify":
        verify_release(known, item, read_text(args.evidence_file).strip())
    return {"ok": True, "number": item["number"]}


def add_commands(parser):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", help="owner/name (default: the repository in the current folder)")
    sub = parser.add_subparsers(dest="task_command", required=True)
    new = sub.add_parser("new", parents=[common], help="open a task issue at Stage Candidate")
    new.add_argument("title")
    new.add_argument("--id", help="task id: capitals, digits and hyphens (default: made from the title)")
    new.add_argument("--type", choices=TYPES, default="Task")
    new.add_argument("--verify", choices=VERIFY, default="Live check", help="how the work is verified (default: Live check)")
    new.add_argument("--body-file", help="the issue body; - reads standard input")
    new.add_argument("--project", help="the board the task joins (default: SHERIFF_PROJECT, else the repository's name plus ' work')")
    new.add_argument("--blocked-by", action="append", default=[], metavar="TASK", help="a task or #issue this one waits for (repeatable)")
    new.add_argument("--blocks", action="append", default=[], metavar="TASK", help="a task or #issue that waits for this one (repeatable)")
    change = sub.add_parser("set", parents=[common], help="set what pull requests and releases cannot show")
    change.add_argument("task", help="task id or #issue number")
    change.add_argument("--stage", choices=STAGES)
    change.add_argument("--next", help="one line: who acts next and what ('' clears it)")
    change.add_argument("--verify", choices=VERIFY)
    verify = sub.add_parser("verify", parents=[common], help="record production evidence for the released merge, set Verified and close the issue")
    verify.add_argument("task", help="task id or #issue number")
    verify.add_argument("--evidence-file", required=True, help="what was exercised in production and what was observed; - reads standard input")
    claimed = sub.add_parser("claim", parents=[common], help="record who works on a task before the work starts; refused if someone else holds it")
    claimed.add_argument("task", help="task id or #issue number")
    claimed.add_argument("--by", help="who claims it (default: SHERIFF_AGENT, else your gh login)")
    worker_options(claimed)
    accepted = sub.add_parser("accept", parents=[common], help="accept future implementation, replans and reviews on your own account")
    accepted.add_argument("task", help="task id or #issue number")
    released = sub.add_parser("release", parents=[common], help="clear a task's claim")
    released.add_argument("task", help="task id or #issue number")
    released.add_argument("--by", help="who releases it (default: SHERIFF_AGENT, else your gh login)")
    released.add_argument("--force", action="store_true", help="release someone else's claim")
    asked = sub.add_parser("ask", parents=[common], help="ask a person a question: label, @mention and assign them; the task leaves ready until cleared")
    asked.add_argument("task", help="task id or #issue number")
    asked.add_argument("--question", help="what the person must answer")
    asked.add_argument("--to", action="append", help="login to ask (repeatable; default: SHERIFF_DECIDERS)")
    asked.add_argument("--clear", action="store_true", help="the question is answered: remove the label")
    shown = sub.add_parser("show", parents=[common], help="one task as JSON")
    shown.add_argument("task", help="task id or #issue number")
    dropped = sub.add_parser("drop", parents=[common], help="close a task as not planned, with the reason, and release its claim")
    dropped.add_argument("task", help="task id or #issue number")
    dropped.add_argument("--reason", required=True)
    status = sub.add_parser("status", parents=[common], help="open work and outstanding merges and releases, including closed tasks awaiting verification")
    status.add_argument("--json", action="store_true")
    worker_options(status)
    reply = sub.add_parser("reply", parents=[common], help="answer a person's comment on an issue")
    reply.add_argument("task", help="task id or #issue number")
    reply.add_argument("--body-file", required=True, help="- reads standard input")
    synced = sub.add_parser("sync", parents=[common], help="move stages from pull request and release facts (what CI runs)")
    synced.add_argument("--apply", action="store_true", help="write the changes (default: only report them)")
    synced.add_argument("--task", help="only this task id or issue number")
    synced.add_argument("--pages", type=int, default=PAGES, help="pages of 100 recent merged pull requests and closed issues to read")
    cleared = sub.add_parser("board-status", parents=[common], help="backfill: set the board's built-in Status to each item's Stage where they differ")
    cleared.add_argument("--apply", action="store_true", help="write the changes (default: only report them)")
    cleared.add_argument("--issue", type=int, action="append", help="limit the check to this issue number (repeatable)")
    cleared.add_argument("--enroll-since", help="also add missing issues created since this UTC timestamp, including closed issues")
    cleared.add_argument("--project", help="the board (default: SHERIFF_PROJECT, else the repository's name plus ' work')")
    return parser


def run_cli(args):
    try:
        result = run(args)
    except WorkError as error:
        print(json.dumps({"error": str(error)}), flush=True)
        return 1
    if result:
        print(result if isinstance(result, str) else json.dumps(result, indent=1), flush=True)
    if args.task_command == "board-status" and args.enroll_since and result["no_status_option"]:
        return 1
    return 0


def main(argv=None):
    return run_cli(add_commands(argparse.ArgumentParser(prog="work.py", description=__doc__)).parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
