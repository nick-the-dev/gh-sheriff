#!/usr/bin/env python3
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("review", ROOT / "scripts/review.py")
review = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(review)
HEAD, BASE = "a" * 40, "c" * 40
CHEAP, SMART = ("opencode", "opencode-go/deepseek-v4.1-flash"), ("claude", "claude-opus-5-5")
USAGE = {"input": 10, "cache_read": 0, "cache_write": 0, "output": 5, "reasoning": 0, "cost_usd": 0.0}


BASE_PLAN = "<!-- sheriff-plan v={v} base=" + BASE + "{tail} -->\n**Sheriff plan v{v}**\n## Problem\nx"


def issue_with_plan(version, number=12, ids=100):
    nodes = []
    for v in range(1, version + 1):
        tail = " superseded-by=" + str(v + 1) if v < version else ""
        nodes.append({"databaseId": ids + v, "body": BASE_PLAN.format(v=v, tail=tail), "createdAt": "2026-11-22T10:00:00Z",
                      "lastEditedAt": None, "author": {"login": "gate", "__typename": "Bot"}, "editor": None})
    return {"data": {"repository": {"issue": {"number": number, "title": "LOGIN-FIX: fix login", "body": "b", "state": "OPEN",
            "author": {"login": "boss", "__typename": "User"}, "issueType": None, "labels": {"nodes": []},
            "comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}}}}}


def closing_view(number=12):
    return {"title": "x (LOGIN-FIX)", "closingIssuesReferences": [{"number": number, "repository": {"name": "r", "owner": {"login": "o"}}}]}


WITH_PLAN = dict(view=closing_view(), issue=issue_with_plan(1))


def runner(answers):
    calls = []

    def run(spec, prompt, workdir):
        calls.append(spec)
        return {"provider": spec[0], "model": spec[1], "text": answers[spec], "usage": USAGE}
    return run, calls


def counts(first=0, final=0, unlocks=0):
    return {"first": first, "final": final, "unlocks": unlocks, "edited": False}


class StagedReviewTests(unittest.TestCase):
    def test_empty_first_pass_needs_a_real_final_verdict_even_for_docs(self):
        for docs in (True, False):
            empty = review.reviewers.EmptyResult("OpenCode", "length", 2, USAGE)
            final = {"text": "real finding\nVERDICT: BLOCKED", "provider": SMART[0], "model": SMART[1], "usage": USAGE}
            run = mock.Mock(side_effect=[empty, final])
            record = review.review_run(7, HEAD, BASE, ".", "prompt", CHEAP, SMART, 3, 3, counts(), docs, runner=run)
            self.assertEqual([c.args[0] for c in run.call_args_list], [CHEAP, SMART])
            self.assertEqual((record["stage"], record["verdict"]), ("final", "blocked"))
            self.assertIn("real finding", record["body"])
            self.assertIn("finish=length", review.comment(record))
            self.assertEqual(record["usage"][0]["usage"]["input"], 10)
            self.assertEqual([item["stage"] for item in record["usage"]], ["first", "final"])

    def test_empty_answer_never_grants_an_extra_round(self):
        run = mock.Mock(side_effect=review.reviewers.EmptyResult("Claude Code", "stop", 1, USAGE))
        record = review.review_run(7, HEAD, BASE, ".", "prompt", CHEAP, SMART, 3, 3, counts(final=3), False, runner=run)
        self.assertEqual((record["stage"], record["verdict"], run.call_count), ("budget", "blocked", 1))
        self.assertIn("finish=stop", record["body"])

    def test_errors_identify_the_failed_pass_and_cannot_pass_review(self):
        error = review.reviewers.ReviewerError("claude exit 1, HTTP 403 permission_error")
        clean = {"text": "VERDICT: CLEAN", "provider": CHEAP[0], "model": CHEAP[1], "usage": USAGE}
        for stage, responses in (("first", [error]), ("final", [clean, error])):
            run = mock.Mock(side_effect=responses)
            with self.assertRaisesRegex(review.ReviewError, stage + " review failed: .*HTTP 403 permission_error"):
                review.review_run(7, HEAD, BASE, ".", "prompt", CHEAP, SMART, 3, 3, counts(), False, runner=run)
            self.assertEqual(run.call_count, len(responses))

    def go(self, answers, history, docs=False, first=CHEAP):
        run, calls = runner(answers)
        record = review.review_run(7, HEAD, BASE, ".", "prompt", first, SMART, 3, 3, history, docs, runner=run)
        return record, calls

    def test_a_blocked_cheap_pass_is_final_and_opus_does_not_run(self):
        record, calls = self.go({CHEAP: "1. BLOCKING x\nVERDICT: BLOCKED"}, counts())
        self.assertEqual((record["stage"], record["verdict"], calls), ("first", "blocked", [CHEAP]))

    def test_a_clean_cheap_pass_on_code_goes_to_opus(self):
        record, calls = self.go({CHEAP: "fine\nVERDICT: CLEAN", SMART: "1. BLOCKING y\nVERDICT: BLOCKED"}, counts())
        self.assertEqual((record["stage"], record["model"], record["verdict"], calls), ("final", "claude-opus-5-5", "blocked", [CHEAP, SMART]))
        self.assertEqual([item["stage"] for item in record["usage"]], ["first", "final"])

    def test_a_docs_only_change_never_reaches_opus_while_cheap_rounds_remain(self):
        record, calls = self.go({CHEAP: "ok\nVERDICT: CLEAN"}, counts(), docs=True)
        self.assertEqual((record["stage"], record["verdict"], calls), ("first", "clean", [CHEAP]))

    def test_after_three_cheap_rounds_only_opus_reviews(self):
        record, calls = self.go({SMART: "ok\nVERDICT: CLEAN"}, counts(first=3))
        self.assertEqual((record["stage"], calls), ("final", [SMART]))

    def test_after_three_opus_reviews_a_person_decides(self):
        record, calls = self.go({}, counts(first=3, final=3))
        self.assertEqual((record["stage"], record["verdict"], calls), ("budget", "blocked", []))
        self.assertIn("/sheriff review", record["body"])

    def test_a_persons_unlock_allows_one_more_opus_review(self):
        record, calls = self.go({SMART: "ok\nVERDICT: CLEAN"}, counts(first=3, final=3, unlocks=1))
        self.assertEqual((record["stage"], record["verdict"], calls), ("final", "clean", [SMART]))

    def test_without_a_cheap_reviewer_opus_reviews_every_head(self):
        record, calls = self.go({SMART: "ok\nVERDICT: CLEAN"}, counts(), first=None)
        self.assertEqual(calls, [SMART])

    def test_a_reviewer_without_a_verdict_line_posts_nothing(self):
        with self.assertRaises(review.ReviewError):
            self.go({CHEAP: "looks fine"}, counts())


PATCH = "e" * 40


def marker(stage, verdict="blocked", sha=HEAD, base=BASE, patch=PATCH):
    return "x\n<!-- sheriff-review sha=" + sha + " base=" + base + " patch=" + patch + " stage=" + stage + " model=m verdict=" + verdict + " -->"


def start(plan, sha=HEAD, base=BASE):
    return "Sheriff review started.\n\n<!-- sheriff-start sha=" + sha + " base=" + base + " plan=" + plan + " -->"


def gate(body, edited=None, editor=None):
    return {"author": {"login": "gate"}, "body": body, "lastEditedAt": edited, "editor": editor and {"login": editor}}


def said(login, body="/sheriff review", edited=False):
    return {"user": {"login": login}, "body": body, "created_at": "2026-11-22T00:00:00Z",
            "updated_at": "2026-11-22T00:05:00Z" if edited else "2026-11-22T00:00:00Z"}


class PersonalRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name)
        self.receipts = root / "42"
        self.receipts.mkdir()
        self.binding = dict(repository="42", issue=9, payer=17, acceptance=33)
        self.out = root / "verdict.json"
        self.prefix = f"review-7-{HEAD}-{BASE}-101-"
        self.empty = review.reviewers.EmptyResult("OpenCode", "length", 3, dict(USAGE))
        self.final = dict(provider=SMART[0], model=SMART[1], text="OK\nVERDICT: CLEAN", usage=dict(USAGE))
        self.recheck = mock.Mock(return_value=(self.binding, {}))

    def invoke(self, provider, **fields):
        history = dict(counts(), account=self.binding, app="gate", branch="main", **fields)
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY_ID": "42", "SHERIFF_PERSONAL": "on"}), \
                mock.patch.object(review.accounts, "STATE", self.receipts.parent), \
                mock.patch.object(review.accounts, "credential", return_value="fixture"), \
                mock.patch.object(review, "review_account", self.recheck), \
                mock.patch.object(review.reviewers, "run", provider), \
                mock.patch.object(review, "run", return_value="M\tcode.py"), mock.patch("sys.stderr"), mock.patch("builtins.print"):
            result = review.main(["run", "--pr", "7", "--head", HEAD, "--base", BASE, "--plan-version", "1",
                                  "--plan-id", "101", "--workdir", ".", "--checkout", "pr", "--first-pass", ":".join(CHEAP),
                                  "--prompt", str(ROOT / "prompts/review.md"), "--out", str(self.out), "--counts", json.dumps(history)])
        self.assertEqual(result, 0)
        return json.loads(self.out.read_text())

    def test_empty_pass_keeps_its_receipt_and_payer_and_a_duplicate_spends_nothing(self):
        provider = mock.Mock(side_effect=[self.empty, self.final])
        record = self.invoke(provider)
        self.assertEqual((record["stage"], record["verdict"]), ("final", "clean"))
        self.assertEqual([u["usage"]["payer_id"] for u in record["usage"]], [17, 17])
        self.assertEqual(self.recheck.call_count, 4)
        self.assertEqual([c.args[0] for c in provider.call_args_list], [CHEAP, SMART])
        before = {p.name: p.read_bytes() for p in self.receipts.iterdir()}
        self.assertIn(self.prefix + "first", before)
        self.assertIn(self.prefix + "final", before)
        duplicate = self.invoke(provider)
        self.assertEqual((duplicate["stage"], duplicate["calls"], provider.call_count), ("failed", "none", 2))
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.receipts.iterdir()})

    def test_handoff_stops_final_and_recovery_only_uses_the_final_receipt(self):
        self.recheck.side_effect = [(self.binding, {}), (self.binding, {}), (dict(self.binding, payer=23), {})]
        provider = mock.Mock(side_effect=[self.empty, self.final])
        record = self.invoke(provider)
        self.assertEqual((record["stage"], record["calls"], record["resume"]), ("failed", "first", "final"))
        self.assertEqual(provider.call_count, 1)
        first = (self.receipts / (self.prefix + "first")).read_bytes()
        self.recheck.side_effect = None
        record = self.invoke(provider, resume_final=True)
        self.assertEqual((record["stage"], record["verdict"]), ("final", "clean"))
        self.assertEqual([c.args[0] for c in provider.call_args_list], [CHEAP, SMART])
        self.assertEqual(first, (self.receipts / (self.prefix + "first")).read_bytes())


class HistoryTests(unittest.TestCase):
    def test_only_calls_are_counted_and_recovery_matches_the_entire_reservation(self):
        held = ["<!-- sheriff-run id=99 attempt=1 plan=1.101 acceptance=17 -->", start("first").splitlines()[-1]]
        record = dict(pr=7, head=HEAD, base=BASE, plan=1, plan_id=101)
        with mock.patch.dict(os.environ, {"GH_REPO": "o/r", "GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "1"}):
            def failure(calls, stage):
                failed = review.FailedReview(record, stage, "stopped", calls)
                return gate(review.failure_comment(failed.record, held), "2026-12-01", "gate")
            empty = failure(["first"], "final")
            duplicate = failure([], "first")
            both = failure(["first", "final"], "final")
        self.assertEqual(self.history([both]), counts(first=1, final=1))
        target = (HEAD, BASE, "1.101", "17")
        self.assertEqual(self.history([empty, duplicate], target=target), dict(counts(first=1), resume_final=True))
        for index, value in enumerate(("b" * 40, "d" * 40, "1.102", "18")):
            changed = target[:index] + (value,) + target[index+1:]
            self.assertEqual(self.history([empty, duplicate], target=changed), counts(first=1))
        self.assertTrue(self.history([dict(empty, editor={"login": "someone"})], target=target)["edited"])

    def test_budget_stop_keeps_the_first_pass_for_a_later_authorized_final(self):
        run = mock.Mock(side_effect=review.reviewers.EmptyResult("OpenCode", "length", 2, USAGE))
        record = review.review_run(7, HEAD, BASE, ".", "p", CHEAP, SMART, 3, 3, counts(final=3), False, run)
        held = "<!-- sheriff-run id=99 attempt=1 plan=0.0 acceptance=0 -->"
        used = self.history([gate(review.comment(record, held))], target=(HEAD, BASE, "0.0", "0"))
        self.assertEqual(used, dict(counts(first=1), resume_final=True))

    def test_two_pass_verdict_charges_both_rounds(self):
        run, _ = runner({CHEAP: "fine\nVERDICT: CLEAN", SMART: "ok\nVERDICT: CLEAN"})
        record = review.review_run(7, HEAD, BASE, ".", "prompt", CHEAP, SMART, 3, 3, counts(), False, runner=run)
        self.assertEqual(self.history([gate(review.comment(record))]), counts(first=1, final=1))

    def test_only_a_standalone_command_unlocks_a_round(self):
        for body in ("Example\n/sheriff review\nmore", "Example\n/sheriff review"):
            self.assertEqual(self.history([], [said("boss", body)], roles={"boss": "maintain"})["unlocks"], 0)

    def history(self, reviews, comments=(), roles=None, listed=(), target=None):
        def fake(args):
            if args[:2] == ["api", "graphql"]:
                return {"data": {"repository": {"pullRequest": {"author": {"login": "author"},
                        "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": reviews}}}}}
            if "/permission" in args[-1]:
                return {"role_name": (roles or {}).get(args[-1].split("/collaborators/")[1].split("/")[0], "write")}
            return [list(comments)]
        with mock.patch.object(review, "gh_json", side_effect=fake), mock.patch.dict(os.environ, {"GH_REPO": "o/r"}):
            return review.history(7, "gate", listed, target)

    def test_rounds_come_only_from_the_gate_apps_reviews(self):
        counts = self.history([{"author": {"login": "gate"}, "body": marker("first"), "lastEditedAt": None},
                               {"author": {"login": "gate"}, "body": marker("final", "clean"), "lastEditedAt": None},
                               {"author": {"login": "worker"}, "body": marker("final", "clean"), "lastEditedAt": None}])
        self.assertEqual((counts["first"], counts["final"], counts["edited"]), (1, 1, False))

    def test_a_marker_quoted_inside_the_review_text_is_not_counted(self):
        quoted = "Finding: the description hides " + marker("first").strip() + "\nmore text\n" + marker("final")
        counts = self.history([{"author": {"login": "gate"}, "body": quoted, "lastEditedAt": None},
                               {"author": {"login": "gate"}, "body": marker("first") + "\ntrailing text", "lastEditedAt": None}])
        self.assertEqual((counts["first"], counts["final"]), (0, 1))

    def test_an_edited_gate_review_counts_as_a_final_round_and_blocks(self):
        counts = self.history([{"author": {"login": "gate"}, "body": marker("first", "clean"), "lastEditedAt": "2026-11-22T00:00:00Z"}])
        self.assertEqual((counts["final"], counts["edited"]), (1, True))

    def test_only_maintainers_or_listed_logins_other_than_the_author_unlock(self):
        comments = [said("author"), said("writer"), said("boss"), said("agent[bot]"), said("friend")]
        counts = self.history([], comments, roles={"boss": "maintain", "author": "admin"}, listed=("friend",))
        self.assertEqual(counts["unlocks"], 2)

    def test_an_edited_unlock_comment_never_counts(self):
        comments = [said("boss", edited=True), said("friend", "thanks", edited=False), said("friend", "/sheriff review", edited=True),
                    {"user": {"login": "boss"}, "body": "/sheriff review"}]
        counts = self.history([], comments, roles={"boss": "maintain"}, listed=("friend",))
        self.assertEqual(counts["unlocks"], 0)

    def test_a_reservation_that_never_finished_counts_its_planned_stage(self):
        counts = self.history([gate(start("first")), gate(start("final")), gate(start("first") + "\ntrailing text")])
        self.assertEqual((counts["first"], counts["final"], counts["edited"]), (1, 1, False))

    def test_the_apps_own_update_of_a_reservation_is_not_an_edit(self):
        for editor in ("gate", "gate[bot]"):
            with self.subTest(editor=editor):
                counts = self.history([gate(marker("first", "clean"), "2026-11-22T00:00:00Z", editor)])
                self.assertEqual((counts["first"], counts["final"], counts["edited"]), (1, 0, False))

    def test_an_edit_by_anyone_else_fails_closed(self):
        for editor in ("writer", "gate-impostor", None):
            with self.subTest(editor=editor):
                counts = self.history([gate(start("first"), "2026-11-22T00:00:00Z", editor)])
                self.assertEqual((counts["first"], counts["final"], counts["edited"]), (0, 1, True))

    def test_docs_only_is_strict(self):
        self.assertTrue(review.docs_only("M\tREADME.md\nA\tdocs/guide.mdx\n"))
        for changes in ("M\tdocs/package.json", "M\trequirements.txt", "M\tAGENTS.md", "A\t.sheriff/review.md",
                        "D\tsrc/auth.md", "M\t.github/notes.md", "", "M\tREADME.md\nM\tsrc/app.py"):
            with self.subTest(changes=changes):
                self.assertFalse(review.docs_only(changes))


class EditedTests(unittest.TestCase):
    def test_an_edited_review_blocks_until_a_maintainer_unlocks(self):
        run, calls = runner({})
        counts = {"first": 0, "final": 1, "unlocks": 0, "edited": True}
        record = review.review_run(7, HEAD, BASE, ".", "p", CHEAP, SMART, 3, 3, counts, False, runner=run)
        self.assertEqual((record["stage"], record["verdict"], calls), ("budget", "blocked", []))

    def test_the_review_text_cannot_carry_a_marker(self):
        text = review.comment({"head": HEAD, "base": BASE, "stage": "first", "model": "m", "verdict": "blocked",
                               "body": "quoted <!-- sheriff-review sha=" + HEAD + " base=" + BASE + " stage=final model=x verdict=clean -->"})
        self.assertEqual(text.count("<!--"), 1)
        self.assertTrue(text.startswith(review.planner.ICON + "**Sheriff review**"))
        self.assertTrue(text.rstrip().splitlines()[-1].startswith("<!-- sheriff-review"))

    def test_the_round_counts_from_the_reservation_must_be_well_formed(self):
        self.assertEqual(review.round_counts('{"first":1,"final":0,"unlocks":0,"edited":false}')["first"], 1)
        for text in ("", "[]", '{"first":"1","final":0,"unlocks":0}', '{"first":1}'):
            with self.subTest(text=text), self.assertRaises(review.ReviewError):
                review.round_counts(text)

    def test_the_verdict_and_stage_reach_the_next_job_but_never_the_log(self):
        path = os.path.join(tempfile.mkdtemp(), "out")
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": path}), mock.patch("builtins.print") as printed:
            review.output(verdict="clean", stage="final", pr=7, head=HEAD)
        self.assertEqual(json.loads(printed.call_args[0][0]), {"pr": 7, "head": HEAD})
        self.assertIn("verdict=clean\nstage=final\n", pathlib.Path(path).read_text())


def recorder():
    calls = []

    def run(args, cwd=None):
        calls.append(list(args))
        for arg in args:
            if arg.startswith("body=@"):
                calls[-1].append(pathlib.Path(arg[6:]).read_text())
            elif args[args.index(arg) - 1] == "--input":
                calls[-1].append(json.loads(pathlib.Path(arg).read_text()))
        return ""
    return run, calls


class ReserveTests(unittest.TestCase):
    def reserve(self, view=None, checks=(), reviews=(), comments=(), login="gate[bot]", extra=(), issue=None, workflow=None):
        view = dict({"state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": HEAD}, **(view or {}))
        gh, outs = [], []
        run, writes = recorder()

        def fake(args):
            gh.append(args)
            if args[:2] == ["pr", "view"]:
                return view
            if args[:2] == ["api", "graphql"] and "issue(number:" in " ".join(args):
                return issue
            if args[:2] == ["api", "graphql"]:
                return {"data": {"repository": {"pullRequest": {"author": {"login": "author"},
                        "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": list(reviews)}}}}}
            if args[-1].endswith("per_page=100") and "/issues?" in args[-1]:
                return [[]]
            if "/compare/main..." + HEAD in args[1]:
                return {"merge_base_commit": {"sha": BASE}}
            if "/check-runs" in args[1]:
                return {"check_runs": list(checks)}
            if "/actions/runs/" in args[1]:
                self.assertEqual(args[1], "repos/{owner}/{repo}/actions/runs/99")
                if isinstance(workflow, Exception):
                    raise workflow
                return workflow
            if "/permission" in args[-1]:
                return {"role_name": "maintain" if "/boss/" in args[-1] else "write"}
            if args[-1].endswith("/comments"):
                return [list(comments)]
            return {"id": 55}
        argv = ["reserve", "--pr", "7", "--default-branch", "main", "--first-pass", "opencode:opencode-go/deepseek-v4.1-flash"] + list(extra)
        with mock.patch.object(review, "gh_json", side_effect=fake), mock.patch.object(review, "run", side_effect=run), \
             mock.patch.object(review, "output", side_effect=lambda **values: outs.append(values)), \
             mock.patch.dict(os.environ, {"GH_REPO": "o/r", "GH_ACTOR_LOGIN": login}), mock.patch("sys.stderr"):
            code = review.main(argv)
        return code, outs, gh, writes

    def reservations(self, gh):
        return [args for args in gh if args[:3] == ["api", "-X", "POST"]]

    def test_closed_draft_and_other_branch_pull_requests_are_not_reserved(self):
        for view, why in (({"state": "CLOSED"}, "not open"), ({"state": "MERGED"}, "not open"), ({"isDraft": True}, "draft"),
                          ({"baseRefName": "feature"}, "not into the default branch")):
            with self.subTest(view=view):
                code, outs, gh, writes = self.reserve(view)
                self.assertEqual((code, outs[-1]["skip"], outs[-1]["review_id"]), (0, why, ""))
                self.assertEqual((self.reservations(gh), writes), ([], []))

    def test_a_head_the_app_already_judged_against_this_base_is_not_reserved_again(self):
        done = {"app": {"slug": "gate"}, "status": "completed", "external_id": BASE}
        code, outs, gh, writes = self.reserve(checks=[done])
        self.assertEqual((outs[-1]["skip"], outs[-1]["head"], outs[-1]["base"]), ("already reviewed at this head and base", HEAD, BASE))
        self.assertEqual((self.reservations(gh), writes), ([], []))
        self.assertFalse(any(args[:2] == ["api", "graphql"] for args in gh))
        for other in (dict(done, app={"slug": "other"}), dict(done, external_id="d" * 40), dict(done, status="in_progress")):
            with self.subTest(other=other):
                self.assertEqual(self.reserve(checks=[other])[1][-1]["skip"], "")

    def test_a_budget_stop_at_this_head_does_not_block_a_review_a_maintainer_allowed(self):
        stop = {"app": {"slug": "gate"}, "status": "completed", "external_id": BASE,
                "output": {"title": "Sheriff review: blocked (budget, none)", "text": json.dumps({"sheriff_usage": 1, "stage": "budget"})}}
        used = [gate(marker("first")) for _ in range(3)] + [gate(marker("final")) for _ in range(3)]
        code, outs, gh, writes = self.reserve(checks=[stop], reviews=used, comments=[said("boss")])
        self.assertEqual((outs[-1]["skip"], writes, len(self.reservations(gh))), ("", [], 1))
        code, outs, gh, writes = self.reserve(checks=[stop], reviews=used)
        self.assertEqual((outs[-1]["skip"], writes, self.reservations(gh)), ("review budget used at this head", [], []))
        legacy = dict(stop, output={"title": "Sheriff review: blocked (budget, none)"})
        self.assertEqual(self.reserve(checks=[legacy], reviews=used, comments=[said("boss")])[1][-1]["skip"], "")
        real = dict(stop, output={"title": "Sheriff review: blocked (final, claude-opus-5-5)", "text": json.dumps({"stage": "final"})})
        self.assertEqual(self.reserve(checks=[real], reviews=used, comments=[said("boss")])[1][-1]["skip"], "already reviewed at this head and base")

    def test_a_used_budget_is_published_at_once_and_no_reviewer_runs(self):
        used = [gate(marker("first")) for _ in range(3)] + [gate(marker("final")) for _ in range(3)]
        with mock.patch.object(review.reviewers, "run", side_effect=AssertionError("a reviewer ran")):
            code, outs, gh, writes = self.reserve(reviews=used)
        self.assertEqual((code, outs[-1]["skip"], outs[-1]["review_id"]), (0, "decided", ""))
        self.assertEqual(self.reservations(gh), [])
        self.assertEqual([args[4] for args in writes], ["repos/{owner}/{repo}/pulls/7/reviews", "repos/{owner}/{repo}/check-runs"])
        self.assertIn("commit_id=" + HEAD, writes[0])
        self.assertIn("stage=budget", writes[0][-1].splitlines()[-1])
        self.assertEqual((writes[1][-1]["conclusion"], writes[1][-1]["head_sha"], writes[1][-1]["external_id"]), ("failure", HEAD, BASE))

    def test_an_edited_review_is_published_at_once_unless_a_maintainer_unlocked(self):
        edited = [gate(marker("first", "clean"), "2026-11-22T00:00:00Z", "writer")]
        code, outs, gh, writes = self.reserve(reviews=edited)
        self.assertEqual((outs[-1]["skip"], len(writes)), ("decided", 2))
        self.assertIn("was edited", writes[0][-1])
        code, outs, gh, writes = self.reserve(reviews=edited, comments=[said("boss")])
        self.assertEqual((outs[-1]["skip"], writes, len(self.reservations(gh))), ("", [], 1))
        self.assertEqual(json.loads(outs[-1]["counts"]), {"first": 0, "final": 1, "unlocks": 1, "edited": False})

    def test_an_unlock_before_a_later_edit_does_not_clear_it(self):
        edited = [gate(marker("final"), "2026-11-22T00:01:00Z", "writer")]
        _, outs, _, writes = self.reserve(reviews=edited, comments=[said("boss")])
        self.assertEqual(outs[-1]["skip"], "decided")
        self.assertIn("was edited", writes[0][-1])

    def test_a_round_is_reserved_on_the_head_before_any_model_runs(self):
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": ""}):
            code, outs, gh, writes = self.reserve(reviews=[gate(marker("first"))])
        self.assertEqual(writes, [])
        (post,) = self.reservations(gh)
        self.assertEqual(post[3], "repos/{owner}/{repo}/pulls/7/reviews")
        self.assertIn("event=COMMENT", post)
        self.assertIn("commit_id=" + HEAD, post)
        body = next(arg for arg in post if arg.startswith("body="))
        self.assertEqual(body.splitlines()[-1], "<!-- sheriff-start sha=" + HEAD + " base=" + BASE + " plan=first -->")
        self.assertTrue(body.startswith("body=Sheriff review reserved at head `" + HEAD[:12] + "`\n"))
        self.assertNotIn("cheap first pass", body)
        self.assertEqual(outs[-1], {"skip": "", "head": HEAD, "base": BASE, "review_id": "55",
                                    "counts": '{"first":1,"final":0,"unlocks":0,"edited":false}',
                                    "plan_issue": 0, "plan_version": 0, "plan_id": 0, "app": "gate"})

    def test_the_reservation_links_the_workflow_run_when_the_environment_names_it(self):
        env = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "99"}
        with mock.patch.dict(os.environ, env):
            code, outs, gh, writes = self.reserve(reviews=[gate(marker("first"))])
        (post,) = self.reservations(gh)
        body = next(arg for arg in post if arg.startswith("body="))
        self.assertEqual(body.splitlines()[0], "body=Sheriff review reserved at head `" + HEAD[:12] + "` ([workflow run](https://github.com/o/r/actions/runs/99))")
        self.assertEqual(body.splitlines()[-1], "<!-- sheriff-start sha=" + HEAD + " base=" + BASE + " plan=first -->")

    def test_the_plan_names_the_final_reviewer_when_no_cheap_pass_will_run(self):
        for reviews, extra in (([gate(marker("first")) for _ in range(3)], ()), ([], ("--first-pass", ""))):
            with self.subTest(extra=extra):
                code, outs, gh, writes = self.reserve(reviews=reviews, extra=extra)
                body = next(arg for arg in self.reservations(gh)[0] if arg.startswith("body="))
                self.assertTrue(body.endswith(" plan=final -->"))

    def test_personal_review_reservation_interface_for_credential_controllers(self):
        env = {"GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "o/r",
               "GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "2"}
        account = ({"payer": 7, "acceptance": 17}, {"author_id": 7, "author": "sam-dev"})
        stopped = gate("<!-- sheriff-run id=98 attempt=1 plan=1.101 acceptance=17 -->\n"
                       f"<!-- sheriff-failed sha={HEAD} base={BASE} calls=first resume=final -->")
        for stage, reviews in (("first", []), ("final", [stopped])):
            with self.subTest(stage=stage), mock.patch.dict(os.environ, env), \
                    mock.patch.object(review.accounts, "enabled", return_value=True), \
                    mock.patch.object(review, "review_account", return_value=account):
                _, _, gh, _ = self.reserve(reviews=reviews, extra=("--plan", "on"), **WITH_PLAN)
                post, = self.reservations(gh)
                lines = next(arg for arg in post if arg.startswith("body=")).splitlines()
                self.assertIn("([workflow run](https://github.com/o/r/actions/runs/99)). AI usage goes to `@sam-dev`.", lines[0])
                self.assertEqual(lines[-2:], ["<!-- sheriff-run id=99 attempt=2 plan=1.101 acceptance=17 -->",
                                              f"<!-- sheriff-start sha={HEAD} base={BASE} plan={stage} -->"])

    def reservation(self, **kwargs):
        with mock.patch.dict(os.environ, {"GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "1"}):
            post, = self.reservations(self.reserve(**kwargs)[2])
            return gate(post[-1].removeprefix("body="))

    def test_duplicate_trigger_cannot_cancel_the_last_cheap_round_or_advance_to_final(self):
        reviews = [gate(marker("first"))] * 2
        reviews.append(self.reservation(reviews=reviews, extra=("--plan", "on"), **WITH_PLAN))
        for status in ("queued", "pending", "waiting", "in_progress"):
            with self.subTest(status=status):
                code, outs, gh, writes = self.reserve(reviews=reviews, workflow={"status": status, "run_attempt": 1},
                                                     extra=("--plan", "on"), **WITH_PLAN)
                self.assertEqual((code, outs[-1]["skip"], outs[-1]["review_id"]), (0, "review already in progress", ""))
                self.assertEqual((self.reservations(gh), writes), ([], []))

    def test_an_interrupted_attempt_still_counts_but_allows_the_next_round(self):
        held = self.reservation()
        for run in (review.ReviewError("gh: Not Found (HTTP 404)"),
                    {"status": "completed", "conclusion": "cancelled", "run_attempt": 1},
                    {"status": "in_progress", "run_attempt": 2}):
            code, outs, gh, writes = self.reserve(reviews=[held], workflow=run)
            self.assertEqual((code, outs[-1]["skip"], len(self.reservations(gh))), (0, "", 1))
            self.assertEqual(json.loads(outs[-1]["counts"])["first"], 1)

    def test_other_heads_bases_plans_and_authors_do_not_hold_this_round(self):
        opts = dict(extra=("--plan", "on"), **WITH_PLAN)
        held = self.reservation(**opts)
        for other in (dict(held, body=held["body"].replace(HEAD, "d" * 40)),
                      dict(held, body=held["body"].replace(BASE, "d" * 40)),
                      dict(held, author={"login": "someone-else"}),
                      self.reservation(extra=("--plan", "on"), view=closing_view(), issue=issue_with_plan(1, ids=300))):
            code, outs, gh, writes = self.reserve(reviews=[other], **opts)
            self.assertEqual((code, outs[-1]["skip"], len(self.reservations(gh))), (0, "", 1))
            self.assertFalse(any("/actions/runs/" in args[1] for args in gh))

    def test_workflow_lookup_failure_does_not_displace_a_live_reviewer(self):
        held = self.reservation()
        code, outs, gh, writes = self.reserve(reviews=[held], workflow=review.ReviewError("HTTP 503"))
        self.assertEqual((code, self.reservations(gh), writes), (1, [], []))
        edited = dict(held, lastEditedAt="2026-11-22T00:01:00Z", editor={"login": "writer"})
        self.assertEqual(self.reserve(reviews=[edited])[1][-1]["skip"], "decided")

    def test_personal_review_only_holds_the_same_acceptance(self):
        binding = {"payer": 7, "acceptance": 199}
        with mock.patch.object(review.accounts, "enabled", return_value=True), \
                mock.patch.object(review, "review_account", return_value=(binding, {"comments": []})):
            held = self.reservation()
            self.assertIn("acceptance=199", held["body"])
            active = {"status": "in_progress", "run_attempt": 1}
            self.assertEqual(self.reserve(reviews=[held], workflow=active)[1][-1]["skip"], "review already in progress")
            binding.update(payer=8, acceptance=200)
            code, outs, gh, writes = self.reserve(reviews=[held], workflow=active)
            self.assertEqual((code, outs[-1]["skip"], len(self.reservations(gh))), (0, "", 1))
            self.assertEqual(json.loads(outs[-1]["counts"])["account"], binding)

    def test_without_the_apps_login_nothing_is_reserved(self):
        code, outs, gh, writes = self.reserve(login="")
        self.assertEqual((code, outs, gh, writes), (1, [], [], []))

    def test_a_malformed_head_or_merge_base_stops_the_reservation(self):
        code, outs, gh, writes = self.reserve(view={"headRefOid": "zz"})
        self.assertEqual((code, self.reservations(gh), writes), (1, [], []))

    def test_a_new_plan_version_allows_one_review_of_an_unchanged_head(self):
        with_plan = dict(WITH_PLAN, extra=("--plan", "on"))
        bare = {"app": {"slug": "gate"}, "status": "completed", "external_id": BASE}
        code, outs, gh, writes = self.reserve(checks=[bare], **with_plan)
        self.assertEqual((outs[-1]["skip"], outs[-1]["plan_issue"], outs[-1]["plan_version"], outs[-1]["plan_id"]), ("", 12, 1, 101))
        keyed = dict(bare, external_id=BASE + "/plan-1.101")
        self.assertEqual(self.reserve(checks=[keyed], **with_plan)[1][-1]["skip"], "already reviewed at this head and base")

    def test_a_review_against_another_issues_plan_at_the_same_version_allows_a_new_review(self):
        keyed = {"app": {"slug": "gate"}, "status": "completed", "external_id": BASE + "/plan-1.101"}
        code, outs, gh, writes = self.reserve(checks=[keyed], view=closing_view(15), issue=issue_with_plan(1, number=15, ids=200), extra=("--plan", "on"))
        self.assertEqual((outs[-1]["skip"], outs[-1]["plan_issue"], outs[-1]["plan_version"], outs[-1]["plan_id"]), ("", 15, 1, 201))
        self.assertEqual(len(self.reservations(gh)), 1)

    def test_a_deleted_and_rewritten_plan_at_the_same_version_allows_a_new_review(self):
        keyed = {"app": {"slug": "gate"}, "status": "completed", "external_id": BASE + "/plan-1.101"}
        code, outs, gh, writes = self.reserve(checks=[keyed], view=closing_view(), issue=issue_with_plan(1, ids=300), extra=("--plan", "on"))
        self.assertEqual((outs[-1]["skip"], outs[-1]["plan_issue"], outs[-1]["plan_version"], outs[-1]["plan_id"]), ("", 12, 1, 301))
        self.assertEqual(len(self.reservations(gh)), 1)

    def test_planning_asks_the_pull_request_for_its_closing_issues(self):
        code, outs, gh, writes = self.reserve(extra=("--plan", "on"), **WITH_PLAN)
        fields = next(args[args.index("--json") + 1] for args in gh if args[:2] == ["pr", "view"])
        self.assertIn("closingIssuesReferences", fields.split(","))
        self.assertIn("title", fields.split(","))

    def test_without_planning_no_issue_is_read(self):
        code, outs, gh, writes = self.reserve(reviews=[gate(marker("first"))])
        self.assertFalse(any("issue(number:" in " ".join(args) for args in gh))
        self.assertFalse(any("closingIssuesReferences" in " ".join(args) for args in gh))
        self.assertEqual((outs[-1]["plan_issue"], outs[-1]["plan_version"], outs[-1]["app"]), (0, 0, "gate"))

    def test_the_plan_switch_ignores_case_like_the_workflow_condition(self):
        code, outs, gh, writes = self.reserve(extra=("--plan", "ON"), **WITH_PLAN)
        self.assertEqual((code, outs[-1]["plan_issue"], outs[-1]["plan_version"]), (0, 12, 1))

    def test_plan_off_is_the_same_as_no_plan(self):
        for value in ("off", ""):
            with self.subTest(value=value):
                code, outs, gh, writes = self.reserve(extra=("--plan", value))
                self.assertEqual(code, 0)
                self.assertFalse(any("issue(number:" in " ".join(args) for args in gh))
                self.assertEqual((outs[-1]["plan_issue"], outs[-1]["plan_version"]), (0, 0))

    def test_a_budget_verdict_is_keyed_to_the_plan_version(self):
        used = [gate(marker("first")) for _ in range(3)] + [gate(marker("final")) for _ in range(3)]
        code, outs, gh, writes = self.reserve(reviews=used, extra=("--plan", "on"), **WITH_PLAN)
        self.assertEqual((outs[-1]["skip"], writes[-1][-1]["external_id"]), ("decided", BASE + "/plan-1.101"))
        done = {"app": {"slug": "gate"}, "status": "completed", "external_id": BASE + "/plan-1.101"}
        self.assertEqual(self.reserve(reviews=used, checks=[done], extra=("--plan", "on"), **WITH_PLAN)[1][-1]["skip"], "already reviewed at this head and base")

    def test_an_unreadable_plan_skips_the_review_with_the_reason(self):
        with mock.patch.object(review.planner, "read_issue", side_effect=review.planner.PlanError("bad")):
            code, outs, gh, writes = self.reserve(extra=("--plan", "on"), **WITH_PLAN)
        self.assertEqual((code, outs[-1]["skip"]), (0, "could not read the plan on #12"))
        with mock.patch.object(review.planner, "task_issue", side_effect=review.planner.PlanError("bad")):
            code, outs, gh, writes = self.reserve(view={"title": "x (LOGIN-FIX)", "closingIssuesReferences": []}, extra=("--plan", "on"), issue=issue_with_plan(1))
        self.assertEqual(outs[-1]["skip"], "could not read the plan on #7")

    def test_a_pull_request_without_a_task_issue_has_no_plan(self):
        code, outs, gh, writes = self.reserve(view={"title": "plain", "closingIssuesReferences": []}, extra=("--plan", "on"))
        self.assertEqual((outs[-1]["skip"], outs[-1]["plan_issue"], outs[-1]["plan_version"]), ("", 0, 0))


class PrepareTests(unittest.TestCase):
    def prepare(self, actual, merge_base, plan_issue=0, plan_version=0, issue=None, plan_id=0):
        out = pathlib.Path(tempfile.mkdtemp()) / "review"
        answers = {"rev-parse": actual + "\n", "merge-base": merge_base + "\n", "diff": "diff --git a/x b/x\n"}
        outs = []
        view = {"title": "t", "body": "b", "url": "u"}
        with mock.patch.object(review, "run", side_effect=lambda args, cwd=None: answers[args[1]]), \
             mock.patch.object(review, "gh_json", side_effect=lambda args: issue if args[:2] == ["api", "graphql"] else view) as gh, \
             mock.patch.dict(os.environ, {"GH_REPO": "o/r"}), \
             mock.patch.object(review, "output", side_effect=lambda **values: outs.append(values)):
            review.prepare(7, "pr", out, "main", HEAD, BASE, plan_issue, plan_version, "gate", plan_id)
        return outs[-1], out, gh

    def test_the_current_plan_is_given_to_the_reviewer(self):
        result, out, gh = self.prepare(HEAD, BASE, plan_issue=12, plan_version=1, issue=issue_with_plan(1), plan_id=101)
        self.assertEqual(result["skip"], "")
        self.assertTrue((out / "plan.md").read_text().startswith("<!-- sheriff-plan v=1 "))

    def test_a_plan_that_moved_since_the_reservation_is_not_reviewed(self):
        for issue in (issue_with_plan(2), issue_with_plan(1, ids=300)):
            with self.subTest(issue=issue["data"]["repository"]["issue"]["comments"]["nodes"][-1]["databaseId"]):
                result, out, gh = self.prepare(HEAD, BASE, plan_issue=12, plan_version=1, issue=issue, plan_id=101)
                self.assertEqual(result["skip"], "plan moved")
                self.assertFalse((out / "plan.md").exists())

    def test_without_a_plan_no_plan_file_is_written(self):
        result, out, gh = self.prepare(HEAD, BASE)
        self.assertFalse((out / "plan.md").exists())

    def test_a_head_or_merge_base_other_than_the_reserved_one_is_not_reviewed(self):
        for actual, merge_base in (("b" * 40, BASE), (HEAD, "d" * 40)):
            with self.subTest(actual=actual, merge_base=merge_base):
                result, out, gh = self.prepare(actual, merge_base)
                self.assertEqual(result["skip"], "head moved")
                self.assertFalse(out.exists())
                gh.assert_not_called()

    def test_the_reserved_head_is_prepared_for_the_reviewer(self):
        result, out, gh = self.prepare(HEAD, BASE)
        self.assertEqual((result["skip"], result["head"], result["base"]), ("", HEAD, BASE))
        data = json.loads((out / "pr.json").read_text())
        self.assertEqual((data["head"], data["base_sha"], data["base"], data["title"]), (HEAD, BASE, "main", "t"))
        self.assertTrue((out / "diff.patch").read_text().startswith("diff --git"))

    def test_unreadable_check_runs_do_not_stop_the_review(self):
        with mock.patch.object(review, "gh_json", side_effect=review.ReviewError("403")), mock.patch("builtins.print"):
            self.assertFalse(review.reviewed(HEAD, BASE, "gate"))


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name)
        self.rules, self.pr, self.out = root / "base", root / "pr", root / "review"
        review.run(["git", "init", "-b", "trunk", str(self.rules)])
        (self.rules / "calc.py").write_text("def add(a, b): return a + b\n")
        (self.rules / "c.txt").write_text("".join(f"row {i}\n" for i in range(1, 121)))
        self.base = self.commit(self.rules)
        review.run(["git", "clone", str(self.rules), str(self.pr)])
        (self.pr / "calc.py").write_text("def add(a, b): return a + b\ndef subtract(a, b): return a - b\n")
        self.head = self.commit(self.pr)

    def commit(self, path):
        review.run(["git", "add", "."], cwd=path)
        review.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.org", "commit", "-m", "fixture"], cwd=path)
        return review.run(["git", "rev-parse", "HEAD"], cwd=path).strip()

    def advance_default(self):
        # The rules checkout can advance even after the PR checkout fetched origin/trunk.
        (self.rules / "calc.py").write_text("def add(a, b): return a + b\ndef multiply(a, b): return a * b\n")
        (self.rules / "test_calc.py").write_text("from calc import add, multiply\nassert multiply(add(1, 1), 3) == 6\n")
        (self.rules / "AGENTS.md").write_text("Check arithmetic.\n")
        return self.commit(self.rules)

    def prepare(self):
        with mock.patch.object(review, "gh_json", return_value={}), mock.patch.object(review, "output") as output:
            review.prepare(7, self.pr, self.out, "trunk", self.head, self.base)
        output.assert_called_once_with(skip="", pr=7, head=self.head, base=self.base)
        return json.loads((self.out / "pr.json").read_text()), (self.out / "diff.patch").read_text()

    def test_default_only_additions_are_not_deletions_in_the_pr(self):
        rules_sha = self.advance_default()
        data, patch = self.prepare()
        self.assertIn("+def subtract", patch)
        self.assertNotIn("multiply", patch)
        self.assertNotIn("test_calc.py", patch)
        self.assertIn("multiply", (self.rules / "calc.py").read_text())
        self.assertNotIn("multiply", (self.pr / "calc.py").read_text())
        self.assertEqual((self.rules / "AGENTS.md").read_text(), "Check arithmetic.\n")
        self.assertEqual((data["base_sha"], data["head"], data["rules_sha"]), (self.base, self.head, rules_sha))
        self.assertFalse(data["rules_at_merge_base"])
        self.assertFalse(data["diff_truncated"])

    def test_actual_deletion_is_visible_even_with_new_rules(self):
        self.advance_default()
        (self.pr / "calc.py").write_text("def subtract(a, b): return a - b\n")
        self.head = self.commit(self.pr)
        _, patch = self.prepare()
        self.assertIn("-def add", patch)
        self.assertNotIn("multiply", patch)
        self.assertIn("add(1, 1)", (self.rules / "test_calc.py").read_text())
        self.assertFalse((self.pr / "test_calc.py").exists())

    def test_patch_positions_can_be_out_of_range_or_point_to_unrelated_lines(self):
        (self.pr / "a.txt").write_text("earlier file\n")
        (self.pr / "b.txt").write_text("first\nsecond\nwrong value\n")
        path = self.pr / "c.txt"
        path.write_text(path.read_text().replace("row 2\n", "").replace("row 100\n", "wrong total\n"))
        self.head = self.commit(self.pr)
        _, patch = self.prepare()
        lines = patch.splitlines()
        short = (self.pr / "b.txt").read_text().splitlines()
        self.assertEqual(short[2], "wrong value")
        self.assertGreater(lines.index("+wrong value") + 1, len(short))

        # A deletion in the first hunk moves old line 100 to head line 99.
        between = lines[lines.index("-row 2"):lines.index("-row 100")]
        self.assertTrue(any(line.startswith("@@ ") for line in between))
        head_lines = path.read_text().splitlines()
        self.assertEqual(head_lines[98], "wrong total")
        self.assertNotEqual(head_lines[lines.index("+wrong total")], "wrong total")

    def test_truncation_and_unchanged_rules_are_independent(self):
        with mock.patch.object(review, "DIFF_LIMIT", 24):
            data, patch = self.prepare()
        self.assertTrue(data["diff_truncated"])
        self.assertNotIn("subtract", patch)
        self.assertTrue(patch.endswith("\n[diff truncated by Sheriff]\n"))
        self.assertEqual(data["rules_sha"], self.base)
        self.assertTrue(data["rules_at_merge_base"])


class PostTests(unittest.TestCase):
    def test_provider_failure_replaces_progress_and_blocks_without_settling_a_verdict(self):
        held = {"user": {"login": "gate[bot]"}, "body": "<!-- sheriff-run id=99 attempt=1 plan=0.0 acceptance=0 -->\n"
                + self.START_BODY.splitlines()[-1]}
        error = review.reviewers.ReviewerError("OpenCode failed with HTTP 429 APIError")
        with self.assertRaises(review.FailedReview) as stopped:
            review.review_run(7, HEAD, BASE, ".", "prompt", CHEAP, SMART, 3, 3, counts(), False, mock.Mock(side_effect=error))
        record = stopped.exception.record
        path = self.write(record)
        run, calls = recorder()
        with mock.patch.dict(os.environ, {"GH_REPO": "o/r", "GH_ACTOR_LOGIN": "gate[bot]", "GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "1"}), \
                mock.patch.object(review, "gh_json", side_effect=[held, {"headRefOid": HEAD}, {"check_runs": []}]), \
                mock.patch.object(review, "run", side_effect=run), self.assertRaisesRegex(review.ReviewError, "without a verdict"):
            review.post(path, "main", "55")
        self.assertEqual([call[3] for call in calls], ["PUT", "POST"])
        message, check = calls[0][-1], calls[1][-1]
        self.assertIn("HTTP 429", message)
        self.assertIn("actions/runs/99", message)
        self.assertNotIn("sheriff-start", message)
        self.assertEqual(check["conclusion"], "failure")
        self.assertNotEqual(check["external_id"], BASE)
        with self.assertRaises(review.ReviewError):
            review.post(self.write(dict(record, verdict="clean")), "main", "55")

    def write(self, record):
        path = os.path.join(tempfile.mkdtemp(), "verdict.json")
        pathlib.Path(path).write_text(json.dumps(record))
        return path

    def record(self, **changes):
        base = {"pr": 7, "head": HEAD, "base": BASE, "stage": "final", "model": "claude-opus-5-5", "verdict": "blocked",
                "body": "1. BLOCKING", "usage": [{"stage": "final", "provider": "claude", "model": "claude-opus-5-5", "usage": USAGE}]}
        base.update(changes)
        return base

    START_BODY = "Sheriff review started\n\n<!-- sheriff-start sha=" + HEAD + " base=" + BASE + " plan=first -->"

    def post(self, current, record=None, review_id="", held=None, checks=()):
        path, calls = self.write(record or self.record()), []
        held = held if held is not None else {"user": {"login": "gate[bot]"}, "body": self.START_BODY}

        def fake(args):
            if args[0] == "api" and "/reviews/" in args[1]:
                return held
            if args[0] == "api" and "check-runs" in args[1]:
                return {"check_runs": list(checks)}
            return current
        with mock.patch.object(review, "gh_json", side_effect=fake), mock.patch.dict(os.environ, {"GH_ACTOR_LOGIN": "gate[bot]"}), \
             mock.patch.object(review, "run", side_effect=lambda args, cwd=None: calls.append(args) or ""), mock.patch("builtins.print"):
            review.post(path, "main", review_id)
        return path, calls

    def test_a_rerun_cannot_reuse_a_finished_or_foreign_reservation(self):
        finished = {"user": {"login": "gate[bot]"}, "body": "x\n<!-- sheriff-review sha=" + HEAD + " base=" + BASE + " stage=final model=m verdict=blocked -->"}
        foreign = {"user": {"login": "mallory"}, "body": self.START_BODY}
        other_head = {"user": {"login": "gate[bot]"}, "body": self.START_BODY.replace("sha=" + HEAD, "sha=" + "c" * 40)}
        for held in (finished, foreign, other_head):
            with self.subTest(held=held["body"][-40:]), self.assertRaises(review.ReviewError):
                self.post({"headRefOid": HEAD, "state": "OPEN", "baseRefName": "main"}, review_id="55", held=held)

    def test_a_head_and_base_with_a_verdict_get_no_second_check_run(self):
        done = [{"app": {"slug": "gate"}, "status": "completed", "external_id": BASE}]
        _, calls = self.post({"headRefOid": HEAD, "state": "OPEN", "baseRefName": "main"}, review_id="55", checks=done)
        self.assertEqual([args[3] for args in calls], ["PUT"])

    def test_the_reservation_is_replaced_in_place_then_the_verdict_becomes_the_check_run(self):
        path, calls = self.post({"headRefOid": HEAD, "state": "OPEN", "baseRefName": "main"}, review_id="55")
        self.assertEqual([args[2:5] for args in calls], [["-X", "PUT", "repos/{owner}/{repo}/pulls/7/reviews/55"],
                                                         ["-X", "POST", "repos/{owner}/{repo}/check-runs"]])
        self.assertFalse(any(arg.startswith(("event=", "commit_id=")) for arg in calls[0]))
        self.assertIn("body=@" + str(pathlib.Path(path).with_suffix(".md")), calls[0])
        self.assertTrue(pathlib.Path(path).with_suffix(".md").read_text().rstrip().splitlines()[-1].startswith("<!-- sheriff-review"))

    def test_a_moved_head_replaces_the_reservation_but_gets_no_check_run(self):
        path, calls = self.post({"headRefOid": "b" * 40, "state": "OPEN", "baseRefName": "main"}, review_id="55")
        self.assertEqual([args[3:5] for args in calls], [["PUT", "repos/{owner}/{repo}/pulls/7/reviews/55"]])
        self.assertTrue(pathlib.Path(path).with_suffix(".md").read_text().startswith("This review is of an earlier head"))

    def test_the_verdict_is_keyed_to_the_plan_version_and_its_comment(self):
        path, calls = self.post({"headRefOid": HEAD, "state": "OPEN", "baseRefName": "main"}, record=self.record(plan=2, plan_id=102))
        self.assertEqual(json.loads(pathlib.Path(path).with_suffix(".check.json").read_text())["external_id"], BASE + "/plan-2.102")
        done = [{"app": {"slug": "gate"}, "status": "completed", "external_id": BASE + "/plan-2.102"}]
        _, calls = self.post({"headRefOid": HEAD, "state": "OPEN", "baseRefName": "main"}, record=self.record(plan=2, plan_id=102), checks=done)
        self.assertEqual(len(calls), 1)
        other = [dict(done[0], external_id=BASE + "/plan-2.101")]
        _, calls = self.post({"headRefOid": HEAD, "state": "OPEN", "baseRefName": "main"}, record=self.record(plan=2, plan_id=102), checks=other)
        self.assertEqual(len(calls), 2)

    def test_a_malformed_plan_version_is_refused(self):
        for plan_version in ("2", -1, None, True):
            with self.subTest(plan=plan_version), mock.patch.dict(os.environ, {"GH_ACTOR_LOGIN": "gate[bot]"}), \
                 mock.patch.object(review, "gh_json", side_effect=AssertionError("gh reached")), \
                 mock.patch.object(review, "run", side_effect=AssertionError("gh reached")), \
                 self.assertRaisesRegex(review.ReviewError, "plan"):
                review.post(self.write(self.record(plan=plan_version)), "main")

    def test_a_malformed_or_mismatched_plan_comment_id_is_refused(self):
        for plan_version, plan_id in ((2, "102"), (2, -1), (2, None), (2, True), (2, 0), (0, 5)):
            with self.subTest(plan=plan_version, plan_id=plan_id), mock.patch.dict(os.environ, {"GH_ACTOR_LOGIN": "gate[bot]"}), \
                 mock.patch.object(review, "gh_json", side_effect=AssertionError("gh reached")), \
                 mock.patch.object(review, "run", side_effect=AssertionError("gh reached")), \
                 self.assertRaisesRegex(review.ReviewError, "plan comment id"):
                review.post(self.write(self.record(plan=plan_version, plan_id=plan_id)), "main")

    def test_a_malformed_review_id_is_refused(self):
        for review_id in ("55/../1", "x", "1 2"):
            with self.subTest(review_id=review_id), self.assertRaises(review.ReviewError):
                review.post(self.write(self.record()), "main", review_id)

    def test_the_round_is_recorded_first_then_the_verdict_becomes_the_apps_check_run(self):
        path, calls = self.post({"headRefOid": HEAD, "state": "OPEN", "baseRefName": "main"})
        self.assertEqual([args[4] for args in calls], ["repos/{owner}/{repo}/pulls/7/reviews", "repos/{owner}/{repo}/check-runs"])
        self.assertIn("commit_id=" + HEAD, calls[0])
        check = json.loads(pathlib.Path(path).with_suffix(".check.json").read_text())
        self.assertEqual((check["name"], check["head_sha"], check["conclusion"], check["external_id"]), ("Review", HEAD, "failure", BASE))
        self.assertEqual(json.loads(check["output"]["text"])["usage"][0]["model"], "claude-opus-5-5")
        self.assertIn("stage=final", pathlib.Path(path).with_suffix(".md").read_text())

    def test_a_moved_head_still_records_the_round_but_gets_no_verdict(self):
        path, calls = self.post({"headRefOid": "b" * 40, "state": "OPEN", "baseRefName": "main"})
        self.assertEqual([args[4] for args in calls], ["repos/{owner}/{repo}/pulls/7/reviews"])
        self.assertFalse(any(arg.startswith("commit_id=") for arg in calls[0]))
        self.assertTrue(pathlib.Path(path).with_suffix(".md").read_text().startswith("This review is of an earlier head"))

    def test_closing_or_retargeting_does_not_skip_the_round_or_the_verdict(self):
        for current in ({"headRefOid": HEAD, "state": "CLOSED", "baseRefName": "main"},
                        {"headRefOid": HEAD, "state": "OPEN", "baseRefName": "feature"}):
            with self.subTest(current=current):
                _, calls = self.post(current)
                self.assertEqual(len(calls), 2)

    def test_final_review_explains_a_skipped_advisor(self):
        usage = [{"stage": "final", "usage": {"advisor_credits_unavailable": 1}}]
        text = review.comment(self.record(usage=usage))
        self.assertIn("without Fable", text)
        self.assertIn("stage=final", text)

    def test_an_escaped_review_stays_under_githubs_body_limit(self):
        text = review.comment(self.record(body="<!--" * 15000))
        self.assertLess(len(text), 65536)

    def test_a_malformed_verdict_file_is_refused(self):
        for changes in ({"head": "zz"}, {"verdict": "maybe"}, {"model": "m -->"}, {"stage": "other"}, {"base": ""}):
            with self.subTest(changes=changes), self.assertRaises(review.ReviewError):
                review.post(self.write(self.record(**changes)), "main")


class EditedPlanTests(unittest.TestCase):
    def test_the_record_carries_the_plan_version(self):
        run, calls = runner({CHEAP: "x\nVERDICT: BLOCKED"})
        record = review.review_run(7, HEAD, BASE, ".", "p", CHEAP, SMART, 3, 3, counts(), False, runner=run, plan_version=3, plan_id=103)
        self.assertEqual((record["plan"], record["plan_id"]), (3, 103))
        bare = review.review_run(7, HEAD, BASE, ".", "p", CHEAP, SMART, 3, 3, counts(), False, runner=run)
        self.assertEqual((bare["plan"], bare["plan_id"]), (0, 0))

    def test_the_run_and_prepare_commands_take_the_plan_comment(self):
        out = os.path.join(tempfile.mkdtemp(), "verdict.json")
        with mock.patch.object(review, "review_run", side_effect=lambda *a, **k: dict(k, verdict="clean", stage="final")) as ran, \
             mock.patch.object(review, "run", return_value=""), mock.patch.object(review, "output"):
            review.main(["run", "--pr", "7", "--head", HEAD, "--base", BASE, "--checkout", "pr", "--workdir", ".", "--prompt", str(ROOT / "prompts/review.md"),
                         "--out", out, "--counts", '{"first":0,"final":0,"unlocks":0}', "--plan-version", "2", "--plan-id", "102"])
        self.assertEqual((ran.call_args.kwargs["plan_version"], ran.call_args.kwargs["plan_id"]), (2, 102))
        with mock.patch.object(review, "prepare") as prepared:
            review.main(["prepare", "--pr", "7", "--checkout", "pr", "--out", "review", "--default-branch", "main", "--head", HEAD, "--base", BASE,
                         "--plan-issue", "12", "--plan-version", "2", "--plan-id", "102", "--app", "gate"])
        self.assertEqual(prepared.call_args.args[-3:], (2, "gate", 102))


class PromptTests(unittest.TestCase):
    def test_review_citations_use_file_lines_or_explicit_evidence(self):
        text = " ".join((ROOT / "prompts/review.md").read_text().split())
        for term in ("Never use a line number from `review/diff.patch`", "check the cited text in `pr/`",
                     "old path and line at `base_sha`", "`base/` citations with `rules_sha`",
                     "quote the available evidence", "Keep the finding"):
            self.assertIn(term, text)

    def test_the_review_prompt_distinguishes_patch_evidence_from_integration_risk(self):
        text = " ".join((ROOT / "prompts/review.md").read_text().split())
        for term in ("base_sha", "head", "rules_sha", "rules_at_merge_base", "diff_truncated",
                     "cite the removal in the patch", "integration finding"):
            self.assertIn(term, text)
        self.assertNotIn("the full change against the base branch", text)

    def test_the_review_prompt_checks_the_plan_and_the_minimal_change(self):
        text = (ROOT / "prompts/review.md").read_text()
        self.assertIn("review/plan.md", text)
        self.assertIn("Check the change against the plan. A different approach, files outside the plan's scope or missing planned tests without a replan is BLOCKING.", text)
        self.assertIn("so is code made hard to read to save lines", text)
        self.assertIn("Only when `review/plan.md` is present: Check the change against the plan.", text)
        self.assertIn("A demonstrated departure from `review/plan.md` without a replan", text)

    def test_the_minimal_change_point_is_advisory_unless_the_change_departs_from_the_plan(self):
        text = (ROOT / "prompts/review.md").read_text()
        point = " ".join(text[text.index("\n6. "):text.index("\n\n", text.index("\n6. "))].split())
        self.assertIn("On its own this point is ADVISORY, never blocking; it blocks only where the change departs from `review/plan.md`, "
                      "which point 5 makes BLOCKING.", point)


if __name__ == "__main__":
    unittest.main()
