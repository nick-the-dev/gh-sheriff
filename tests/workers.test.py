#!/usr/bin/env python3
"""Exercise the same authorization and publish paths used by local T3 runs."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("workers", ROOT / "scripts/workers.py")
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)
gate = w.gate
cfg = dict(owner=11, login="alice", accept=True, slug="judge", only=None, smart=None, observe=False,
           slots=1, repo="o/r", base="trunk", worker="test")
plan = dict(id=1, user_id=None, author="judge[bot]", bot=True, edited=False, created="2026-01-01T00:00:00Z",
            body="<!-- sheriff-plan v=1 base=" + "a" * 40 + " -->\n## Decision needed\nNone.\n## Problem\nTest")
accept = dict(plan, id=2, author="alice", user_id=11, bot=False, body="/sheriff accept")
issue = dict(number=4, author_id=11, comments=[plan, accept], open=True, decision=False, title="ABC: Test")
item = dict(number=4, id="ABC", open=True, decision=False, needs_decision=False, stage="Candidate", labels=[],
            node="issue", url="issue", claimed_by=None, asked=False, blocked_by=[], author_id=11, awaits_reply=None)
job = dict(number=4, task="ABC", smart=False, plan=1, version=1, acceptance=2, node="issue")


class LiveChecks(unittest.TestCase):
    sha = "a" * 40
    released = dict(item, stage="Released", verify="Live check", open=False, reason="COMPLETED", next="Owner deploys the change")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        (home / "checks").mkdir()
        self.check = home / "checks" / ("4-" + self.sha)
        self.rows = [self.released]
        self.merge = dict(state="MERGED", commit=self.sha, merged_at="2026-01-02", number=8)
        for changes in (patch.object(w, "HERE", home),
                        patch.object(w.work, "pending_checks", return_value=[]),
                        patch.object(w.work, "issues", side_effect=lambda state, stage: [] if state == "OPEN" else self.rows),
                        patch.object(w.work, "task_merges", return_value=[self.merge]),
                        patch.object(w.work, "lookup", return_value=self.released),
                        patch.object(w.work, "schema", return_value={"missing": []})):
            changes.start()
            self.addCleanup(changes.stop)

    def test_only_completed_live_checks_reach_the_verifier(self):
        self.rows.extend(dict(self.released, number=n, **change) for n, change in enumerate([
            dict(stage="Verified"), dict(verify="Awaits event"), dict(verify="Release only"), dict(decision=True),
            dict(reason="NOT_PLANNED")], 5))
        self.assertEqual(w.live_checks(cfg), [dict(number=4, merge=self.sha, result="manual")])

    def test_closed_early_is_reported_but_never_automatically_verified(self):
        self.rows = []
        with patch.object(w.work, "pending_checks", return_value=[dict(self.released, stage="Candidate")]), \
                patch.object(w.work, "verify_release") as verify:
            self.assertEqual(w.live_checks(cfg), [dict(number=4, merge=None, result="manual")])
            verify.assert_not_called()

    def test_missing_task_id_still_uses_the_native_merge_for_a_pinned_check(self):
        self.rows = [dict(self.released, id=None)]
        with patch.object(w.work, "task_merges", return_value=[]), patch.object(w.work, "closing_merge", return_value=self.merge):
            self.assertEqual(w.live_checks(cfg), [dict(number=4, merge=self.sha, result="manual")])

    def test_hook_is_pinned_and_gets_no_token(self):
        self.check.write_text('#!/bin/sh\n[ -z "$GH_TOKEN$BW_SESSION" ] || exit 1\necho "Production exercised the live controls and returned the expected result"\n')
        self.check.chmod(0o700)
        with patch.dict(os.environ, {"GH_TOKEN": "dummy", "BW_SESSION": "dummy"}), patch.object(w.work, "verify_release") as verify:
            self.assertEqual(w.live_checks(cfg)[0]["result"], "verified")
            verify.assert_called_once()
            self.assertEqual(verify.call_args.kwargs["expected"], self.sha)
            self.merge["commit"] = "b" * 40
            self.assertEqual(w.live_checks(cfg)[0]["result"], "manual")

    def test_no_write_for_a_pending_deploy_failure_or_changed_task(self):
        with patch.object(w.work, "verify_release") as verify, patch.object(w.work, "lookup", return_value=dict(self.released, stage="Parked")):
            for code, result in [(75, "waiting"), (1, "failed"), (0, "failed")]:
                self.check.write_text("#!/bin/sh\nexit " + str(code) + "\n")
                self.check.chmod(0o700)
                self.assertEqual(w.live_checks(cfg)[0]["result"], result)
            verify.assert_not_called()

    def test_waiting_without_a_documented_next_step_needs_attention(self):
        self.rows = [dict(self.released, next=None)]
        self.check.write_text("#!/bin/sh\nexit 75\n")
        self.check.chmod(0o700)
        self.assertEqual(w.live_checks(cfg)[0]["result"], "failed")


class Routing(unittest.TestCase):
    def test_only_accepted_or_explicitly_authorized_own(self):
        for author, owner, consent, expected in [(11, None, False, False), (11, None, True, True),
                (22, None, True, False), (22, 11, False, True), (11, 22, True, False)]:
            comments = [plan] + ([dict(accept, user_id=owner)] if owner else [])
            self.assertEqual(bool(w.binding(dict(cfg, accept=consent), dict(issue, author_id=author, comments=comments))), expected)

    def test_reject_forged_stale_and_pending_plans(self):
        for comments in [[dict(plan, author="other")], [dict(plan, bot=False)], [dict(plan, edited=True, editor="owner")],
                         [dict(plan, body=plan["body"].replace("None.", "Proceed?"))],
                         [dict(plan, body=plan["body"].replace(" -->", " superseded-by=2 -->"))],
                         [plan, dict(accept, body="/sheriff replan changed")],
                         [plan, dict(plan, id=3, body="<!-- sheriff-plan-start v=2 -->")]]:
            self.assertIsNone(w.binding(cfg, dict(issue, comments=comments)))

    def test_only_route_the_selected_model_and_agent(self):
        for labels in [["agent:other"], ["agent:t3", "agent:other"], ["model:smart"]]:
            self.assertFalse(w.eligible(cfg, dict(item, labels=labels)))
        self.assertTrue(w.eligible(cfg, dict(item, labels=["agent:t3"])))
        self.assertFalse(w.eligible(dict(cfg, only=5), item))

    def test_scan_skips_other_users_duplicates_and_blocked_issues(self):
        rows = [item, dict(item, number=6, id="OTHER")]
        with patch.object(w.work, "issues", return_value=rows), patch.object(w.work, "pull_requests", return_value=({}, None)), \
                patch.object(w, "read_issue", side_effect=lambda n: issue if n == 4 else dict(issue, comments=[plan], author_id=22)):
            self.assertEqual([x["number"] for x in w.scan(cfg)["tasks"]], [4])
            rows.append(dict(item, number=9))
            self.assertFalse(w.scan(cfg)["tasks"])
            rows.pop()
            rows[0] = dict(item, blocked_by=[{"open": True, "number": 15}])
            self.assertFalse(w.scan(cfg)["tasks"])

    def test_notifications_and_every_stage_belong_to_me(self):
        rows = [dict(item), dict(item, number=8, author_id=22)]
        view = {s: rows for s in ("ready", "needs_you", "replies_waiting", "blocked", "no_stage")}
        view["stages"] = {s: rows for s in w.work.STAGES}
        with patch.object(w.work, "accepted_by", return_value=None) as get:
            w.work.own_tasks(view, 11, False)
            self.assertEqual(get.call_count, 2)
        stages = view.pop("stages")
        for group in [*view.values(), *stages.values()]:
            self.assertEqual([i["number"] for i in group], [4])

    def test_handoff_and_missing_claim_never_reacquire(self):
        held = dict(item, claimed_by=w.holder(cfg, job))
        for row, last in [(item, accept), (dict(held, claimed_by="another"), accept),
                          (held, dict(accept, id=3)), (held, dict(accept, user_id=22))]:
            with patch.object(w.work, "lookup", return_value=row), patch.object(w, "read_issue", return_value=dict(issue, comments=[plan, last])), \
                    patch.object(w.work, "personal_claim") as claim, self.assertRaises(w.Error):
                w.fresh(cfg, job)
            claim.assert_not_called()

    def test_writer_changes_stop_before_scan(self):
        with patch.object(w, "configure", return_value=({"id": 22, "login": "bob"}, {"id": 3, "default_branch": "trunk"})), \
                patch.object(Path, "read_text", return_value=json.dumps(dict(cfg, repoId=3))), patch.object(w, "scan") as scan, self.assertRaises(w.Error):
            w.run("scan", {})
        scan.assert_not_called()


class Replies(unittest.TestCase):
    def setUp(self):
        self.question = dict(node_id="C1", user={"login": "bob", "id": 22, "type": "User"}, body="Why?",
                             created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
        self.reply = dict(self.question, node_id="C2", user={"login": "alice", "id": 11, "type": "User"},
                          body="Because.\n<!-- sheriff-answer " + gate.revision(self.question) + " -->")

    def test_scoped_answer_covers_one_revision(self):
        self.assertFalse(gate.unanswered([self.question, self.reply], (), 11))
        for other in (dict(self.question, node_id="C3"), dict(self.question, body="edited"),
                      dict(self.question, updated_at="2026-01-01T00:01:00Z"),
                      dict(self.reply, body="Ordinary owner comment")):
            self.assertEqual(gate.pending_comments([self.question, self.reply, other], (), 11), [other])
        for owner in (None, 22):
            self.assertIn(self.question, gate.pending_comments([self.question, self.reply], (), owner))
        edited = dict(self.reply, updated_at="2026-01-01T01:00:00Z")
        self.assertIn(self.question, gate.pending_comments([self.question, edited], (), 11))

    def test_only_accepted_pr_author_on_exact_head(self):
        ref = dict(repository=dict(owner=dict(login="o"), name="r"), number=4)
        view = dict(headRefOid="a", closingIssuesReferences=[ref])
        with patch.dict(os.environ, {"GH_REPO": "o/r"}), patch.object(gate.planner, "read_issue", return_value=issue):
            for who, head, expected in [(11, "a", 11), (22, "a", None), (11, "b", None)]:
                with patch.object(gate, "gh_json", return_value=dict(user=dict(type="User", id=who), head=dict(sha=head))):
                    self.assertEqual(gate.personal_author(1, view), expected)
            self.assertIsNone(gate.personal_author(1, dict(view, closingIssuesReferences=[ref, ref])))

    def test_shared_writer_needs_accepted_maintainer_authorization_for_this_head(self):
        sha = "a" * 40
        ref = dict(repository=dict(owner=dict(login="o"), name="r"), number=4)
        view = dict(headRefOid=sha, closingIssuesReferences=[ref])
        consent = dict(accept, id=3, body="/sheriff authorize 1 " + sha)

        def responder(*notes, head=sha, role="maintain", user=11):
            task = dict(issue, comments=[plan, accept, *notes])
            pr = dict(user=dict(type="User", id=22), head=dict(sha=head))
            access = dict(user=dict(id=user), role_name=role)
            with patch.dict(os.environ, {"GH_REPO": "o/r"}), patch.object(gate.planner, "read_issue", return_value=task), \
                    patch.object(gate, "gh_json", side_effect=[pr, access]) as api:
                owner = gate.personal_author(1, view)
                if owner:
                    api.assert_called_with(["api", "repos/{owner}/{repo}/collaborators/alice/permission"])
                return owner

        for role in ("maintain", "admin"):
            self.assertEqual(responder(consent, role=role), 11)
        for invalid in [dict(consent, edited=True), dict(consent, user_id=22), dict(consent, id=1),
                        dict(consent, body="/sheriff authorize 2 " + sha), dict(consent, body="/sheriff authorize 1 " + "b" * 40)]:
            self.assertIsNone(responder(invalid))
        self.assertIsNone(responder(consent, head="b" * 40))
        self.assertIsNone(responder(consent, role="write"))
        self.assertIsNone(responder(consent, user=22))
        self.assertIsNone(responder(consent, dict(accept, id=4, author="sam", user_id=33)))


class AutoMerge(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(cfg, autoMergeDocs=True, ci=["Tests"])
        self.job = dict(job, autoMergeDocs=True, path="/tree", base="head", pr=5)
        self.item = dict(item, verify="Release only", priority="P2")
        self.pr = dict(number=5, headRefOid="head", baseRefOid="base", state="OPEN",
                       mergeStateStatus="CLEAN", reviewDecision="")
        self.green = dict(gate="success", ci=True, reviewed=True, requested=False, unresolved=False, failures=[], comments=[])
        self.info = dict(allow_auto_merge=True, allow_squash_merge=True)

    def test_requires_freshness_pinned_checks_conversations_and_no_bypass(self):
        group = dict(strict_required_status_checks_policy=True, required_status_checks=[
            dict(context=name, integration_id=app) for name, app in [("Tests", 15368), ("Review", 42), ("Merge gate", 42)]])
        rules = [dict(type="required_status_checks", ruleset_id=7, parameters=group),
                 dict(type="pull_request", ruleset_id=7, parameters=dict(required_review_thread_resolution=True))]
        detail = dict(enforcement="active", current_user_can_bypass="never")
        def verify():
            with patch.object(w.work, "api", side_effect=[rules, detail]), patch.object(w.work, "variable", return_value="42"):
                return w.merge_protection(self.cfg, self.info)
        self.assertEqual(verify(), ["Tests"])
        with patch.dict(self.cfg, autoMergeDocs=False, autoUpdate=True), patch.dict(self.info, allow_auto_merge=False):
            self.assertEqual(verify(), ["Tests"])
        with patch.dict(self.cfg, autoMergeDocs=False, autoMergeCode=["backend/"]):
            self.assertEqual(verify(), ["Tests"])
            with patch.dict(self.info, allow_squash_merge=False), self.assertRaises(w.Error):
                verify()
            with patch.object(w.work, "variable", return_value="bundle"), self.assertRaises(w.Error):
                w.merge_protection(self.cfg, self.info)
        for target, key, new in [(self.info, "allow_auto_merge", False), (detail, "current_user_can_bypass", "always"),
                (group, "strict_required_status_checks_policy", False), (group["required_status_checks"][1], "integration_id", 7),
                (rules[1]["parameters"], "required_review_thread_resolution", False), (group, "required_status_checks", [])]:
            with patch.dict(target, {key: new}), self.assertRaises(w.Error):
                verify()

    def test_full_diff_is_regular_markdown_only(self):
        def allowed(extra="", base="base"):
            with patch.object(w, "git", side_effect=[base, ":100644 100644 a b M\tdocs/guide.md" + extra]):
                return w.ordinary_docs(self.cfg, self.job, self.item, self.pr)
        self.assertTrue(allowed("\n:000000 100644 a b A\tREADME.md"))
        self.assertFalse(allowed(base="earlier"))
        for path in ["a.ts", "docs/run.ts", "docs/AGENTS.md", "docs/sub/Claude.md", "docs/.private/file.md", ".github/X.md"]:
            self.assertFalse(allowed("\n:100644 100644 a b M\t" + path))
        for action in ["100644 000000 a b D", "000000 120000 a b A", "100644 100755 a b M"]:
            self.assertFalse(allowed("\n:" + action + "\tdocs/regular.md"))
        for target, key, new in [(self.cfg, "autoMergeDocs", False), (self.job, "autoMergeDocs", False),
                (self.job, "smart", True), (self.item, "verify", "Live check"), (self.item, "priority", "P1"),
                (self.item, "author_id", 22), (self.item, "asked", True), (self.pr, "mergeStateStatus", "BLOCKED")]:
            with patch.dict(target, {key: new}):
                self.assertFalse(allowed())

    def test_rechecks_ownership_review_and_protection_before_native_merge(self):
        with patch.object(w, "merge_protection", return_value=["Tests"]), patch.object(w, "pull", return_value=self.pr), \
                patch.object(w, "controls", return_value=(self.item, issue, self.pr)) as live, \
                patch.object(w, "feedback", return_value=self.green), patch.object(w, "ordinary_docs", return_value=True), patch.object(w, "code_ahead", return_value=None), \
                patch.object(gate, "gh") as merge, patch.object(w.work, "api", return_value=dict(merged=True, head=dict(sha="head"))):
            for key, value in [("gate", "pending"), ("ci", False), ("reviewed", False), ("requested", True), ("unresolved", True)]:
                with patch.dict(self.green, {key: value}), self.assertRaises(w.Error):
                    w.merge(self.cfg, self.job, self.info)
            for state in ("BEHIND", "DIRTY"):
                with patch.dict(self.pr, mergeStateStatus=state), self.assertRaises(w.Error):
                    w.merge(self.cfg, self.job, self.info)
            live.side_effect = w.Error("lost acceptance")
            with self.assertRaises(w.Error):
                w.merge(self.cfg, self.job, self.info)
            live.side_effect = None
            merge.assert_not_called()
            self.assertEqual(w.merge(self.cfg, self.job, self.info)["reason"], "MERGED")
            merge.assert_called_once_with(["pr", "merge", "5", "--repo", "o/r", "--auto", "--squash", "--match-head-commit", "head"])
            self.pr["state"] = "MERGED"
            self.assertEqual(w.merge(self.cfg, self.job, self.info)["reason"], "MERGED")
            merge.assert_called_once()

    def test_intervening_change_does_not_leave_our_merge_armed(self):
        with patch.object(w, "merge_protection", return_value=["Tests"]), patch.object(w, "inspect", return_value=dict(action="merge")), \
                patch.object(gate, "gh") as merge, patch.object(w.work, "api") as read:
            for owner, calls in [(11, 2), (22, 1)]:
                read.return_value = dict(merged=False, auto_merge=dict(enabled_by=dict(id=owner)))
                with self.assertRaises(w.Error):
                    w.merge(self.cfg, self.job, self.info)
                self.assertEqual(merge.call_count, calls)
                if owner == 11:
                    self.assertEqual(merge.call_args.args[0][-1], "--disable-auto")
                merge.reset_mock()

    def test_review_must_match_the_actual_base_and_plan_and_all_ci_must_pass(self):
        threads = {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}
        review = dict(name="Review", app=dict(slug="judge"), conclusion="success")
        test = dict(name="Tests", app=dict(slug="github-actions"), conclusion="success")
        with patch.object(w.work, "REPO", "o/r"), patch.object(gate, "gh_pages", return_value=[]), patch.object(w.work, "gql", return_value=threads), \
                patch.object(w.work, "api", return_value=dict(total_count=2, check_runs=[review, test])):
            for base, pid, valid in [("old", 1, False), ("base", 2, False), ("base", 1, True)]:
                review["external_id"] = w.plan.review_key(base, 1, pid)
                state = w.feedback(self.cfg, self.job, self.pr)
                self.assertEqual(state["reviewed"], valid)
                self.assertTrue(state["ci"])
            self.assertFalse(w.feedback(dict(self.cfg, ci=["Tests", "Lint"]), self.job, self.pr)["ci"])
            for stage in ("first", "final", "reuse"):
                review["output"] = dict(title="Sheriff review: clean (" + stage + ", model)")
                self.assertEqual(w.feedback(self.cfg, self.job, self.pr)["final"], stage == "final")


    def test_docs_yield_to_code_for_three_waits_even_when_merge_is_rechecked(self):
        code = dict(self.pr, number=7, files=[dict(path="app.ts")], isDraft=False, autoMergeRequest=None,
                    statusCheckRollup=[])
        with patch.object(gate, "gh_json", return_value=[code]) as read:
            self.assertEqual(w.code_ahead(self.cfg, self.job), 7)
            for change in (dict(files=[dict(path="docs/notes.md")]), dict(isDraft=True), dict(number=5),
                           dict(reviewDecision="CHANGES_REQUESTED"), dict(mergeStateStatus="BLOCKED"),
                           dict(mergeStateStatus="DIRTY", autoMergeRequest={"enabledAt": "now"})):
                with patch.dict(code, change):
                    self.assertIsNone(w.code_ahead(self.cfg, self.job))
            for change in (dict(autoMergeRequest={"enabledAt": "now"}),
                           dict(statusCheckRollup=[dict(name="Review", conclusion="SUCCESS")])):
                with patch.dict(code, mergeStateStatus="BLOCKED", **change):
                    self.assertEqual(w.code_ahead(self.cfg, dict(self.job, docsWaits=2)), 7)
            read.reset_mock()
            self.assertIsNone(w.code_ahead(self.cfg, dict(self.job, docsWaits=3)))
            read.assert_not_called()
        with patch.object(w, "merge_protection", return_value=["Tests"]), patch.object(gate, "gh") as merge, \
                patch.object(w, "inspect", return_value=dict(action="wait", ahead=7)):
            self.assertEqual(w.merge(self.cfg, self.job, self.info)["ahead"], 7)
            merge.assert_not_called()

    def test_code_permission_scoped_to_job_and_live_install_or_named_worker_pr(self):
        paths = ["backend/", "package.json"]
        self.cfg.update(autoMergeCode=paths)
        self.job.update(autoMergeCode=["backend/"])
        self.assertEqual(w.code_paths(self.cfg, self.job), ["backend/"])
        for changed in [dict(autoMergeCode=[]), dict(autoMergeCode=["unrelated/"])]:
            self.assertFalse(w.code_paths(self.cfg, dict(self.job, **changed)))
        del self.job["autoMergeCode"]
        self.assertFalse(w.code_paths(self.cfg, self.job))
        self.cfg.update(includeOpenCode=[5])
        self.assertEqual(w.code_paths(self.cfg, self.job), paths)
        self.assertFalse(w.code_paths(self.cfg, dict(self.job, pr=6)))
        self.assertFalse(w.code_paths(dict(self.cfg, autoMergeCode=[]), self.job))

    def test_live_check_code_requires_an_ordinary_full_diff_and_final_review(self):
        paths = ["backend/", "package.json"]
        self.cfg.update(autoMergeDocs=False, autoMergeCode=paths)
        self.job.update(autoMergeCode=paths)
        self.item.update(priority="P1", verify="Live check")
        self.green.update(final=True, override=False)
        self.pr.update(mergeable="MERGEABLE")
        def eligible(extra="", base="base", status="", file="backend/src/api.ts"):
            with patch.object(w, "git", side_effect=[base, status, ":100644 100644 a b M\0" + file + "\0" + extra]):
                return w.ordinary_code(self.cfg, self.job, self.item, self.pr, self.green)
        self.assertTrue(eligible(":000000 100644 a b A\0backend/test/x.ts\0:100644 100644 a b M\0package.json\0"))
        self.assertFalse(eligible(base="old"))
        self.assertFalse(eligible(status=" M backend/api.ts"))
        self.assertFalse(eligible(file="backend/README.md"))
        for path in ("package.json ", "backend2/x.ts", "package.json/x", "backend/AGENTS.md", "backend/sub/claude.MD",
                     ".github/workflows/test.yml", "backend/.secrets", "backend/CODEOWNERS", "backend/.gitmodules"):
            self.assertFalse(eligible(":100644 100644 a b M\0" + path + "\0"), path)
        for meta in ("100644 000000 a b D", "000000 120000 a b A", "100644 100755 a b M", "160000 160000 a b M"):
            self.assertFalse(eligible(":" + meta + "\0backend/x\0"))
        for target, key, new in [(self.cfg, "autoMergeCode", []), (self.job, "smart", True), (self.item, "asked", True),
                                 (self.item, "priority", "P0"), (self.item, "author_id", 22), (self.item, "verify", "Awaits event"),
                                 (self.green, "override", True), (self.green, "final", False), (self.pr, "mergeStateStatus", "BLOCKED"),
                                 (self.pr, "reviewDecision", "REVIEW_REQUIRED"), (self.pr, "mergeable", "UNKNOWN")]:
            with patch.dict(target, {key: new}):
                self.assertFalse(eligible(), key)

    def test_code_merge_checks_live_protection_and_never_arms_or_retries(self):
        self.cfg.update(autoMergeDocs=False, autoMergeCode=["backend/"], includeOpenCode=[5])
        self.item.update(priority="P1", verify="Live check")
        self.pr.update(mergeable="MERGEABLE")
        self.green.update(final=True, override=False)
        checks = [dict(name=n, state="SUCCESS") for n in ("Tests", "Review", "Merge gate")]
        ref = dict(object=dict(sha="base"))
        with patch.object(w, "merge_protection", return_value=["Tests"]) as rules, \
                patch.object(w, "pull", return_value=self.pr), patch.object(w, "controls", return_value=(self.item, issue, self.pr)) as live, \
                patch.object(w, "feedback", return_value=self.green), patch.object(w, "git", side_effect=lambda _, op, *a:
                    {"status": "", "merge-base": "base", "diff": ":100644 100644 a b M\0backend/server.ts\0"}[op]), \
                patch.object(gate, "gh_json", return_value=checks) as required, patch.object(w.work, "api") as api:
            for field, value in (("ci", False), ("reviewed", False), ("final", False), ("gate", "pending"),
                                 ("override", True), ("unresolved", True), ("requested", True)):
                with patch.dict(self.green, {field: value}), self.assertRaises(w.Error):
                    w.merge(self.cfg, self.job, self.info)
            rules.return_value = ["Other"]
            with self.assertRaises(w.Error):
                w.merge(self.cfg, self.job, self.info)
            rules.return_value = ["Tests"]
            live.side_effect = w.Error("lost acceptance")
            with self.assertRaises(w.Error):
                w.merge(self.cfg, self.job, self.info)
            live.side_effect = None
            for subset in (checks[:-1], checks + [dict(name="Extra", state="SKIPPED")], []):
                required.return_value = subset
                with self.assertRaises(w.Error):
                    w.merge(self.cfg, self.job, self.info)
            api.assert_not_called()
            required.return_value = checks
            api.return_value = dict(object=dict(sha="new"))
            self.assertEqual(w.merge(self.cfg, self.job, self.info), {"action":"wait"})
            api.assert_called_once_with(["repos/o/r/git/ref/heads/trunk"])
            for result in (w.Error("head changed"), dict(merged=False), dict(merged=True, sha="a"*40)):
                api.reset_mock()
                api.side_effect = [ref, result]
                if isinstance(result, dict) and result["merged"]:
                    self.assertEqual(w.merge(self.cfg, self.job, self.info), dict(action="stop", reason="MERGED", commit="a"*40))
                else:
                    with self.assertRaises(w.Error):
                        w.merge(self.cfg, self.job, self.info)
                self.assertEqual(api.call_count, 2)
                api.assert_called_with(["repos/o/r/pulls/5/merge", "-X", "PUT", "-f", "sha=head", "-f", "merge_method=squash"])

    def test_earlier_included_worker_has_bounded_priority(self):
        self.cfg.update(autoMergeCode=["src/"], includeOpenCode=[4,5])
        earlier = dict(number=4, isDraft=False, mergeStateStatus="CLEAN", mergeable="MERGEABLE", reviewDecision="")
        with patch.object(gate, "gh_json", return_value=[earlier]):
            self.assertEqual(w.batch_ahead(self.cfg, self.job), 4)
            self.assertIsNone(w.batch_ahead(self.cfg, dict(self.job, docsWaits=3)))
            self.assertIsNone(w.batch_ahead(self.cfg, dict(self.job, pr=7)))
            for change in (dict(mergeable="CONFLICTING"), dict(isDraft=True), dict(reviewDecision="CHANGES_REQUESTED")):
                with patch.dict(earlier, change):
                    self.assertIsNone(w.batch_ahead(self.cfg, self.job))

    def test_sibling_update_delays_spending_another_review_only_on_same_base(self):
        self.cfg.update(autoMergeCode=["src/"], autoUpdate=True)
        self.job.update(autoUpdate=True)
        self.pr.update(mergeStateStatus="BEHIND", mergeable="MERGEABLE")
        with tempfile.TemporaryDirectory() as home, patch.object(w, "HERE", Path(home)), \
                patch.object(w, "pull", return_value=self.pr), patch.object(w, "controls", return_value=(self.item, issue, self.pr)), \
                patch.object(w, "feedback", return_value=self.green), patch.object(w.work, "api", return_value={"object":{"sha":"live"}}):
            for target, seconds, expected in (("live", 60, "wait"), ("old", 60, "update"), ("live", -1, "update")):
                w.write(Path(home) / "last-update.json", json.dumps(dict(pr=4, base=target, until=w.time.time()+seconds)))
                self.assertEqual(w.inspect(self.cfg, self.job)["action"], expected)

    def test_behind_branch_updates_before_repair_only_for_required_actions_ci(self):
        self.cfg.update(autoUpdate=True)
        self.job.update(autoUpdate=True)
        self.pr.update(mergeStateStatus="BEHIND", mergeable="MERGEABLE")
        failed = dict(name="Tests", app=dict(slug="github-actions"), conclusion="failure", html_url="ci")
        checks = dict(total_count=1, check_runs=[failed])
        threads = {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}}
        task = dict(issue, body="Task")
        with patch.object(w, "pull", return_value=self.pr), patch.object(w, "controls", return_value=(self.item, task, self.pr)), \
                patch.object(gate, "gh_pages", return_value=[]), patch.object(w.work, "gql", return_value=threads), \
                patch.object(w.work, "api", side_effect=lambda args: checks if "check-runs" in args[0] else {"object": {"sha": "live"}}), \
                patch.object(w.work, "REPO", "o/r"), patch.object(w, "route"):
            self.assertEqual(w.inspect(self.cfg, self.job), dict(action="update", target="live"))
            for obj, change in [(self.cfg, dict(autoUpdate=False)), (self.job, dict(autoUpdate=False)),
                                (self.pr, dict(mergeStateStatus="BLOCKED")), (failed, dict(name="Other")),
                                (failed, dict(app=dict(slug="other"))),
                                (checks, dict(total_count=2, check_runs=[failed, dict(failed, name="Other")]))]:
                with patch.dict(obj, change):
                    state = w.inspect(self.cfg, self.job)
                    self.assertEqual(state["action"], "code")
                    self.assertTrue(state["evidence"]["failures"])
            with patch.dict(self.pr, reviewDecision="CHANGES_REQUESTED"):
                self.assertEqual(w.inspect(self.cfg, self.job)["action"], "help")
            with patch.dict(self.job, updates=2):
                self.assertEqual(w.inspect(self.cfg, self.job)["action"], "help")
            review = dict(name="Review", app=dict(slug="judge"), conclusion="failure",
                          external_id=w.plan.review_key("old", 1, 1))
            verdict = dict(user=dict(login="judge[bot]"), body="<!-- sheriff-review sha=head verdict=blocked -->")
            with patch.dict(checks, total_count=2, check_runs=[failed, review]), \
                    patch.object(gate, "gh_pages", side_effect=[[verdict], [], [], []]):
                self.assertEqual(w.inspect(self.cfg, self.job)["action"], "code")

    def test_update_needs_both_consents_and_a_clean_review_state(self):
        self.cfg.update(autoUpdate=True, autoMergeDocs=False)
        self.job.update(autoUpdate=True)
        self.pr.update(mergeStateStatus="BEHIND", mergeable="MERGEABLE")
        with patch.object(w, "pull", return_value=self.pr), patch.object(w, "controls", return_value=(self.item, issue, self.pr)), \
                patch.object(w, "feedback", return_value=self.green), patch.object(w.work, "api", return_value={"object":{"sha":"live"}}) as api:
            for obj, change in [(self.cfg, dict(autoUpdate=False)), (self.job, dict(autoUpdate=False)),
                    (self.job, dict(updates=2)), (self.pr, dict(mergeStateStatus="DIRTY")),
                    (self.pr, dict(mergeable="CONFLICTING")), (self.pr, dict(reviewDecision="CHANGES_REQUESTED")),
                    (self.green, dict(requested=True)), (self.green, dict(unresolved=True))]:
                with patch.dict(obj, change):
                    self.assertEqual(w.inspect(self.cfg, self.job)["action"], "help")
            with patch.dict(self.pr, mergeable="UNKNOWN"):
                self.assertEqual(w.inspect(self.cfg, self.job)["action"], "wait")
            api.assert_not_called()
            for count in (0, 1):
                self.assertEqual(w.inspect(self.cfg, dict(self.job, updates=count)), dict(action="update", target="live"))
            api.assert_called_with(["repos/o/r/git/ref/heads/trunk"])

    def test_update_revalidates_eligibility_and_makes_one_conditional_write(self):
        self.cfg.update(autoUpdate=True)
        self.job.update(autoUpdate=True)
        with patch.object(w, "merge_protection", return_value=["Tests"]), patch.object(w, "check_path", return_value="/tree"), \
                patch.object(w, "inspect", return_value=dict(action="update", target="target")) as inspect, \
                patch.object(w, "git", return_value="") as git, patch.object(w.work, "api") as api, \
                patch.object(w.time, "sleep"), patch.object(w, "remote_head", return_value="head"):
            for state in [dict(action="help"), dict(action="update", target="different")]:
                inspect.return_value = state
                self.assertEqual(w.refresh(self.cfg, self.job, self.info, "target")["action"], "help")
            inspect.return_value = dict(action="update", target="target")
            git.return_value = " M file"
            with self.assertRaises(w.Error):
                w.refresh(self.cfg, self.job, self.info, "target")
            git.return_value = ""
            api.assert_not_called()
            with self.assertRaisesRegex(w.Error, "pending"):
                w.refresh(self.cfg, self.job, self.info, "target")
            api.assert_called_once_with(["repos/o/r/pulls/5/update-branch", "-X", "PUT", "-f", "expected_head_sha=head"])

    def test_fast_forward_only_to_expected_merge(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".worktrees" / "ABC"
            path.mkdir(parents=True)
            def git(*args):
                return w.git(path, "-c", "user.name=Test", "-c", "user.email=t@example.org", *args)
            git("init", "-b", "trunk")
            git("commit", "--allow-empty", "-m", "initial")
            git("switch", "-c", "ai/ABC")
            (path / "app").write_text("code")
            git("add", "app")
            git("commit", "-m", "change")
            old = git("rev-parse", "HEAD")
            git("switch", "trunk")
            (path / "guide").write_text("guide")
            git("add", "guide")
            git("commit", "-m", "advance")
            target = git("rev-parse", "HEAD")
            git("switch", "ai/ABC")
            def merge(tree):
                return git("commit-tree", tree, "-p", old, "-p", target, "-m", "merge")
            correct = merge(git("merge-tree", "--write-tree", old, target))
            wrong = merge(old + "^{tree}")
            self.cfg.update(root=root, autoUpdate=True)
            self.job.update(path=str(path), autoUpdate=True, base=old, updates=1)
            with patch.object(w, "merge_protection", return_value=["Tests"]), patch.object(w, "pull"), \
                    patch.object(w, "inspect", return_value=dict(action="update", target=target)), \
                    patch.object(w, "remote", return_value=str(path)), patch.object(w.work, "api"), \
                    patch.object(w.time, "sleep"), patch.object(w, "remote_head", side_effect=[target, wrong, correct]):
                for error in ("parents", "contents"):
                    with self.assertRaisesRegex(w.Error, error):
                        w.refresh(self.cfg, self.job, self.info, target)
                    self.assertEqual(git("rev-parse", "HEAD"), old)
                outcome = w.refresh(self.cfg, self.job, self.info, target)
                self.assertEqual(outcome, dict(action="published", job=dict(self.job, base=correct, updates=2)))
                self.assertEqual(git("rev-parse", "HEAD"), correct)
                self.assertEqual((path / "guide").read_text(), "guide")


class Workspace(unittest.TestCase):
    def test_repair_can_report_the_whole_pr_but_must_cover_every_edit(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".worktrees" / "ABC"
            path.mkdir(parents=True)
            def git(*args):
                return w.git(path, "-c", "user.name=Test", "-c", "user.email=t@example.org", *args)
            git("init", "-b", "ai/ABC")
            (path / "unrelated").write_text("base")
            git("add", "unrelated")
            git("commit", "-m", "base")
            git("update-ref", "refs/remotes/origin/trunk", "HEAD")
            files = ["app", "guide", "helper", "tests"]
            for name in files:
                (path / name).write_text(name)
            git("add", "--", *files)
            git("commit", "-m", "first round")
            settings = dict(cfg, root=root, check=["true"])
            active = dict(job, path=str(path), base=git("rev-parse", "HEAD"), pr=5)
            for name in ("app", "tests"):
                (path / name).write_text("repaired")
            # Resuming the same step after the original strict check staged the edits.
            with self.assertRaisesRegex(w.Error, "file list"):
                w.test(settings, dict(active, pr=None), files)
            result = w.test(settings, active, files)
            self.assertEqual(git("diff", "--cached", "--name-only").splitlines(), ["app", "tests"])
            self.assertEqual(result["tree"], git("write-tree"))
            for reported in (files + ["unrelated"], ["app", "guide", "helper"]):
                with self.assertRaisesRegex(w.Error, "file list"):
                    w.test(settings, active, reported)
            for name in ("unrelated", "new"):
                (path / name).write_text("not reported")
                with self.assertRaisesRegex(w.Error, "file list"):
                    w.test(settings, active, files)
                git("restore", "unrelated")
            (path / "new").unlink()
            git("mv", "unrelated", "renamed")
            with self.assertRaisesRegex(w.Error, "file list"):
                w.test(settings, active, files + ["renamed"])

    def test_only_the_tested_tree_can_ship(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".worktrees" / "ABC"
            path.mkdir(parents=True)
            w.git(path, "init", "-b", "ai/ABC")
            w.git(path, "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "--allow-empty", "-m", "base")
            active = dict(job, path=str(path), base=w.git(path, "rev-parse", "HEAD"))
            settings = dict(cfg, root=root, check=["python3", "-c", "import os; assert 'GH_TOKEN' not in os.environ"])
            (path / "new").write_text("ok")
            with patch.dict(os.environ, {"GH_TOKEN": "fixture"}):
                result = w.test(settings, active, ["new"])
            self.assertEqual(w.git(path, "write-tree"), result["tree"])
            (path / "new").write_text("untested")
            with patch.object(w, "controls", return_value=(item, issue, None)), self.assertRaises(w.Error):
                w.publish(settings, active, {}, {}, result["tree"])

    def test_worker_title_uses_only_known_issue_types(self):
        for kind, prefix in (("Bug", "fix"), ("Feature", "feat"), ("Task", "chore"), ("Custom", "chore"), (None, "chore")):
            row = dict(title="x" * 170, type=kind)
            self.assertEqual(w.pr_title(job, row), prefix + ": " + "x" * 150 + " (ABC)")

    def test_pr_reports_real_checks_and_links_only_the_task(self):
        evidence = "Checked docs/sheriff.md against the released CLI with gh sheriff workers install --help."
        body = w.pr_body(job, {"report": evidence})
        self.assertIn(evidence, body)
        self.assertTrue(body.endswith("Closes #4"))
        for bad in ("", "Closes #42", "fixes owner/repo#123", "/sheriff review", "cc @other",
                    "Resolves https://example.org/o/r/issues/9", "<!-- sheriff-ack -->",
                    "http://localhost.example.org", "http://localhost:80@other", "http://localhost:80/path",
                    "http://localhost:80?token=omit", "http://127.0.0.1:8000 #4"):
            with self.assertRaises(w.Error):
                w.pr_body(job, {"report": bad})

    def test_local_test_origins_are_plain_text(self):
        body = w.pr_body(job, {"report": 'Error "http://localhost:4173 is already used". Tried `BASE_URL=http://127.0.0.1:4174`.'})
        self.assertIn('Error "http[:]//localhost:4173 is already used". Tried `BASE_URL=http[:]//127.0.0.1:4174`.', body)
        self.assertNotIn("://", body)

    def test_only_one_incidental_reference_in_prose_can_be_rendered(self):
        prose = "Verified rollback through the existing #314 checks with no duplicate records."
        for report in (prose, "Compared with issue #314.", "Reused the tests from #314"):
            self.assertEqual(w.pr_body(job, {"report": report}), report.replace("#314", "No. 314")
                             + "\n\nThe configured local project checks passed on the submitted tree.\n\nCloses #4")
        for bad in ("Closes #314", "Fix #314", "fIXeD #314", "Resolves: #314", "Closed issue #314.",
                    "Resolve\n#314", "owner/repo#314", "owner/repo #314", "#314", "See #4", "See #0314",
                    "See #314a", "See #314.5", "See #314/1", "See #314 and #315", "See [#314](path)",
                    "http://127.0.0.1:8000 #314", "See #314 https://example.org", "See #314 @alice",
                    "See #314 /sheriff plan", "See #314 <!-- hidden -->", "See #314 " + "x" * 2991,
                    "See #314 " + "x" * 3000):
            with self.subTest(bad=bad[:35]), self.assertRaises(w.Error) as caught:
                w.pr_body(job, {"report": bad})
            self.assertNotIn(bad, str(caught.exception))

    def test_publication_waits_for_the_exact_head_and_closing_link(self):
        ref = dict(repository=dict(owner=dict(login="o"), name="r"), number=4)
        pr = dict(number=5, state="OPEN", headRefOid="new", author={"login": "alice"}, baseRefName="trunk",
                  headRefName="ai/ABC", isCrossRepository=False, isDraft=False, title="Example (ABC)",
                  closingIssuesReferences=[ref])
        for stale in ([], [dict(pr, closingIssuesReferences=[])], [dict(pr, headRefOid="old")]):
            with patch.object(gate, "gh_json", side_effect=[stale, [pr]]) as read, patch.object(w.time, "sleep"):
                self.assertEqual(w.pull(cfg, job, expected="new"), pr)
                self.assertEqual(read.call_count, 2)
        with patch.object(gate, "gh_json", return_value=[dict(pr, headRefOid="other")]) as read, \
                patch.object(w.time, "sleep"), self.assertRaises(w.Error):
            w.pull(cfg, job, expected="new")
        self.assertEqual(read.call_count, 4)
        with patch.object(gate, "gh_json", return_value=[dict(pr, author={"login": "bob"})]) as read, self.assertRaises(w.Error):
            w.pull(cfg, job, expected="new")
        read.assert_called_once()

    def test_recover_after_push_and_pr_creation_without_duplicate_writes(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".worktrees" / "ABC"
            path.mkdir(parents=True)
            w.git(path, "init", "-b", "ai/ABC")
            w.git(path, "config", "user.name", "Test")
            w.git(path, "config", "user.email", "t@example.org")
            w.git(path, "commit", "--allow-empty", "-m", "base")
            remote = str(Path(root) / "github.git")
            w.git(path, "init", "--bare", remote)
            active = dict(job, path=str(path), base=w.git(path, "rev-parse", "HEAD"))
            settings = dict(cfg, root=root, check=["true"])
            (path / "new").write_text("ok")
            tree = w.test(settings, active, ["new"])["tree"]
            pr = []
            saved = dict(report="Verified rollback through the existing #314 checks with no duplicate records.",
                         answers=[{"revision": "draft-review", "answer": "Do not post this."}])
            row = dict(item, title="Test", type="Bug", claimed_by=w.holder(settings, active))
            def create(command):
                head = w.remote_head(settings, active)
                self.assertEqual(head, w.git(path, "rev-parse", "HEAD"))
                self.assertEqual(command[command.index("--title") + 1], "fix: Test (ABC)")
                self.assertEqual(command[command.index("--body") + 1], saved["report"].replace("#314", "No. 314")
                                 + "\n\nThe configured local project checks passed on the submitted tree.\n\nCloses #4")
                self.assertEqual(w.git(path, "rev-parse", "HEAD^{tree}"), tree)
                self.assertEqual(w.git(path, "log", "-1", "--format=%s"), "fix: Test (ABC)")
                pr.append(dict(number=5, url="url", headRefOid=head, state="OPEN"))
                raise gate.GateError("connection dropped after create")
            def attempt():
                return w.publish(settings, active, saved, {}, tree)
            with patch.object(w, "remote", return_value=remote), patch.object(w.work, "lookup", return_value=row) as lookup, \
                    patch.object(w, "read_issue", return_value=issue), \
                    patch.object(w.work, "schema", return_value={"missing": []}), patch.object(w.work, "claim") as claim, \
                    patch.object(w.work, "pull_requests", return_value=({}, None)), patch.object(w, "pull", side_effect=lambda *a, **k: next(iter(pr), None)), \
                    patch.object(gate, "gh", side_effect=create) as post:
                for change in (dict(asked=True), dict(claimed_by="another"), dict(needs_decision=True)):
                    with patch.dict(row, change), self.assertRaises(w.Error):
                        attempt()
                self.assertEqual(w.git(path, "rev-parse", "HEAD"), active["base"])
                # The push succeeded but a hold arrived before PR creation.
                lookup.side_effect = [row, row, dict(row, asked=True)]
                with self.assertRaisesRegex(w.Error, "decision"):
                    attempt()
                lookup.side_effect = None
                head = w.git(path, "rev-parse", "HEAD")
                self.assertEqual(w.remote_head(settings, active), head)
                post.assert_not_called()
                with patch.object(w, "remote_head", return_value="other"), self.assertRaisesRegex(w.Error, "remote head"):
                    attempt()
                (path / "new").write_text("changed after testing")
                with self.assertRaisesRegex(w.Error, "untested"):
                    attempt()
                (path / "new").write_text("ok")
                with self.assertRaises(gate.GateError):
                    attempt()
                self.assertEqual(attempt()["pr"], 5)
                self.assertIn("#314", saved["report"])
                self.assertEqual(w.git(path, "rev-list", "--count", "HEAD"), "2")
                self.assertEqual(claim.call_count, 1)
                post.assert_called_once()
                pr[0]["state"] = "CLOSED"
                with self.assertRaises(w.Error):
                    attempt()

    def test_a_real_answer_must_come_from_the_owner(self):
        row = dict(item, asked=True)
        question = dict(accept, id=3, body="Which way? " + w.question_tag(job))
        for change in ({"bot": True}, {"user_id": 22}, {"edited": True}, {"body": "/sheriff accept"}, {}):
            reply = dict(dict(accept, id=4, body="Go ahead."), **change)
            data = dict(issue, body="task", comments=[plan, accept, question, reply])
            with patch.object(w, "controls", return_value=(row, data, None)), patch.object(w, "route"):
                self.assertEqual(w.inspect(cfg, dict(job, base="base"))["action"], "wait" if change else "code")

    def test_matching_outstanding_question_is_not_posted_twice(self):
        question = dict(accept, id=3, body="Which way? " + w.question_tag(job))
        data = dict(issue, comments=[plan, accept, question])
        with patch.object(w, "controls", return_value=(dict(item, asked=True), data, None)), patch.object(w.work, "ask") as send:
            w.ask(cfg, job, "Which way?")
            send.assert_not_called()

    def test_only_the_deliberate_recipient_is_mentioned_even_on_replay(self):
        data, row = dict(issue, comments=[plan, accept]), dict(item)
        messages = []
        def mutate(query, variables):
            if query == w.work.ADD_LABEL:
                row["asked"] = True
            elif query == w.work.COMMENT_MUTATION:
                messages.append(variables["body"])
                data["comments"].append(dict(accept, id=3, body=messages[-1]))
            else:
                self.fail("unexpected mutation")
        with patch.object(w, "controls", return_value=(row, data, None)), patch.object(w.work, "label_id", return_value="label"), \
                patch.object(w.work, "gql", side_effect=mutate), patch.object(w.work, "api") as assign:
            for _ in range(3):
                w.ask(cfg, job, "Should @bob or @org/team check? <!-- marker -->")
            assign.assert_called_once()
            self.assertEqual(assign.call_args.args[0][-1], "assignees[]=alice")
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0].startswith("@alice Should @ bob or @ org/team check? &lt;!-- marker -->"))
        self.assertIn(w.question_tag(job), messages[0])

    def test_disabled_provider_stops_before_claim(self):
        with patch.object(Path, "exists", return_value=True), patch.object(Path, "read_text", return_value='{"providerInstances":{}}'), \
                patch.object(w.work, "personal_claim") as claim, self.assertRaises(w.Error):
            w.prepare(dict(cfg, normal=w.profile(w.DEFAULT)), job)
        claim.assert_not_called()

    def test_install_help_is_exposed(self):
        result = subprocess.check_output([str(ROOT / "gh-sheriff"), "workers", "install", "--help"], text=True)
        for option in ("--dry-run", "--observe", "--accept-own", "--check", "--only", "--slots", "--auto-update", "--auto-merge-code", "--include-open-code"):
            self.assertIn(option, result)


if __name__ == "__main__":
    unittest.main()
