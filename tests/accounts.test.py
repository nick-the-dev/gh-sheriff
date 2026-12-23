#!/usr/bin/env python3
import importlib.util
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
def script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


work = script("work")
plan = script("plan")
review = script("review")
accounts = plan.accounts
HEAD = "a" * 40
BASE = "b" * 40
REF = "11111111-2222-3333-4444-555555555555"
POLICY = {"11": {"auto_plan": True, "claude": REF}, "22": {"claude": REF.replace("1", "2"), "opencode": REF.replace("1", "3")}}


def note(user, body, number=1, **fields):
    return dict({"user_id": user, "body": body, "id": number, "edited": False}, **fields)


def task(*notes, author=11):
    return {"number": 7, "author_id": author, "comments": list(notes), "title": "ABC: Example", "decision": False, "open": True}


class Accounts(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"SHERIFF_PERSONAL": "on", "GITHUB_REPOSITORY_ID": "42", "GH_REPO": "o/r"})
        env.start()
        self.addCleanup(env.stop)
        policy = mock.patch.object(accounts, "policy", return_value=POLICY)
        policy.start()
        self.addCleanup(policy.stop)

    def test_repeat_only_a_timed_out_credential_handoff(self):
        expired = accounts.subprocess.CalledProcessError(124, ["bw"])
        ok = mock.Mock(stdout=json.dumps({"id": REF, "login": {"password": "mock"}}))
        with mock.patch.object(accounts.subprocess, "run", side_effect=[ok, expired, ok, ok]) as run:
            self.assertEqual(accounts.credential({"payer": 11}, "claude"), "mock")
            self.assertEqual([call.args[0][1] for call in run.call_args_list], ["sync", "get", "sync", "get"])
        for code, count in [(124, 2), (1, 1)]:
            failure = accounts.subprocess.CalledProcessError(code, ["bw"], stderr=b"private")
            with mock.patch.object(accounts.subprocess, "run", side_effect=failure) as run, self.assertRaises(accounts.Paused) as exc:
                accounts.credential({"payer": 11}, "claude")
            self.assertNotIn("private", str(exc.exception))
            self.assertEqual(run.call_count, count)

    def test_handoff_and_replan(self):
        self.assertEqual(accounts.resolve(task())["payer"], 11)
        owned = task(note(22, "/sheriff accept"))
        self.assertEqual(accounts.resolve(owned)["payer"], 22)
        self.assertEqual(accounts.resolve(owned, 9, HEAD, 22)["payer"], 22)
        self.assertEqual(accounts.resolve(task(note(22, "/sheriff accept"), note(11, "/sheriff accept", 2)))["payer"], 11)

    def test_no_consent_or_forged_claim(self):
        for issue in [task(author=22), task(author=None), task(author=33), dict(task(author=None), claimed_by="11")]:
            with self.assertRaises(accounts.Paused):
                accounts.resolve(issue)
        for comment in [note(None, "/sheriff accept"), note(22, "/sheriff accept", edited=True), note(22, "claimed by 22")]:
            with self.assertRaises(accounts.Paused):
                accounts.resolve(task(comment), 9, HEAD, 22)

    def test_shared_app_needs_owner_confirmation_for_each_head(self):
        accepted = note(22, "/sheriff accept")
        approval = "/sheriff authorize 9 " + HEAD
        for other in [note(None, approval, 2), note(11, approval, 2), note(22, approval, 2, edited=True),
                      note(22, approval.replace("9 ", "8 "), 2), note(22, approval.replace(HEAD, BASE), 2)]:
            with self.assertRaises(accounts.Paused):
                accounts.resolve(task(accepted, other), 9, HEAD, None)
        self.assertEqual(accounts.resolve(task(accepted, note(22, approval, 2)), 9, HEAD, None)["payer"], 22)

    def test_missing_credential_never_uses_repository_key(self):
        with mock.patch.dict(os.environ, {"OPENCODE_API_KEY": "unused"}), mock.patch.object(accounts.subprocess, "run") as call:
            with self.assertRaises(accounts.Paused):
                accounts.credential(accounts.resolve(task()), "opencode")
            call.assert_not_called()

    def test_temporary_first_is_per_owner_and_expires_at_the_boundary(self):
        baseline = {"first": "opencode:cheap", "plan": "claude:planner", "final": "claude:final"}
        override = {"model": "chatgpt:gpt-6-luna", "until": 500}
        row = dict(POLICY["11"], models=baseline, chatgpt=REF.replace("1", "4"), temporary_first=override)
        rows = {"11": row, "22": POLICY["22"]}
        accounts.validate(rows)
        accounts.policy.return_value = rows
        issue = task(note(11, "/sheriff accept"))
        with mock.patch.object(accounts.time, "time", return_value=499):
            owner = accounts.resolve(issue, 9, HEAD, 11)
            self.assertEqual(owner["models"], dict(baseline, first="chatgpt:gpt-6-luna"))
            self.assertEqual(accounts.resolve(issue)["models"], baseline)
            other = accounts.resolve(task(note(22, "/sheriff accept")), 9, HEAD, 22)
            self.assertNotIn("models", other)
        with mock.patch.object(accounts.time, "time", return_value=500):
            self.assertEqual(accounts.resolve(issue, 9, HEAD, 11)["models"]["first"], "opencode:cheap")
            with mock.patch.object(accounts, "credential") as fetch, self.assertRaises(accounts.Paused):
                invoke = accounts.runner(plan.reviewers, owner, lambda: accounts.resolve(issue, 9, HEAD, 11),
                                         lambda: "review-9-first")
                invoke(("chatgpt", "gpt-6-luna"), "prompt", ".")
            fetch.assert_not_called()
        for bad in [None, {}, dict(override, until=True), dict(override, model=""), dict(override, model="opencode:missing")]:
            with self.assertRaises(accounts.Paused):
                accounts.validate({"11": dict(row, temporary_first=bad)})

    def test_chatgpt_requires_a_fresh_access_only_item_and_the_approved_first_pass(self):
        spec = ("chatgpt", "gpt-6-luna")
        for stage in ("plan", "final"):
            self.assertFalse(accounts.valid_model(stage, ":".join(spec)))
        self.assertFalse(accounts.valid_model("first", "chatgpt:gpt-x/other"))
        binding = dict(accounts.resolve(task()), models={"first": ":".join(spec)})
        token = {"access": "fixture", "expires": 5000000, "accountId": "member"}
        with mock.patch.object(accounts.time, "time", return_value=1000), \
                mock.patch.object(accounts, "credential") as fetch, mock.patch.object(accounts, "reserve_call") as reserve, \
                mock.patch.object(plan.reviewers, "run", return_value={"usage": {}}) as run:
            for name in ("plan-7-1", "review-9-final"):
                with self.assertRaises(accounts.Paused):
                    accounts.runner(plan.reviewers, binding, lambda: binding, lambda: name)(spec, "prompt", ".")
            fetch.assert_not_called()
            invoke = accounts.runner(plan.reviewers, binding, lambda: binding, lambda: "review-9-first")
            for bad in [None, {}, dict(token, expires=1000001), dict(token, refresh="private"), dict(token, access="")]:
                fetch.return_value = json.dumps(bad)
                with self.assertRaises(accounts.Paused) as exc:
                    invoke(spec, "prompt", ".")
                self.assertNotIn("private", str(exc.exception))
            reserve.assert_not_called()
            run.assert_not_called()
            fetch.return_value = json.dumps(token)
            self.assertEqual(invoke(spec, "prompt", ".")["usage"]["payer_id"], 11)
            reserve.assert_called_once_with(binding, "review-9-first", spec)
            self.assertEqual(json.loads(run.call_args.kwargs["environ"]["OPENCODE_AUTH_CONTENT"]),
                             {"openai": dict(token, type="oauth", refresh="")})


    def test_repository_identity_is_bound_even_if_accounts_match(self):
        binding = accounts.resolve(task())
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY_ID": "43"}), \
                mock.patch.object(accounts, "credential") as fetch, self.assertRaises(accounts.Paused):
            invoke = accounts.runner(plan.reviewers, binding, lambda: accounts.resolve(task()), lambda: "plan-7-1")
            invoke(("claude", "a"), "prompt", ".")
        fetch.assert_not_called()

    def test_repository_provider_secrets_are_disabled_for_personal_jobs(self):
        template = (ROOT / "templates/sheriff.yml").read_text()
        self.assertIn("SHERIFF_PERSONAL: ${{ vars.SHERIFF_PERSONAL }}", template)
        for key in plan.reviewers.SECRETS.values():
            lines = [line for line in template.splitlines() if "secrets." + key in line]
            self.assertEqual(len(lines), 2)
            for line in lines:
                self.assertIn("(!vars.SHERIFF_PERSONAL || vars.SHERIFF_PERSONAL == 'off') && secrets.", line)

    def test_sponsorship_applies_only_until_acceptance(self):
        sponsor = note(22, "/sheriff sponsor")
        self.assertEqual(accounts.resolve(task(sponsor, author=None))["payer"], 22)
        with self.assertRaises(accounts.Paused):
            accounts.resolve(task(sponsor), 9, HEAD, 22)
        self.assertEqual(accounts.resolve(task(note(11, "/sheriff accept"), sponsor))["payer"], 11)

    def test_removing_an_acceptance_cannot_restore_an_earlier_payer(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(accounts, "STATE", pathlib.Path(folder)):
            (pathlib.Path(folder) / "42").mkdir()
            accounts.reserve_call(accounts.resolve(task(note(22, "/sheriff accept"))), "review-9", ("claude", "a"))
            with self.assertRaises(accounts.Paused):
                accounts.reserve_call(accounts.resolve(task()), "plan-7-2", ("claude", "a"))
            accounts.reserve_call(accounts.resolve(task(note(11, "/sheriff accept", 2))), "plan-7-2", ("claude", "a"))

    def test_provider_error_after_partial_output_stops_the_review(self):
        events = [{"type": "text", "part": {"text": "VERDICT: CLEAN"}}, {"type": "step_finish"}, {"type": "error"}]
        with self.assertRaises(plan.reviewers.ReviewerError):
            plan.reviewers.opencode_result("\n".join(map(json.dumps, events)))

    def test_payer_notice_uses_the_sponsor_and_handles_a_missing_login(self):
        issue = dict(task(note(22, "/sheriff sponsor", author="sam-dev")), author="alex")
        binding = accounts.resolve(issue)
        self.assertEqual(accounts.payer_notice(issue, binding), "AI usage goes to `@sam-dev`.")
        for login in ("", "evil` @someone", None):
            issue["comments"][0]["author"] = login
            self.assertEqual(accounts.payer_notice(issue, binding), "Using a personal AI account.")

    def test_plain_task_waits_for_an_account_then_resumes_under_its_sponsor(self):
        issue = dict(task(author=33), author="lee", author_bot=False, title="Fix mobile login", labels=[])
        with mock.patch.dict(os.environ, {"GH_ACTOR_LOGIN": "gate[bot]"}), mock.patch.object(plan, "read_issue", return_value=issue), \
                mock.patch.object(plan, "make_role", return_value=lambda login: "maintain"), mock.patch.object(plan, "run"), \
                mock.patch.object(plan, "post_comment", return_value="10") as post, mock.patch.object(plan, "output") as output, \
                mock.patch.object(plan, "gh_json") as api, mock.patch.object(accounts, "credential") as credential:
            args = ["reserve", "--issue", "7", "--event", "opened"]
            self.assertEqual(plan.main(args), 0)
            self.assertEqual(output.call_args.kwargs["request"], "")
            body = post.call_args.args[1]
            self.assertIn("/sheriff sponsor", body)
            self.assertIn("/sheriff plan", body)
            path = "repos/{owner}/{repo}/issues/7"
            issue["title"] = "FIX-MOBILE-LOGIN-7: Fix mobile login"
            api.assert_any_call(["api", "-X", "PATCH", path, "-f", "title=" + issue["title"]])
            api.assert_any_call(["api", "-X", "POST", path + "/labels", "-f", "labels[]=" + plan.DECISION_LABEL])
            issue["labels"].append(plan.DECISION_LABEL)
            issue["comments"].append(note(None, body, bot=True, author="gate[bot]", created="2026-01-01T10:00:00Z"))
            self.assertEqual(plan.main(args), 0)
            post.assert_called_once()
            issue["comments"].extend(note(22, "/sheriff " + text, i, bot=False, author="sam", created=f"2026-01-01T10:0{i}:00Z")
                                     for i, text in enumerate(("sponsor", "plan"), 2))
            self.assertEqual(plan.main(["reserve", "--issue", "7", "--event", "created"]), 0)
            self.assertEqual(json.loads(output.call_args.kwargs["request"])["account"]["payer"], 22)
            credential.assert_not_called()
            plan.apply_decision(issue, 1, "", ())
            api.assert_called_with(["api", "-X", "DELETE", path + "/labels/sheriff%3Aneeds-decision"])

    def test_plan_reservation_to_artifact_binds_author_and_prevents_replay(self):
        self.run_reserved_plan([], [])

    def test_self_accept_during_automatic_planning_records_consent_and_prevents_replay(self):
        accepted = note(11, "/sheriff accept", 12)
        self.run_reserved_plan([accepted], [accepted])
        self.run_reserved_plan([], [accepted])

    def test_reserved_plan_stops_on_handoff_sponsorship_or_withdrawal(self):
        accepted = note(11, "/sheriff accept", 12)
        for notes in [[note(22, "/sheriff accept", 11)], [note(11, "/sheriff sponsor", 11)],
                      [note(22, "/sheriff accept", 11), accepted]]:
            self.run_reserved_plan(notes, notes, paused=True)
        self.run_reserved_plan([accepted], [], paused=True)

    def run_reserved_plan(self, before, after, paused=False):
        issue = dict(task(), author="alex", author_bot=False)
        accounts.policy.return_value = {"11": dict(POLICY["11"], models={"plan": "claude:planner"})}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(accounts, "STATE", pathlib.Path(folder)), \
                mock.patch.dict(os.environ, {"GH_ACTOR_LOGIN": "gate[bot]"}), mock.patch.object(plan, "read_issue", return_value=issue), \
                mock.patch.object(plan, "make_role", return_value=lambda login: "maintain"), \
                mock.patch.object(plan, "post_comment", return_value="10") as post, mock.patch.object(plan, "output") as output, \
                mock.patch.object(accounts, "credential", return_value="fixture"), mock.patch.object(plan.reviewers, "run") as call:
            (pathlib.Path(folder) / "42").mkdir()
            self.assertEqual(plan.main(["reserve", "--issue", "7", "--event", "opened"]), 0)
            request = output.call_args.kwargs["request"]
            self.assertEqual(json.loads(request)["account"]["payer"], 11)
            self.assertIn("AI usage goes to `@alex`.", post.call_args.args[1])
            self.assertNotIn("Personal account 11", post.call_args.args[1])
            issue["comments"].append(note(None, post.call_args.args[1], 10, bot=True, author="gate[bot]"))
            call.return_value = {"provider": "claude", "model": "fixture", "usage": {},
                                 "text": "\n".join("## " + section + "\nP2" for section in plan.SECTIONS)}
            path = pathlib.Path(folder) / "plan.json"
            args = ["run", "--issue", "7", "--request", request, "--base", BASE, "--workdir", folder,
                    "--prompt", str(ROOT / "prompts/plan.md"), "--out", str(path)]
            original = issue["comments"][:]
            issue["comments"] = original + before

            def lookup(*_):
                issue["comments"] = original + after
                return "fixture"

            accounts.credential.side_effect = lookup
            self.assertEqual(plan.main(args), 0)
            result = json.loads(path.read_text())
            receipt = pathlib.Path(folder) / "42" / "plan-7-1"
            if paused:
                self.assertTrue(result["paused"])
                call.assert_not_called()
                self.assertFalse(receipt.exists())
                return
            self.assertTrue(result["ok"], result.get("failure"))
            self.assertEqual(json.loads(receipt.read_text())["acceptance"], 12 if after else 0)
            self.assertEqual(call.call_args.args[0], ("claude", "planner"))
            self.assertEqual(plan.usage_of(plan.plan_comment(result))["usage"]["payer_id"], 11)
            self.assertEqual(plan.main(args), 0)
            self.assertIn("already started", json.loads(path.read_text())["failure"])
            self.assertTrue(json.loads(path.read_text())["paused"])
            call.assert_called_once()

    def test_reserve_and_run_two_reviews_as_accepted_owner(self):
        view = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main", "isDraft": False,
                "title": "Fix (ABC)", "author": {"databaseId": 22}, "closingIssuesReferences": {
                    "nodes": [{"repository": {"nameWithOwner": "o/r"}, "number": 7}], "totalCount": 1}}
        api_mock_body = []

        def api(args):
            if args[0] == "pr":
                return view
            if args[1] == "graphql":
                return {"data": {"repository": {"pullRequest": view}}}
            if "/compare/" in args[1]:
                return {"merge_base_commit": {"sha": BASE}}
            if "/check-runs" in args[1]:
                return {"check_runs": []}
            self.assertEqual(args[2], "POST")
            api_mock_body.append(args[-1])
            return {"id": 9}

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(review.accounts, "STATE", pathlib.Path(folder)), \
                mock.patch.dict(os.environ, {"GH_ACTOR_LOGIN": "gate[bot]"}), mock.patch.object(review, "gh_json", side_effect=api), \
                mock.patch.object(review.accounts, "policy", return_value=POLICY), mock.patch.object(review, "output") as output, \
                mock.patch.object(review.planner, "read_issue", return_value=task(note(22, "/sheriff accept", author="sam"))), \
                mock.patch.object(review, "history", return_value={"first": 0, "final": 0, "unlocks": 0, "edited": False}), \
                mock.patch.object(review, "run", return_value="M\tscript.py"), mock.patch.object(review.accounts, "credential", return_value="fixture"), \
                mock.patch.object(review.reviewers, "run") as call:
            (pathlib.Path(folder) / "42").mkdir()
            call.return_value = {"provider": "fixture", "model": "fixture", "usage": {}, "text": "VERDICT: CLEAN"}
            review.accounts.policy.return_value = {"22": dict(POLICY["22"], models={"first": "claude:small", "final": "claude:large"})}
            common = ["--pr", "9"]
            self.assertEqual(review.main(["reserve", "--default-branch", "main", *common]), 0)
            counts = output.call_args.kwargs["counts"]
            self.assertIn("plan=first", api_mock_body[0])
            self.assertIn("AI usage goes to `@sam`.", api_mock_body[0])
            self.assertNotIn("Personal account 22", api_mock_body[0])
            path = pathlib.Path(folder) / "review.json"
            self.assertEqual(review.main(["run", *common, "--head", HEAD, "--base", BASE, "--workdir", folder,
                                          "--prompt", str(ROOT / "prompts/review.md"), "--checkout", folder,
                                          "--out", str(path), "--counts", counts]), 0)
            result = json.loads(path.read_text())
            self.assertEqual([row["usage"]["payer_id"] for row in result["usage"]], [22, 22])
            self.assertEqual([item.args[0] for item in call.call_args_list], [("claude", "small"), ("claude", "large")])

    def test_handoff_selects_personal_models_and_keeps_repository_defaults(self):
        rows = {"11": {"auto_plan": True, "models": {"first": "opencode:cheap", "plan": "claude:planner"}},
                "22": {"models": {"first": "claude:small", "final": "claude:large"}}}
        with mock.patch.object(accounts, "policy", return_value=rows):
            author = accounts.resolve(task())
            owner = accounts.resolve(task(note(22, "/sheriff accept")))
            defaults = mock.Mock(first_pass="opencode:default", final="claude:default")
            self.assertEqual(accounts.model(author, "plan", ("claude", "default")), ("claude", "planner"))
            self.assertEqual(review.review_models(defaults, {"account": author}), (("opencode", "cheap"), ("claude", "default")))
            self.assertEqual(review.review_models(defaults, {"account": owner}), (("claude", "small"), ("claude", "large")))
            self.assertEqual(review.review_models(defaults, {}), (("opencode", "default"), ("claude", "default")))
            rows["22"]["models"] = {"first": ""}
            binding = accounts.resolve(task(note(22, "/sheriff accept")))
            self.assertEqual(review.review_models(defaults, {"account": binding}), (None, ("claude", "default")))

    def test_advisor_requires_opt_in_for_each_stage_and_payer(self):
        main = ("claude", "claude-opus-5-5")
        advised = ("claude", "claude-opus-5-5+fable")
        owner = {"models": {"plan": ":".join(advised)}}
        accounts.validate({"11": owner})
        self.assertEqual(accounts.model(None, "plan", advised), advised)
        self.assertEqual(accounts.model(None, "final", advised), advised)
        self.assertEqual(accounts.model(None, "first", advised), main)
        self.assertEqual(accounts.model(owner, "plan", main), advised)
        self.assertEqual(accounts.model(owner, "final", advised), main)
        self.assertEqual(accounts.model({"payer": 22}, "plan", advised), main)
        for stage, spec in [("first", ":".join(advised)), ("final", "opencode:opus+fable"), ("plan", "claude:sonnet+fable")]:
            with self.assertRaises(accounts.Paused):
                accounts.validate({"11": {"models": {stage: spec}}})

    def test_changed_personal_model_stops_before_reading_any_key(self):
        with mock.patch.object(accounts, "policy", return_value={"11": {"auto_plan": True, "models": {"plan": "claude:small"}}}):
            binding = accounts.resolve(task())
        with mock.patch.object(accounts, "credential") as fetch, self.assertRaises(accounts.Paused):
            invoke = accounts.runner(plan.reviewers, binding, lambda: accounts.resolve(task()), lambda: "plan-7-1")
            invoke(("claude", "small"), "prompt", ".")
        fetch.assert_not_called()

    def test_reject_broken_account_map_before_spending(self):
        for row in [{"models": {"first": None}}, {"models": {"final": ""}}, {"models": {"unknown": "claude:model"}},
                    {"models": {"plan": "invalid"}}, {"claude": REF}, {"opencode": REF}]:
            with self.assertRaises(accounts.Paused):
                accounts.validate({"11": {"claude": REF}, "22": row})

    def test_graphql_uses_user_identity_only(self):
        raw = {"number": 7, "state": "OPEN", "author": {"__typename": "User", "databaseId": 11},
               "comments": {"nodes": [{"databaseId": 3, "author": {"__typename": "Bot", "login": "bot"},
                                       "body": "/sheriff accept"}]}}
        issue = plan.read_issue(7, lambda args: {"data": {"repository": {"issue": raw}}})
        self.assertEqual(accounts.resolve(issue)["payer"], 11)
        self.assertIsNone(issue["comments"][0]["user_id"])

    def test_forged_pr_links_do_not_authorize_review(self):
        ref = {"repository": {"nameWithOwner": "o/r"}, "number": 7}
        view = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main", "isDraft": False,
                "title": "Fix (ABC)", "author": {"databaseId": 22}}
        with mock.patch.object(review, "gh_json", return_value={"data": {"repository": {"pullRequest": view}}}), \
                mock.patch.object(review.planner, "read_issue", return_value=task(note(22, "/sheriff accept"))), \
                mock.patch.object(review.accounts, "policy", return_value=POLICY):
            for links in [[], [ref, ref], [dict(ref, repository={"nameWithOwner": "another/repo"})]]:
                view["closingIssuesReferences"] = {"nodes": links, "totalCount": len(links)}
                with self.assertRaises(review.accounts.Paused):
                    review.review_account(9, HEAD, "main", "gate", 0, 0)
            view["closingIssuesReferences"] = {"nodes": [ref], "totalCount": 1}
            binding, _ = review.review_account(9, HEAD, "main", "gate", 0, 0)
            self.assertEqual(binding["payer"], 22)
            for head, version, title in [(BASE, 0, "Fix (ABC)"), (HEAD, 1, "Fix (ABC)"), (HEAD, 0, "Fix (OTHER)")]:
                view["title"] = title
                with self.assertRaises(review.accounts.Paused):
                    review.review_account(9, head, "main", "gate", version, 1)

    def test_personal_mode_cannot_fall_back_in_either_direction(self):
        with self.assertRaises(accounts.Paused):
            accounts.runner(plan.reviewers, None, None, None)
        with mock.patch.dict(os.environ, {"SHERIFF_PERSONAL": "off"}):
            self.assertIs(accounts.runner(plan.reviewers, None, None, None), plan.reviewers.run)
            with self.assertRaises(accounts.Paused):
                accounts.runner(plan.reviewers, accounts.resolve(task()), None, None)
        with mock.patch.dict(os.environ, {"SHERIFF_PERSONAL": "yes"}), self.assertRaises(accounts.Paused):
            accounts.enabled()

    def test_vault_rejects_stale_unavailable_and_wrong_items(self):
        binding = accounts.resolve(task())
        for value in ["{}", "broken", json.dumps({"id": "other", "login": {"password": "unused"}}),
                      json.dumps({"id": REF, "deletedDate": "yesterday", "login": {"password": "unused"}})]:
            with mock.patch.object(accounts.subprocess, "run", return_value=mock.Mock(stdout=value)), self.assertRaises(accounts.Paused):
                accounts.credential(binding, "claude")
        with mock.patch.object(accounts.subprocess, "run", side_effect=OSError()) as call, self.assertRaises(accounts.Paused):
            accounts.credential(binding, "claude")
        self.assertEqual(call.call_count, 1)

    def test_handoff_during_vault_read_stops_before_charging(self):
        binding = accounts.resolve(task())
        check = mock.Mock(side_effect=[binding, dict(binding, payer=22)])
        with mock.patch.object(accounts, "credential", return_value="fixture"), \
                mock.patch.object(accounts, "reserve_call") as reserve, mock.patch.object(plan.reviewers, "run") as call:
            invoke = accounts.runner(plan.reviewers, binding, check, lambda: "plan-7-1")
            with self.assertRaises(accounts.Paused):
                invoke(("claude", "model"), "prompt", ".")
            reserve.assert_not_called()
            call.assert_not_called()

    def test_two_pass_review_rechecks_ownership_and_isolates_each_provider(self):
        binding = accounts.resolve(task(note(22, "/sheriff accept")))
        for handoff in [True, False]:
            with tempfile.TemporaryDirectory() as folder, mock.patch.object(accounts, "STATE", pathlib.Path(folder)), \
                    mock.patch.object(accounts, "credential", return_value="fixture"), \
                    mock.patch.dict(os.environ, {"GH_TOKEN": "unused", "BW_SESSION": "unused", "CLAUDE_CODE_OAUTH_TOKEN": "unused"}), \
                    mock.patch.object(plan.reviewers, "run") as call:
                (pathlib.Path(folder) / "42").mkdir()
                call.return_value = {"provider": "p", "model": "m", "text": "VERDICT: CLEAN", "usage": {}}
                stages = iter(["first", "final"])
                check = mock.Mock(side_effect=[binding, binding, dict(binding, payer=11) if handoff else binding, binding])
                invoke = accounts.runner(plan.reviewers, binding, check, lambda: next(stages))
                def both():
                    return review.review_run(9, HEAD, BASE, ".", "prompt", ("opencode", "a"), ("claude", "b"),
                                             3, 3, {"first": 0, "final": 0, "unlocks": 0}, False, runner=invoke)
                if handoff:
                    with self.assertRaises(accounts.Paused):
                        both()
                    self.assertEqual(call.call_count, 1)
                else:
                    self.assertEqual(both()["usage"][1]["usage"]["payer_id"], 22)
                    self.assertEqual(call.call_count, 2)
                for args in call.call_args_list:
                    keys = set(args.kwargs["environ"]) - {"PATH", "HOME", "LANG", "RUNNER_TEMP"}
                    self.assertEqual(keys, {plan.reviewers.SECRETS[args.args[0][0]]})
                self.assertEqual(check.call_count, 3 if handoff else 4)

    def test_duplicate_provider_call_blocked_even_after_timeout(self):
        binding = accounts.resolve(task())
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(accounts, "STATE", pathlib.Path(folder)), \
                mock.patch.object(accounts, "credential", return_value="fixture"), \
                mock.patch.object(plan.reviewers, "run", side_effect=TimeoutError()) as call:
            (pathlib.Path(folder) / "42").mkdir()
            invoke = accounts.runner(plan.reviewers, binding, lambda: binding, lambda: "plan-7-1")
            with self.assertRaises(TimeoutError):
                invoke(("claude", "a"), "prompt", ".")
            with self.assertRaises(accounts.Paused):
                invoke(("claude", "a"), "prompt", ".")
            self.assertEqual(call.call_count, 1)

    def test_shared_worker_and_author_only_queues(self):
        for shared, expected in [(False, [1, 3]), (True, [3])]:
            entries = [{"number": n, "author_id": author, "claimed_by": None}
                       for n, author in [(1, 11), (2, 22), (3, 22), (4, 11), (5, None)]]
            view = {"ready": entries, "stages": {"Candidate": entries, "In progress": []}}
            with mock.patch.object(work, "accepted_by", side_effect=lambda row: {3: 11, 4: 22}.get(row["number"])):
                work.own_tasks(view, 11, shared)
            self.assertEqual([row["number"] for row in view["ready"]], expected)
            self.assertEqual(view["ready"], view["stages"]["Candidate"])

    def test_ineligible_claim_cannot_record_ownership(self):
        with mock.patch.object(work, "accepted_by", return_value=None), mock.patch.object(work, "user_id", return_value=22), \
                mock.patch.object(work, "claim") as claim, mock.patch.object(work, "accept") as accept:
            for owner in [None, 11, 0]:
                with self.assertRaises(work.WorkError):
                    work.personal_claim({}, task(), "11", owner)
            claim.assert_not_called()
            accept.assert_not_called()

    def test_author_auto_accepts_once_and_detects_handoff(self):
        with mock.patch.object(work, "accepted_by", side_effect=[None, None, 11, 11, 11, 22]), \
                mock.patch.object(work, "user_id", return_value=11), mock.patch.object(work, "claim", return_value={}), \
                mock.patch.object(work, "accept") as accept:
            for _ in range(2):
                self.assertEqual(work.personal_claim({}, task(), "agent", None)["owner_id"], 11)
            accept.assert_called_once()
            with self.assertRaises(work.WorkError):
                work.personal_claim({}, task(), "agent", None)


if __name__ == "__main__":
    unittest.main()
