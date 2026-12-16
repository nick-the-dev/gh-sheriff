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


class Workspace(unittest.TestCase):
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

    def test_pr_reports_real_checks_and_links_only_the_task(self):
        evidence = "Checked the released CLI with gh sheriff workers install --help."
        body = w.pr_body(job, {"report": evidence})
        self.assertIn(evidence, body)
        self.assertTrue(body.endswith("Closes #4"))
        for bad in ("", "Closes #42", "fixes owner/repo#123", "/sheriff review", "cc @other",
                    "Resolves https://example.org/o/r/issues/9", "<!-- sheriff-ack -->"):
            with self.assertRaises(w.Error):
                w.pr_body(job, {"report": bad})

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
            def create(command):
                head = w.remote_head(settings, active)
                self.assertEqual(head, w.git(path, "rev-parse", "HEAD"))
                pr.append(dict(number=5, url="url", headRefOid=head, state="OPEN"))
                raise gate.GateError("connection dropped after create")
            def attempt():
                return w.publish(settings, active, {"answers": [], "report": "Tested the example."}, {}, tree)
            with patch.object(w, "remote", return_value=remote), patch.object(w, "fresh", return_value=(dict(item, title="ABC: Test"), issue)), \
                    patch.object(w.work, "schema", return_value={"missing": []}), patch.object(w.work, "claim") as claim, \
                    patch.object(w.work, "pull_requests", return_value=({}, None)), patch.object(w, "pull", side_effect=lambda *a, **k: next(iter(pr), None)), \
                    patch.object(gate, "gh", side_effect=create) as post:
                with self.assertRaises(gate.GateError):
                    attempt()
                self.assertEqual(attempt()["pr"], 5)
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

    def test_disabled_provider_stops_before_claim(self):
        with patch.object(Path, "exists", return_value=True), patch.object(Path, "read_text", return_value='{"providerInstances":{}}'), \
                patch.object(w.work, "personal_claim") as claim, self.assertRaises(w.Error):
            w.prepare(dict(cfg, normal=w.profile(w.DEFAULT)), job)
        claim.assert_not_called()

    def test_install_help_is_exposed(self):
        result = subprocess.check_output([str(ROOT / "gh-sheriff"), "workers", "install", "--help"], text=True)
        for option in ("--dry-run", "--observe", "--accept-own", "--check", "--only", "--slots"):
            self.assertIn(option, result)


if __name__ == "__main__":
    unittest.main()
