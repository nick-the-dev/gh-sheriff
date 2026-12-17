#!/usr/bin/env python3
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_DIR = tempfile.TemporaryDirectory()
unittest.addModuleCleanup(CONFIG_DIR.cleanup)
os.environ["SHERIFF_CONFIG"] = os.path.join(CONFIG_DIR.name, "apps.json")
LOADER = importlib.machinery.SourceFileLoader("sheriff_cli", str(ROOT / "gh-sheriff"))
SPEC = importlib.util.spec_from_loader("sheriff_cli", LOADER)
cli = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(cli)


class RulesetTests(unittest.TestCase):
    def checks(self, ruleset):
        rule = next(r for r in ruleset["rules"] if r["type"] == "required_status_checks")
        return {c["context"]: c.get("integration_id") for c in rule["parameters"]["required_status_checks"]}

    def test_existing_checks_are_kept_and_sheriff_statuses_are_pinned_to_the_gate_app(self):
        ruleset = cli.build_ruleset({"Tests": 15368, "Lint": None, "Review": 999}, 42)
        self.assertEqual(self.checks(ruleset), {"Lint": None, "Tests": 15368, "Review": 42, "Merge gate": 42})

    def test_no_bypass_default_branch_and_no_force_push(self):
        ruleset = cli.build_ruleset({}, 42)
        self.assertEqual(ruleset["bypass_actors"], [])
        self.assertEqual(ruleset["conditions"]["ref_name"]["include"], ["~DEFAULT_BRANCH"])
        self.assertEqual({r["type"] for r in ruleset["rules"]}, {"deletion", "non_fast_forward", "pull_request", "required_status_checks"})
        self.assertEqual(ruleset["enforcement"], "active")


class ExistingChecksTests(unittest.TestCase):
    def test_rulesets_and_classic_protection_are_merged_and_sheriffs_own_ruleset_is_ignored(self):
        rules = [{"type": "required_status_checks", "ruleset_source": "o/r:Old",
                  "parameters": {"required_status_checks": [{"context": "Tests", "integration_id": 1}]}},
                 {"type": "required_status_checks", "ruleset_source": "o/r:Sheriff",
                  "parameters": {"required_status_checks": [{"context": "Review", "integration_id": 5}]}},
                 {"type": "deletion"}]
        classic = mock.Mock(returncode=0, stdout=json.dumps({"checks": [{"context": "Lint", "app_id": 2}, {"context": "Tests", "app_id": 9}]}))
        with mock.patch.object(cli, "gh_json", return_value=rules), mock.patch.object(cli.subprocess, "run", return_value=classic):
            self.assertEqual(cli.existing_required_checks("o/r", "main"), {"Tests": 1, "Lint": 2})


class StatsTests(unittest.TestCase):
    def test_plan_runs_are_listed_but_do_not_change_the_review_share(self):
        u = {"input": 100, "cache_read": 0, "cache_write": 0, "output": 10, "cost_usd": 1.0}
        reviews = [{"pr": 1, "stage": "first", "model": "cheap", "usage": u}, {"pr": 1, "stage": "final", "model": "opus", "usage": u}]
        by_model, total, share = cli.summarise(reviews + [{"pr": None, "stage": "plan", "model": "opus", "usage": u}])
        self.assertEqual(by_model[("plan", "opus")]["reviews"], 1)
        self.assertEqual((total, share), cli.summarise(reviews)[1:])

    def test_a_plan_without_a_model_sorts_with_the_others(self):
        u = {"input": 1, "cache_read": 0, "cache_write": 0, "output": 1, "cost_usd": 0.0}
        by_model, _, _ = cli.summarise([{"pr": None, "stage": "plan", "model": None, "usage": u}, {"pr": None, "stage": "plan", "model": "opus", "usage": u}])
        self.assertEqual([model for _, model in sorted(by_model)], ["", "opus"])

    def test_plan_rows_count_only_the_apps_plans_with_usage(self):
        usage = '<!-- sheriff-usage {"provider": "claude", "model": "claude-opus-5-5", "usage": {"input": 5}} -->'
        head = "<!-- sheriff-plan v=1 base=" + "c" * 40 + " -->"
        page = [{"user": {"login": "o-sheriff[bot]"}, "body": head + "\nplan\n" + usage},
                {"user": {"login": "writer"}, "body": head + "\npasted\n" + usage},
                {"user": {"login": "o-sheriff[bot]"}, "body": "<!-- sheriff-plan-start v=2 -->\nwriting"}]
        with mock.patch.object(cli, "gh_json", side_effect=[page, []]):
            self.assertEqual(cli.plan_rows("o/r", "o-sheriff", 50), [{"pr": None, "stage": "plan", "model": "claude-opus-5-5", "usage": {"input": 5}}])

    def test_the_smart_share_counts_only_final_reviews(self):
        u = lambda i, r, o: {"input": i, "cache_read": r, "cache_write": 0, "output": o, "cost_usd": 0.0}
        rows = [{"pr": 1, "stage": "first", "model": "cheap", "usage": u(900, 5000, 100)},
                {"pr": 1, "stage": "final", "model": "opus", "usage": u(90, 1000, 10)},
                {"pr": 2, "stage": "first", "model": "cheap", "usage": u(500, 0, 0)}]
        by_model, total, share = cli.summarise(rows)
        self.assertEqual(by_model[("first", "cheap")]["reviews"], 2)
        self.assertAlmostEqual(share["tokens_no_reads"], 100 / 1600 * 100)
        self.assertAlmostEqual(share["reviews"], 100 / 3)

    def test_no_reviews_means_zero_share(self):
        self.assertEqual(cli.summarise([])[2]["tokens"], 0.0)


class InstallPullRequestTests(unittest.TestCase):
    def check(self, head_repo="o/r", head_sha="h", files=(".github/workflows/sheriff.yml",)):
        pull = {"head": {"repo": {"full_name": head_repo}, "sha": head_sha}}
        rows = [{"filename": name} for name in files]
        with mock.patch.object(cli, "gh_json", side_effect=[pull, rows]):
            cli.verify_install_pr("o/r", 5, "h", {".github/workflows/sheriff.yml"})

    def test_only_our_own_commit_with_only_the_trigger_files_passes(self):
        self.check()
        for kwargs in ({"head_repo": "attacker/r"}, {"head_sha": "other"}, {"files": (".github/workflows/sheriff.yml", "src/evil.py")}):
            with self.subTest(**kwargs), self.assertRaises(cli.SheriffError):
                self.check(**kwargs)


class AppConfigTests(unittest.TestCase):
    def test_only_new_registrations_attempt_to_set_the_avatar(self):
        info = {"repo": "Acme/web", "owner": "Acme", "kind": "Organization"}
        for existing in (False, True):
            with self.subTest(existing=existing), mock.patch.object(cli, "DRY_RUN", False), \
                    mock.patch.object(cli, "env_secret_names", return_value=set()), \
                    mock.patch.object(cli, "known_app_id", return_value=42 if existing else None), \
                    mock.patch("builtins.input", return_value="n"), mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch.object(cli, "create_gate_app", return_value=(42, "key")), \
                    mock.patch.object(cli, "existing_app_key", return_value=(42, "key")), \
                    mock.patch.object(cli, "set_env_secret") as store, mock.patch.object(cli, "set_avatar") as avatar:
                self.assertEqual(cli.ensure_gate_app(info), (42, "key"))
                self.assertEqual(store.call_count, 2)
                self.assertEqual(avatar.call_count, int(not existing))

    def test_avatar_links_match_the_installed_app_and_never_launch_with_no_browser(self):
        for kind, prefix in (("Organization", "organizations/Acme/"), ("User", "")):
            info = {"repo": "Acme/web", "owner": "Acme", "kind": kind}
            with mock.patch.object(cli, "repo_info", return_value=info), mock.patch.object(cli, "OPEN_BROWSER", True), \
                    mock.patch.object(cli, "repo_variable", return_value="acme-sheriff") as slug, \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch.object(cli, "upload_avatar") as upload:
                args = ["avatar", "--repo", info["repo"], "--no-browser"]
                self.assertEqual(cli.main(args), 0)
                self.assertIn("https://github.com/" + prefix + "settings/apps/acme-sheriff", out.getvalue())
                self.assertIn(cli.PLAN.ICON_URL, out.getvalue())
                slug.return_value = "other-sheriff"
                self.assertEqual(cli.main(args), 1)
                upload.assert_not_called()

    def test_avatar_upload_is_limited_to_the_app_settings_page(self):
        page = mock.MagicMock()
        settings = "https://github.com/settings/apps/acme-sheriff"
        page.url = "https://github.com/login"
        with self.assertRaises(cli.SheriffError):
            cli.upload_avatar(page, settings)
        page.locator.return_value.set_input_files.assert_not_called()
        page.url = settings
        cli.upload_avatar(page, settings)
        page.locator.assert_called_once_with("input#upload-app-logo")
        page.locator.return_value.set_input_files.assert_called_once_with(str(ROOT / "assets" / "sheriff.png"), timeout=15_000)
        page.get_by_role.assert_called_once_with("button", name="Set new avatar", exact=True)
        page.get_by_role.return_value.click.assert_called_once()
        page.get_by_text.assert_called_once_with("Your avatar has been updated.")

    def test_created_apps_are_remembered_by_slug(self):
        cli.remember_app("me-sheriff", 77)
        self.assertEqual(cli.known_app_id("me-sheriff"), 77)

    def test_the_manifest_asks_only_for_what_the_gate_needs(self):
        manifest = cli.manifest("Acme", 8000)
        self.assertEqual(manifest["name"], "acme-sheriff")
        self.assertFalse(manifest["public"])
        self.assertEqual(manifest["default_permissions"]["statuses"], "write")
        self.assertEqual(manifest["default_permissions"]["checks"], "write")
        self.assertNotIn("administration", manifest["default_permissions"])
        self.assertEqual(manifest["default_permissions"]["contents"], "read")
        self.assertEqual(manifest["default_permissions"]["issues"], "write")


class TaskWiringTests(unittest.TestCase):
    def test_task_commands_reach_work_py_with_their_options(self):
        seen = []
        with mock.patch.object(cli.WORK, "run", lambda args: seen.append((args.task_command, args.repo, args.stage, args.next)) or {"ok": True}), \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(cli.main(["task", "set", "GATE-1", "--stage", "Parked", "--next", "wait", "--repo", "o/r"]), 0)
        self.assertEqual(seen, [("set", "o/r", "Parked", "wait")])

    def test_a_refused_task_command_exits_1_with_the_reason(self):
        out = io.StringIO()
        with mock.patch.object(cli.WORK, "run", side_effect=cli.WORK.WorkError("no issue for X")), mock.patch("sys.stdout", out):
            self.assertEqual(cli.main(["task", "verify", "X", "--evidence-file", "-"]), 1)
        self.assertEqual(json.loads(out.getvalue()), {"error": "no issue for X"})

    def test_install_and_doctor_take_the_work_state_options(self):
        with mock.patch.object(cli, "install", side_effect=lambda args: self.assertEqual((args.no_work_state, args.project_name), (True, "Board"))):
            cli.main(["install", "--no-work-state", "--project-name", "Board"])
        with mock.patch.object(cli, "doctor", side_effect=lambda args: self.assertIsNone(args.project_name) or 0):
            cli.main(["doctor"])


def issue_field(name):
    kind = "IssueFieldText" if name in ("Next action", "Claimed by") else "IssueFieldSingleSelect"
    options = {"Stage": cli.WORK.STAGES, "Verify by": cli.WORK.VERIFY}.get(name, ())
    return {"__typename": kind, "id": "IF-" + name, "name": name, **({"options": [{"name": o} for o in options]} if options else {})}


def repository(fields=(), types=("Task",), kind="Organization"):
    return {"id": "R1", "owner": {"__typename": kind, "id": "O1", "login": "o", "databaseId": 77},
            "issueTypes": {"nodes": [{"name": name} for name in types]}, "issueFields": {"nodes": [issue_field(name) for name in fields]}}


ALL_FIELDS = ("Stage", "Verify by", "Next action", "Claimed by")
ORG = {"repo": "o/r", "owner": "o", "kind": "Organization"}
USER = {"repo": "me/r", "owner": "me", "kind": "User"}


class IssueFieldInstallTests(unittest.TestCase):
    def run_fields(self, info, present, fail=False):
        created, out = [], io.StringIO()

        def fake(query, variables=None):
            if "createIssueField" in query:
                if fail:
                    raise cli.WORK.WorkError("FORBIDDEN")
                created.append(variables["input"])
                present.append(variables["input"]["name"])
                return {"createIssueField": {"issueField": {}}}
            return {"repository": repository(present)}
        with mock.patch.object(cli.WORK, "gql", fake), mock.patch("sys.stdout", out):
            cli.ensure_issue_fields(info)
        return created, out.getvalue()

    def test_only_missing_fields_are_created_on_the_owner_with_their_options(self):
        created, out = self.run_fields(ORG, ["Stage"])
        self.assertEqual([(f["name"], f["dataType"], f["ownerId"]) for f in created],
                         [("Verify by", "SINGLE_SELECT", "O1"), ("Next action", "TEXT", "O1"), ("Claimed by", "TEXT", "O1")])
        self.assertEqual([o["name"] for o in created[0]["options"]], list(cli.WORK.VERIFY))
        self.assertEqual([o["priority"] for o in created[0]["options"]], [1, 2, 3])
        self.assertNotIn("options", created[1])
        self.assertIn("ok  issue fields", out)

    def test_nothing_is_created_when_all_exist(self):
        self.assertEqual(self.run_fields(ORG, list(ALL_FIELDS))[0], [])

    def test_an_install_from_before_claims_gets_only_the_claim_field(self):
        created, out = self.run_fields(ORG, ["Stage", "Verify by", "Next action"])
        self.assertEqual([f["name"] for f in created], ["Claimed by"])
        self.assertIn("ok  issue fields Stage, Verify by, Next action, Claimed by exist", out)

    def test_a_refused_creation_names_the_scope_to_add(self):
        self.assertIn("gh auth refresh -s admin:org", self.run_fields(ORG, [], fail=True)[1])
        self.assertIn("gh auth refresh -s user", self.run_fields(USER, [], fail=True)[1])

    def test_wrong_kinds_and_missing_options_are_problems(self):
        found = repository(ALL_FIELDS)
        found["issueFields"]["nodes"][0]["options"] = [{"name": "Candidate"}]
        found["issueFields"]["nodes"][2]["__typename"] = "IssueFieldSingleSelect"
        problems = cli.field_problems(found)
        self.assertEqual(len(problems), 2)
        self.assertIn("lacks the options In progress, Merged", problems[0])
        self.assertIn("'Next action' is not text", problems[1])


class ProjectInstallTests(unittest.TestCase):
    def run_project(self, info, projects, fields, views=(), linked=False, types=("Task",)):
        calls, posted, out = [], [], io.StringIO()
        detail = {"repositories": {"nodes": [{"id": "R1"}] if linked else []}, "views": {"nodes": [{"name": name} for name in views]},
                  "fields": {"nodes": [{"databaseId": index + 1, "name": name, "isIssueField": issue}
                                       for index, (name, issue) in enumerate(fields)]}}

        def fake(query, variables=None):
            for marker in ("createProjectV2IssueField", "linkProjectV2ToRepository", "createProjectV2(", "projectsV2(first", "node(id"):
                if marker in query:
                    calls.append((marker, variables))
                    break
            if "createProjectV2IssueField" in query:
                return {"createProjectV2IssueField": {"projectV2Field": {"databaseId": 50 + len(calls), "name": variables["input"]["issueFieldId"][3:], "isIssueField": True}}}
            if "createProjectV2(" in query:
                return {"createProjectV2": {"projectV2": {"id": "P2", "number": 9, "title": "r work", "url": "u"}}}
            if "projectsV2(first" in query:
                return {"repositoryOwner": {"projectsV2": {"nodes": projects}}}
            if "node(id" in query:
                return {"node": detail}
            return {}
        fields_repo = repository(ALL_FIELDS, types, info["kind"])
        with mock.patch.object(cli.WORK, "gql", fake), mock.patch.object(cli, "gh_json", lambda args, stdin=None: posted.append((args, json.loads(stdin)))), \
                mock.patch.object(cli, "ensure_status_options", lambda project: None), \
                mock.patch("sys.stdout", out):
            project = cli.ensure_project(info, "r work", fields_repo)
        return project, calls, posted, out.getvalue()

    def test_an_existing_project_is_reused_linked_and_given_the_missing_fields_and_views(self):
        existing = [{"id": "P1", "number": 3, "title": "r work", "url": "u"}, {"id": "P0", "number": 1, "title": "r work old", "url": "x"}]
        project, calls, posted, _ = self.run_project(USER, existing, [("Title", False), ("Stage", True)], views=("Ready",))
        markers = [marker for marker, _ in calls]
        self.assertEqual(project["id"], "P1")
        self.assertNotIn("createProjectV2(", markers)
        self.assertEqual(markers.count("linkProjectV2ToRepository"), 1)
        self.assertEqual([v["input"]["issueFieldId"] for m, v in calls if m == "createProjectV2IssueField"], ["IF-Verify by", "IF-Next action", "IF-Claimed by"])
        self.assertEqual([body["name"] for _, body in posted], ["All open by stage", "All issues", "Needs human", "Blocked", "In flight", "Awaiting verification"])
        self.assertTrue(all(args[3] == "users/me/projectsV2/3/views" for args, _ in posted))
        bodies = {body["name"]: body for _, body in posted}
        self.assertEqual((bodies["In flight"]["layout"], bodies["In flight"]["vertical_group_by"]), ("board", [2]))
        board = bodies["All open by stage"]
        self.assertEqual((board["layout"], board["vertical_group_by"]), ("board", [2]))
        self.assertNotIn("group_by", board)
        self.assertEqual(board["filter"], "(is:open OR (reason:completed -stage:Verified,Parked)) -label:decision")
        self.assertEqual(bodies["All issues"]["filter"], "")
        self.assertEqual(bodies["All issues"]["vertical_group_by"], [2])
        self.assertEqual(bodies["Awaiting verification"]["filter"],
                         "((is:open stage:Released) OR (reason:completed -stage:Verified,Parked,Merged)) -label:decision")
        self.assertEqual(bodies["Needs human"]["filter"], 'is:open label:decision,"sheriff:needs-decision","sheriff:needs-person"')
        self.assertEqual(bodies["Blocked"]["filter"], "is:open is:blocked -label:decision")
        self.assertEqual(bodies["Needs human"]["visible_fields"][:2], [1, 2])

    def test_a_missing_project_is_created_for_the_owner_and_the_repository(self):
        project, calls, posted, _ = self.run_project(ORG, [], [(name, True) for name in ALL_FIELDS], linked=True, types=("Task", "Decision"))
        created = next(v for m, v in calls if m == "createProjectV2(")
        self.assertEqual(created["input"], {"ownerId": "O1", "title": "r work", "repositoryId": "R1"})
        self.assertNotIn("linkProjectV2ToRepository", [m for m, _ in calls])
        self.assertTrue(all(args[3] == "orgs/o/projectsV2/9/views" for args, _ in posted))
        filters = {body["name"]: body["filter"] for _, body in posted}
        self.assertEqual(filters["All open by stage"], "(is:open OR (reason:completed -stage:Verified,Parked)) -type:Decision")
        self.assertEqual(filters["Needs human"], 'is:open (type:Decision OR label:decision,"sheriff:needs-decision","sheriff:needs-person")')
        self.assertEqual(filters["Ready"], 'is:open stage:Candidate -is:blocked -label:decision,"sheriff:needs-decision","sheriff:needs-person" -type:Decision')
        self.assertEqual(calls.count(("node(id", {"id": "P2"})), 2)

    def test_only_the_untouched_starter_is_removed_after_all_views_are_confirmed(self):
        starter = dict(id="starter", number=1, name="View 1", layout="TABLE_LAYOUT", filter=None,
                       createdAt="now", updatedAt="now", groupByFields={"totalCount": 0},
                       verticalGroupByFields={"totalCount": 0}, sortByFields={"totalCount": 0})
        tabs = [dict(number=i, name=spec[0]) for i, spec in enumerate(cli.view_specs(1, "label:decision"), 2)]

        def cleanup(first, others=tabs):
            with mock.patch.object(cli.WORK, "gql", return_value={"node": {"views": {"nodes": [first] + others}}}) as api, \
                    mock.patch("sys.stdout", io.StringIO()):
                cli.remove_starter_view({"id": "project"})
                return api.call_args_list

        self.assertEqual(cleanup(starter), [mock.call(cli.CHECK_VIEWS, {"id": "project"}), mock.call(cli.DELETE_VIEW, {"id": "starter"})])
        self.assertEqual(len(cleanup(starter, tabs[:-1])), 1)
        with mock.patch.object(cli, "DRY_RUN", True):
            self.assertEqual(len(cleanup(starter)), 1)
        for edit in ({"number": 8}, {"name": "Custom"}, {"layout": "BOARD_LAYOUT"}, {"filter": "is:open"},
                     {"updatedAt": "later"}, {"groupByFields": {"totalCount": 1}}, {"sortByFields": {"totalCount": 1}},
                     {"verticalGroupByFields": {"totalCount": 1}}):
            with self.subTest(edit=edit):
                self.assertEqual(len(cleanup(dict(starter, **edit))), 1)

    def test_everything_present_changes_nothing(self):
        names = [view[0] for view in cli.view_specs(1, "")]
        project, calls, posted, _ = self.run_project(ORG, [{"id": "P1", "number": 3, "title": "r work", "url": "u"}],
                                                     [(name, True) for name in ALL_FIELDS], views=["View 1"] + names, linked=True)
        self.assertEqual(([m for m, _ in calls], posted), (["projectsV2(first", "node(id"], []))

    def test_a_project_field_of_the_same_name_blocks_the_views(self):
        project, calls, posted, out = self.run_project(ORG, [{"id": "P1", "number": 3, "title": "r work", "url": "u"}],
                                                       [("Stage", False), ("Verify by", True), ("Next action", True), ("Claimed by", True)], linked=True)
        self.assertEqual(posted, [])
        self.assertIn("its own field 'Stage'", out)


WORKFLOW_FILES = {
    "ci.yml": "name: CI\non:\n  pull_request:\n    branches: [main]\n  push:\njobs:\n  build:\n    runs-on: x\n",
    "inline.yml": "name: Inline\non: [push, pull_request]\njobs:\n  lint:\n    name: Lint\n    runs-on: x\n",
    "target.yml": "name: Target\non:\n  - pull_request_target\njobs:\n  t:\n    name: Target job\n",
    "quoted.yml": "name: 'Tests: unit # and \"more\" it''s'\n\"on\":\n  pull_request: {}\njobs:\n  unit:\n    name: \"Unit: a # b\"\n",
    "colon.yml": 'name: "Build: x # y"\non:\n  pull_request:\njobs:\n  b:\n    name: Backend Tests\n',
    "unnamed.yml": "on:\n  pull_request:\njobs:\n  Unnamed Job:\n    runs-on: x\n".replace("Unnamed Job", "unnamed-job"),
    "matrix.yml": "name: Matrix\non:\n  pull_request:\njobs:\n  m:\n    name: Matrix job\n    strategy:\n      matrix:\n        v: [1]\n",
    "templated.yml": "name: Templated\non:\n  pull_request:\njobs:\n  t:\n    name: T ${{ matrix.v }}\n",
    "optional.yml": "name: Optional\non:\n  pull_request:\njobs:\n  o:\n    name: Optional job\n",
    "push-only.yml": "name: Deploy\non:\n  push:\n  workflow_run:\n    workflows: [pull_request]\njobs:\n  Lint:\n    runs-on: x\n",
    "review-only.yml": "name: Review Bot\non:\n  pull_request_review:\n  # pull_request:\njobs:\n  Lint:\n    runs-on: x\n",
    "sheriff.yml": "name: Sheriff\non:\n  pull_request:\njobs:\n  Lint:\n    runs-on: x\n",
    "sheriff-relay.yml": "name: Sheriff Relay\non:\n  pull_request:\njobs:\n  relay:\n    runs-on: x\n",
}
REQUIRED = {"build", "Lint", "Target job", "Unit: a # b", "Backend Tests", "unnamed-job", "Matrix job", "T ${{ matrix.v }}", "Review", "Merge gate"}


def fake_repo_workflows(files):
    def fake_json(args, stdin=None):
        return [{"name": name, "type": "file"} for name in files]

    def fake_remote(repo, path, ref):
        return files.get(path.rsplit("/", 1)[1])
    return mock.patch.object(cli, "gh_json", side_effect=fake_json), mock.patch.object(cli, "remote_file", side_effect=fake_remote)


class CiWorkflowTests(unittest.TestCase):
    def names(self):
        listing, remote = fake_repo_workflows(WORKFLOW_FILES)
        with listing, remote:
            return cli.pr_workflow_names("o/r", "main", REQUIRED)

    def test_the_installer_lists_only_pull_request_workflows_with_a_required_job_by_literal_name(self):
        self.assertEqual(self.names(), ["CI", "Build: x # y", "Inline", "Tests: unit # and \"more\" it's", "Target", ".github/workflows/unnamed.yml"])

    def test_without_readable_required_checks_the_installer_lists_none(self):
        listing, remote = fake_repo_workflows(WORKFLOW_FILES)
        with listing, remote:
            self.assertEqual(cli.pr_workflow_names("o/r", "main", None), [])
            self.assertEqual(cli.pr_workflow_names("o/r", "main", set()), [])

    def test_the_required_contexts_come_from_the_branch_rules_and_a_failed_read_gives_none(self):
        rules = [{"type": "pull_request"}, {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "Tests"}, {"context": "CI Policy"}]}}]
        with mock.patch.object(cli, "gh_json", return_value=rules) as read:
            self.assertEqual(cli.required_contexts("o/r", "main"), {"Tests", "CI Policy"})
        self.assertEqual(read.call_args[0][0], ["api", "repos/o/r/rules/branches/main"])
        with mock.patch.object(cli, "gh_json", side_effect=cli.SheriffError("403")):
            self.assertIsNone(cli.required_contexts("o/r", "main"))

    def rendered(self, names):
        return cli.render_template((ROOT / "templates/sheriff.yml").read_text(), names)

    def workflows_list(self, text):
        line = next(row for row in text.splitlines() if row.startswith("    workflows:"))
        return json.loads(line.split(":", 1)[1])

    def test_the_rendered_template_lists_the_relay_and_the_ci_workflows_as_quoted_literals(self):
        names = self.names()
        text = self.rendered(names)
        self.assertEqual(self.workflows_list(text), ["Sheriff Relay"] + names)
        self.assertEqual(text.count("workflows:"), 1)

    def test_a_repository_without_pull_request_workflows_keeps_the_relay_alone(self):
        self.assertEqual(self.rendered([]), (ROOT / "templates/sheriff.yml").read_text())

    def test_review_reserve_and_post_exclude_runs_of_the_ci_workflows(self):
        text = self.rendered(self.names())
        for job in ("reserve", "review", "post"):
            start = text.index("\n  " + job + ":\n")
            block = text[start:text.index("\n    runs-on:", start)]
            condition = block[block.index("    if:"):]
            with self.subTest(job=job):
                self.assertIn("github.event.workflow_run.name == 'Sheriff Relay'", condition)
        state = text[text.index("\n  state:\n"):text.index("\n    runs-on:", text.index("\n  state:\n"))]
        self.assertIn("github.event.workflow_run.name == 'Sheriff Relay'", state)
        gate = text[text.index("\n  gate:\n"):text.index("\n  reserve:\n")]
        self.assertNotIn("workflow_run.name", gate)
        self.assertIn("join(github.event.workflow_run.pull_requests.*.number", gate)

    def test_the_relay_and_the_dispatch_review_still_reach_the_review_jobs(self):
        text = self.rendered([])
        reserve = text[text.index("\n  reserve:\n"):text.index("\n    concurrency:", text.index("\n  reserve:\n"))]
        self.assertIn("github.event.workflow_run.conclusion == 'success'", reserve)
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.review", reserve)

    def test_the_install_commit_carries_the_rendered_trigger_file(self):
        listing, remote = fake_repo_workflows({"ci.yml": WORKFLOW_FILES["ci.yml"]})
        with listing, remote, mock.patch.object(cli, "required_contexts", return_value={"build"}), mock.patch.object(cli, "template_text", side_effect=lambda name, pin: (ROOT / "templates" / name).read_text()):
            files = cli.wanted_trigger_files({"repo": "o/r", "branch": "main"})
        self.assertEqual(self.workflows_list(files["sheriff.yml"]), ["Sheriff Relay", "CI"])
        self.assertEqual(files["sheriff-relay.yml"], (ROOT / "templates/sheriff-relay.yml").read_text())


class InstallCommitTests(unittest.TestCase):
    def test_existing_personal_update_links_only_the_callers_accepted_issue(self):
        info = {"repo": "o/r", "personal_update": True}
        with self.assertRaisesRegex(cli.SheriffError, "--issue"):
            cli.install_task(info)
        info["issue"] = 45
        task = {"open": True, "decision": False, "id": "UPDATE-45"}
        with mock.patch.object(cli.WORK, "lookup", return_value=task), mock.patch.object(cli.WORK, "user_id", return_value=42), \
                mock.patch.object(cli.WORK, "accepted_by", side_effect=[None, 43, 42]):
            for _ in range(2):
                with self.assertRaises(cli.SheriffError):
                    cli.install_task(info)
            self.assertEqual(cli.install_task(info), ("Install Sheriff (UPDATE-45)", "Closes #45\n\n"))

    def test_doctor_rejects_tag_only_extra_tags_and_disabled_policies(self):
        main = {"type": "branch", "name": "main"}
        tag = {"type": "tag", "name": "main"}
        for configured, policies, expected in [(True, [main], True), (True, [main, tag], False), (True, [tag], False), (False, [main], False)]:
            current = {"deployment_branch_policy": cli.BRANCH_POLICY if configured else None}
            with mock.patch.object(cli, "gh_json", side_effect=[current, [{"branch_policies": policies}]]):
                self.assertEqual(cli.only_default_branch({"repo": "o/r", "branch": "main"}, "work-state"), expected)

    def test_the_trigger_files_arrive_as_one_commit_and_only_our_own_install_prs_are_closed(self):
        posted, closed = [], []
        listed = [{"number": 1, "headRefName": "sheriff-install-20261122000000-abc123", "title": "Install Sheriff", "author": {"login": "me"}},
                  {"number": 2, "headRefName": "sheriff-installer-docs", "title": "Install Sheriff", "author": {"login": "me"}},
                  {"number": 3, "headRefName": "sheriff-install-20261122000000-abc123", "title": "Install Sheriff", "author": {"login": "other"}},
                  {"number": 4, "headRefName": "sheriff-install-20261122000000-abc123", "title": "Install Sheriff", "author": {"login": "me"},
                   "isCrossRepository": True}]

        def fake_json(args, stdin=None):
            if args[:2] == ["pr", "list"]:
                return listed
            if "git/ref/heads/main" in args[-1]:
                return {"object": {"sha": "base"}}
            if "git/commits/base" in args[-1]:
                return {"tree": {"sha": "basetree"}}
            if args[-3:] == ["repos/o/r/git/trees", "--input", "-"]:
                posted.append(("tree", json.loads(stdin)))
                return {"sha": "tree1"}
            if args[-3:] == ["repos/o/r/git/commits", "--input", "-"]:
                posted.append(("commit", json.loads(stdin)))
                return {"sha": "commit1"}
            return {"html_url": "https://github.com/o/r/pull/5", "number": 5}

        def fake_gh(args, stdin=None):
            if args[:2] == ["pr", "close"]:
                closed.append(args[2])
            if any(arg.endswith("/git/refs") for arg in args):
                posted.append(("ref", args))
            return "me\n" if args[:2] == ["api", "user"] else ""
        with mock.patch.object(cli, "template_text", side_effect=lambda name, pin: name), \
             mock.patch.object(cli, "remote_file", return_value=None), \
             mock.patch.object(cli, "gh_json", side_effect=fake_json), mock.patch.object(cli, "gh", side_effect=fake_gh), \
             mock.patch.object(cli, "verify_install_pr") as verify, mock.patch("builtins.print"):
            cli.ensure_trigger_files({"repo": "o/r", "branch": "main"}, wait_merge=False)
        self.assertEqual(closed, ["1"])
        self.assertEqual([kind for kind, _ in posted], ["tree", "commit", "ref"])
        self.assertEqual(posted[0][1]["base_tree"], "basetree")
        self.assertEqual(posted[1][1]["parents"], ["base"])
        self.assertIn("sha=commit1", posted[2][1])
        self.assertEqual(verify.call_args[0][2], "commit1")


class GateKeyTests(unittest.TestCase):
    def test_a_missing_key_fails_fast_when_nobody_can_answer(self):
        with mock.patch.object(cli, "env_secret_names", return_value=set()), mock.patch("builtins.input", side_effect=AssertionError("no prompt")), \
             mock.patch("builtins.print"), self.assertRaises(cli.SheriffError) as raised:
            cli.ensure_gate_app({"repo": "acme/web", "owner": "acme", "kind": "Organization"}, False, interactive=False)
        self.assertIn("without --yes", str(raised.exception))


class InstallationTests(unittest.TestCase):
    ORG = {"owner": "acme", "repo": "acme/web", "kind": "Organization"}
    INSTALLATIONS = [{"installations": [{"id": 9, "app_slug": "acme-sheriff", "repository_selection": "selected"}]}]

    def test_a_repository_outside_the_installation_fails_fast_with_the_settings_page(self):
        with mock.patch.object(cli, "gh_json", side_effect=[self.INSTALLATIONS, [{"repositories": [{"full_name": "acme/other"}]}]]), \
             mock.patch("builtins.print"), self.assertRaises(cli.SheriffError) as raised:
            cli.ensure_installed(self.ORG, None, None, wait=False)
        self.assertIn("/organizations/acme/settings/installations/9", str(raised.exception))

    def test_an_unreadable_repository_list_leaves_the_check_to_the_first_run(self):
        with mock.patch.object(cli, "gh_json", side_effect=[self.INSTALLATIONS, cli.SheriffError("403")]), mock.patch("builtins.print"):
            cli.ensure_installed(self.ORG, None, None, wait=False)

    def test_a_personal_account_whose_installations_cannot_be_listed_leaves_the_check_to_the_first_run(self):
        out = io.StringIO()
        with mock.patch.object(cli, "gh_json", side_effect=cli.SheriffError("You must authenticate with an access token authorized to a GitHub App (HTTP 403)")), \
             mock.patch("sys.stdout", out):
            cli.ensure_installed({"owner": "nick", "repo": "nick/app", "kind": "User"}, None, None, wait=False)
        self.assertIn("the first Sheriff run checks that nick-sheriff can reach nick/app", out.getvalue())

    def test_a_covered_repository_passes(self):
        with mock.patch.object(cli, "gh_json", side_effect=[self.INSTALLATIONS, [{"repositories": [{"full_name": "acme/web"}]}]]), \
             mock.patch("builtins.print"):
            cli.ensure_installed(self.ORG, None, None, wait=False)


class AutoAddTests(unittest.TestCase):
    def workflows(self, enabled):
        return {"node": {"workflows": {"nodes": [{"name": "Auto-add sub-issues to project", "enabled": True},
                                                 {"name": "Auto-add to project", "enabled": enabled}]}}}

    def test_only_the_auto_add_workflow_counts(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled), mock.patch.object(cli.WORK, "gql", return_value=self.workflows(enabled)), \
                 mock.patch("builtins.print"):
                self.assertEqual(cli.wait_for_auto_add(ORG, {"id": "P1", "url": "u"}, False), enabled)

    def test_doctor_only_requires_auto_add_for_personal_boards(self):
        def fake(query, variables=None):
            if "workflows" in query:
                return self.workflows(False)
            if "projectsV2" in query:
                return {"repositoryOwner": {"projectsV2": {"nodes": [{"id": "P1", "title": "r work", "url": "u"}]}}}
            return {"repository": repository(ALL_FIELDS)}
        with mock.patch.object(cli.WORK, "gql", fake):
            self.assertEqual(cli.work_state_problems(ORG, "r work"), [])
            self.assertEqual(cli.work_state_problems(dict(ORG, kind="User"), "r work"), ["'Auto-add to project' is off on the board: turn it on at u/workflows"])


class WorkStateDoctorTests(unittest.TestCase):
    def test_missing_fields_and_project_are_reported(self):
        def fake(query, variables=None):
            return {"repositoryOwner": {"projectsV2": {"nodes": [{"title": "Other"}]}}} if "projectsV2" in query else {"repository": repository(["Stage"])}
        with mock.patch.object(cli.WORK, "gql", fake):
            problems = cli.work_state_problems(ORG, "r work")
        self.assertEqual(problems, ["no issue field 'Verify by'", "no issue field 'Next action'", "no issue field 'Claimed by'", "no project 'r work' owned by o"])

    def test_unreadable_projects_name_the_scope(self):
        def fake(query, variables=None):
            if "projectsV2" in query:
                raise cli.WORK.WorkError("INSUFFICIENT_SCOPES")
            return {"repository": repository(ALL_FIELDS)}
        with mock.patch.object(cli.WORK, "gql", fake):
            self.assertIn("gh auth refresh -s project", cli.work_state_problems(ORG, "r work")[0])


class StatusMirrorTests(unittest.TestCase):
    def test_doctor_reports_unreadable_board_and_missing_status_options(self):
        with mock.patch.object(cli.WORK, "board_status", side_effect=cli.WORK.WorkError("denied")):
            self.assertIn("denied", cli.board_problems("Work", None)[0])
        result = {"no_status_option": ["Parked"], "missing": 1, "differ": 2}
        with mock.patch.object(cli.WORK, "board_status", return_value=result) as read, mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertIn("Parked", cli.board_problems("Work", "since")[0])
        read.assert_called_once_with("Work", False, "since")
        self.assertIn("1 missing issue(s), 2 Status differences", out.getvalue())


    def test_org_manifest_asks_for_projects_write_and_user_manifest_does_not(self):
        self.assertEqual(cli.manifest("Acme", 8000, "Organization")["default_permissions"]["organization_projects"], "write")
        self.assertNotIn("organization_projects", cli.manifest("Acme", 8000, "User")["default_permissions"])

    def test_doctor_names_the_settings_page_when_the_permission_is_missing(self):
        with mock.patch.object(cli, "gh_json", return_value={"permissions": {"checks": "write"}}):
            problem = cli.projects_permission_problem(ORG, "o-sheriff")
        self.assertIn("https://github.com/organizations/o/settings/apps/o-sheriff/permissions", problem)
        self.assertIn("organization owner must accept", problem)

    def test_doctor_is_quiet_when_the_permission_is_granted_or_unreadable(self):
        with mock.patch.object(cli, "gh_json", return_value={"permissions": {"organization_projects": "write"}}):
            self.assertIsNone(cli.projects_permission_problem(ORG, "o-sheriff"))
        with mock.patch.object(cli, "gh_json", side_effect=cli.SheriffError("404")):
            self.assertIsNone(cli.projects_permission_problem(ORG, "o-sheriff"))

    def run_options(self, existing, fail=False):
        field = {"id": "SF", "options": [{"id": "x", "name": name, "color": "GRAY", "description": ""} for name in existing]}
        calls = []

        def fake(query, variables=None):
            if query == cli.STATUS_QUERY:
                return {"node": {"status": field}}
            calls.append((query, variables))
            if fail and query == cli.UPDATE_STATUS_OPTIONS:
                raise cli.WORK.WorkError("denied")
            return {}
        out = io.StringIO()
        with mock.patch.object(cli.WORK, "gql", fake), mock.patch.object(cli.WORK, "board_status", lambda title, apply: calls.append(("backfill", apply))), mock.patch("sys.stdout", out):
            cli.ensure_status_options({"id": "P", "title": "r work"})
        return calls, out.getvalue()

    def test_a_fresh_board_gets_the_stage_options_then_a_backfill(self):
        calls, _ = self.run_options(["Todo", "In Progress", "Done"])
        names = [option["name"] for option in calls[0][1]["input"]["singleSelectOptions"]]
        self.assertEqual((names, calls[1]), (["Todo", "In Progress", "Done", "Candidate", "In progress", "Merged", "Released", "Verified", "Parked"], ("backfill", True)))

    def test_a_board_with_its_own_status_options_is_not_rewritten(self):
        calls, out = self.run_options(["Candidate", "Needs human"])
        self.assertEqual((calls, "add In progress" in out), ([], True))

    def test_complete_options_change_nothing(self):
        calls, _ = self.run_options(list(cli.WORK.STAGES))
        self.assertEqual(calls, [])

    def test_a_refused_option_update_prints_a_note_and_skips_the_backfill(self):
        calls, out = self.run_options(["Todo", "Done"], fail=True)
        self.assertEqual(([call[0] for call in calls], "add them in the board's Status field settings" in out), ([cli.UPDATE_STATUS_OPTIONS], True))


class PlanningInstallTests(unittest.TestCase):
    PROBLEM = "the App o-sheriff lacks 'Issues: Read and write', so it cannot post plans: open https://github.com/organizations/o/settings/apps/o-sheriff/permissions"

    def run_planning(self, variables, choice=None, new=False, problem=None):
        self.written, self.out = {}, io.StringIO()
        with mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: variables.get(name, "")), \
             mock.patch.object(cli, "set_variable", side_effect=lambda repo, name, value: self.written.__setitem__(name, value)), \
             mock.patch.object(cli, "plan_permission_problem", return_value=problem), mock.patch("sys.stdout", self.out):
            return cli.ensure_planning(ORG, choice, new), self.written

    def test_a_new_install_turns_planning_on_with_its_start_time(self):
        secrets, written = self.run_planning({}, new=True)
        self.assertEqual(written["SHERIFF_PLAN"], "on")
        self.assertRegex(written["SHERIFF_PLAN_SINCE"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(secrets, {"CLAUDE_CODE_OAUTH_TOKEN"})

    def test_an_existing_install_keeps_planning_as_it_is(self):
        self.assertEqual(self.run_planning({}), (set(), {}))
        self.assertEqual(self.run_planning({"SHERIFF_PLAN": "off"}, new=True)[1], {})

    def test_on_and_off_are_explicit_and_keep_an_earlier_start_only_while_planning_stayed_on(self):
        self.assertEqual(self.run_planning({"SHERIFF_PLAN": "on", "SHERIFF_PLAN_SINCE": "2026-01-01T00:00:00Z"}, "on")[1], {"SHERIFF_PLAN": "on"})
        restarted = self.run_planning({"SHERIFF_PLAN": "off", "SHERIFF_PLAN_SINCE": "2026-01-01T00:00:00Z"}, "on")[1]
        self.assertNotEqual(restarted["SHERIFF_PLAN_SINCE"], "2026-01-01T00:00:00Z")
        self.assertEqual(self.run_planning({"SHERIFF_PLAN": "on"}, "off"), (set(), {"SHERIFF_PLAN": "off"}))
        self.assertEqual(self.run_planning({"SHERIFF_PLAN_MODEL": "opencode:opencode-go/x"}, "on")[0], {"OPENCODE_API_KEY"})

    def test_a_missing_start_is_filled_while_planning_is_on(self):
        secrets, written = self.run_planning({"SHERIFF_PLAN": "on"})
        self.assertEqual(set(written), {"SHERIFF_PLAN_SINCE"})
        self.assertEqual(secrets, {"CLAUDE_CODE_OAUTH_TOKEN"})

    def test_a_new_install_whose_app_cannot_post_plans_leaves_planning_off_and_prints_the_grant_steps(self):
        self.assertEqual(self.run_planning({}, new=True, problem=self.PROBLEM), (set(), {}))
        self.assertIn("!!  " + self.PROBLEM, self.out.getvalue())
        self.assertIn("gh sheriff install --plan on", self.out.getvalue())
        self.assertEqual(self.run_planning({"SHERIFF_PLAN": "on", "SHERIFF_PLAN_SINCE": "2026-01-01T00:00:00Z"}, problem=self.PROBLEM),
                         ({"CLAUDE_CODE_OAUTH_TOKEN"}, {}))
        self.assertIn("!!  " + self.PROBLEM, self.out.getvalue())

    def test_an_explicit_plan_on_whose_app_cannot_post_plans_stops_with_the_grant_steps(self):
        for variables in ({}, {"SHERIFF_PLAN": "off"}, {"SHERIFF_PLAN": "on", "SHERIFF_PLAN_SINCE": "2026-01-01T00:00:00Z"}):
            with self.subTest(variables=variables):
                with self.assertRaisesRegex(cli.SheriffError, "lacks 'Issues: Read and write'.*then run gh sheriff install --plan on again"):
                    self.run_planning(variables, "on", new=True, problem=self.PROBLEM)
                self.assertEqual(self.written, {})

    def test_install_takes_the_plan_option(self):
        with mock.patch.object(cli, "install", side_effect=lambda args: self.assertEqual(args.plan, "on")):
            cli.main(["install", "--plan", "on"])


class PlanDoctorTests(unittest.TestCase):
    def test_plan_problems_name_the_start_the_web_mode_and_the_issues_permission(self):
        variables = {"SHERIFF_PLAN": "on", "SHERIFF_PLAN_WEB": "allowlist"}
        with mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: variables.get(name, "")), \
             mock.patch.object(cli, "gh_json", return_value={"permissions": {"issues": "read"}}):
            problems = cli.plan_problems(ORG, "o-sheriff")
        self.assertTrue(any("SHERIFF_PLAN_SINCE" in p for p in problems))
        self.assertTrue(any("allowlist" in p or "domain" in p for p in problems))
        self.assertTrue(any("https://github.com/organizations/o/settings/apps/o-sheriff/permissions" in p for p in problems))

    def test_a_complete_planning_setup_has_no_problems(self):
        variables = {"SHERIFF_PLAN": "on", "SHERIFF_PLAN_SINCE": "2026-11-22T00:00:00Z", "SHERIFF_PLAN_WEB": "any"}
        with mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: variables.get(name, "")), \
             mock.patch.object(cli, "gh_json", return_value={"permissions": {"issues": "write"}}):
            self.assertEqual(cli.plan_problems(ORG, "o-sheriff"), [])


class MergeModeInstallTests(unittest.TestCase):
    def run_merges(self, variables, choice=None, new=False):
        self.written, self.out = {}, io.StringIO()
        with mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: variables.get(name, "")), \
             mock.patch.object(cli, "set_variable", side_effect=lambda repo, name, value: self.written.__setitem__(name, value)), \
             mock.patch("sys.stdout", self.out):
            cli.ensure_merges(ORG, choice, new)
        return self.written

    def test_a_new_install_defaults_to_serial(self):
        self.assertEqual(self.run_merges({}, new=True), {"SHERIFF_MERGE_MODE": "serial"})
        self.assertIn("merges are serial", self.out.getvalue())

    def test_an_existing_value_is_kept_without_the_flag(self):
        for variables, new in (({"SHERIFF_MERGE_MODE": "bundle", "SHERIFF_VERSION_URL": "u"}, False), ({"SHERIFF_MERGE_MODE": "bundle"}, True), ({}, False)):
            with self.subTest(variables=variables, new=new):
                self.assertEqual(self.run_merges(variables, new=new), {})
        self.run_merges({"SHERIFF_MERGE_MODE": "Bundle", "SHERIFF_VERSION_URL": "u"})
        self.assertIn("merges are bundled: up to 5", self.out.getvalue())

    def test_the_flag_sets_the_mode(self):
        for variables, choice, new in (({}, "bundle", True), ({"SHERIFF_MERGE_MODE": "serial"}, "bundle", False), ({"SHERIFF_MERGE_MODE": "bundle"}, "serial", False)):
            with self.subTest(choice=choice, variables=variables):
                self.assertEqual(self.run_merges(variables, choice, new), {"SHERIFF_MERGE_MODE": choice})
                self.assertIn("merges are " + ("bundled" if choice == "bundle" else "serial"), self.out.getvalue())

    def test_install_takes_the_merges_option(self):
        with mock.patch.object(cli, "install", side_effect=lambda args: self.assertEqual(args.merges, "bundle")):
            cli.main(["install", "--merges", "bundle"])
        with mock.patch.object(cli, "install", side_effect=lambda args: self.assertIsNone(args.merges)):
            cli.main(["install"])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["install", "--merges", "parallel"])


class UpdatesTests(unittest.TestCase):
    INFO = {"repo": "o/r", "branch": "main"}

    def test_the_version_is_semantic(self):
        self.assertRegex(cli.VERSION, r"^\d+\.\d+\.\d+$")

    def test_pinning_replaces_every_sheriff_reference_and_its_note(self):
        text = (ROOT / "templates/sheriff.yml").read_text()
        pinned = cli.pin_template(text, "v1.2.3")
        self.assertEqual(pinned.count("@v1.2.3 " + cli.PINNED_NOTE), text.count("@v1 # zizmor"))
        self.assertNotIn("@v1 ", pinned)
        self.assertNotIn("follows Sheriff v1", pinned)
        self.assertEqual(cli.pin_template(text, ""), text)

    def test_the_installed_pin_is_read_from_the_workflow(self):
        text = (ROOT / "templates/sheriff.yml").read_text()
        for remote, expected in ((cli.pin_template(text, "v1.2.3"), "v1.2.3"), (text, ""), (None, "")):
            with self.subTest(expected=expected), mock.patch.object(cli, "remote_file", return_value=remote):
                self.assertEqual(cli.installed_pin(self.INFO), expected)

    def test_the_pin_follows_the_flag_and_otherwise_keeps_the_mode(self):
        found = mock.Mock(returncode=0)
        for choice, current, expected in (("auto", "v1.0.0", ""), ("pinned", "", "v" + cli.VERSION), (None, "v0.9.0", "v" + cli.VERSION), (None, "", "")):
            with self.subTest(choice=choice, current=current), mock.patch.object(cli, "installed_pin", return_value=current), \
                 mock.patch.object(cli.subprocess, "run", return_value=found), mock.patch("sys.stdout", io.StringIO()):
                self.assertEqual(cli.update_pin(self.INFO, choice), expected)
        with mock.patch.object(cli, "installed_pin", return_value=""), mock.patch.object(cli.subprocess, "run", return_value=mock.Mock(returncode=1)), \
             self.assertRaises(cli.SheriffError):
            cli.update_pin(self.INFO, "pinned")

    def wanted(self, pin, dependabot):
        out = io.StringIO()
        remote = lambda repo, path, ref: dependabot if path == cli.DEPENDABOT_PATH else None
        with mock.patch.object(cli, "wanted_trigger_files", return_value={"sheriff.yml": "x"}), mock.patch.object(cli, "remote_file", side_effect=remote), \
             mock.patch("sys.stdout", out):
            return cli.wanted_files(self.INFO, pin), out.getvalue()

    def test_a_pinned_install_adds_dependabot_only_when_it_is_missing(self):
        files, _ = self.wanted("", None)
        self.assertEqual(files, {".github/workflows/sheriff.yml": "x"})
        files, _ = self.wanted("v1.0.0", None)
        self.assertIn("package-ecosystem: github-actions", files[cli.DEPENDABOT_PATH])
        files, said = self.wanted("v1.0.0", "version: 2\nupdates:\n  - package-ecosystem: \"github-actions\"\n")
        self.assertNotIn(cli.DEPENDABOT_PATH, files)
        self.assertNotIn("!!", said)
        files, said = self.wanted("v1.0.0", "version: 2\nupdates:\n  - package-ecosystem: npm\n")
        self.assertNotIn(cli.DEPENDABOT_PATH, files)
        self.assertIn("!!  add a github-actions entry to .github/dependabot.yml", said)

    def notes(self, pin, latest, dependabot=None):
        release = mock.Mock(returncode=0 if latest else 1, stdout=latest + "\n")
        remote = lambda repo, path, ref: dependabot if path == cli.DEPENDABOT_PATH else None
        with mock.patch.object(cli.subprocess, "run", return_value=release), mock.patch.object(cli, "remote_file", side_effect=remote):
            return cli.update_notes(self.INFO, pin)

    def test_doctor_reports_the_versions_and_the_update_mode(self):
        notes, problems = self.notes("", "v" + cli.VERSION)
        self.assertEqual((notes, problems), (["ok  updates: auto, following v1 (gh sheriff v" + cli.VERSION + ")"], []))
        notes, _ = self.notes("", "v99.0.0")
        self.assertIn("!!  this gh sheriff is v" + cli.VERSION + "; the latest release is v99.0.0: run gh extension upgrade sheriff", notes)
        notes, problems = self.notes("v0.1.0", "v99.0.0", "updates:\n  - package-ecosystem: github-actions\n")
        self.assertIn("ok  updates: pinned to v0.1.0; the latest release is v99.0.0 (Dependabot proposes it)", notes)
        self.assertEqual(problems, [])
        _, problems = self.notes("v0.1.0", "", None)
        self.assertEqual(len(problems), 1)
        self.assertIn("Dependabot", problems[0])

    def test_trigger_files_count_as_current_only_with_dependabot_in_place_when_pinned(self):
        files = {".github/workflows/sheriff.yml": "x", cli.DEPENDABOT_PATH: cli.DEPENDABOT}
        for remote, expected in (({".github/workflows/sheriff.yml": "x"}, False), (files, True)):
            with self.subTest(expected=expected), mock.patch.object(cli, "wanted_files", return_value=files), \
                 mock.patch.object(cli, "remote_file", side_effect=lambda repo, path, ref: remote.get(path)):
                self.assertEqual(cli.trigger_files_current(self.INFO, "v1.0.0"), expected)

    def test_install_takes_the_updates_option(self):
        with mock.patch.object(cli, "install", side_effect=lambda args: self.assertEqual(args.updates, "pinned")):
            cli.main(["install", "--updates", "pinned"])
        with mock.patch.object(cli, "install", side_effect=lambda args: self.assertIsNone(args.updates)):
            cli.main(["install"])
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["install", "--updates", "nightly"])


class MergeModeDoctorTests(unittest.TestCase):
    def notes(self, variables):
        with mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: variables.get(name, "")):
            return cli.merge_notes("o/r", variables.get("SHERIFF_MERGE_MODE", ""))

    def warnings(self, variables):
        return [line for line in self.notes(variables) if line.startswith("!!")]

    def test_bundle_mode_without_a_production_reference_warns(self):
        warned = self.warnings({"SHERIFF_MERGE_MODE": "bundle", "SHERIFF_HEALTH_URL": "h"})
        self.assertEqual(len(warned), 1)
        self.assertIn("no production reference", warned[0])
        for reference in ("SHERIFF_VERSION_URL", "SHERIFF_DEPLOY_WORKFLOW"):
            with self.subTest(reference=reference):
                self.assertEqual(self.warnings({"SHERIFF_MERGE_MODE": "bundle", reference: "x"}), [])
        self.assertEqual(self.warnings({}), [])

    def test_the_mode_and_the_cap_are_reported(self):
        self.assertIn("merges are serial", self.notes({})[0])
        self.assertIn("merges are bundled: up to 3", self.notes({"SHERIFF_MERGE_MODE": "bundle", "SHERIFF_BUNDLE_MAX": "3", "SHERIFF_VERSION_URL": "u"})[0])

    def test_a_bad_bundle_max_warns_and_means_five(self):
        for value in ("0", "-1", "lots", "2.5"):
            with self.subTest(value=value):
                notes = self.notes({"SHERIFF_MERGE_MODE": "bundle", "SHERIFF_BUNDLE_MAX": value, "SHERIFF_VERSION_URL": "u"})
                self.assertIn("up to 5", notes[0])
                self.assertEqual([line for line in notes if line.startswith("!!") and "SHERIFF_BUNDLE_MAX" in line and "5" in line], notes[1:])
                self.assertEqual(len(notes), 2)

    def test_doctor_prints_the_merge_warning(self):
        variables = {"SHERIFF_MERGE_MODE": "bundle", "SHERIFF_APP_ID": "1", "SHERIFF_APP_SLUG": "o-sheriff"}
        policies = mock.Mock(returncode=0, stdout='["main"]')
        out = io.StringIO()
        with mock.patch.object(cli, "resolve_repo", return_value="o/r"), \
             mock.patch.object(cli, "repo_info", return_value=dict(ORG, branch="main", auto_merge=True)), \
             mock.patch.object(cli, "env_secret_names", return_value=set()), \
             mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: variables.get(name, "")), \
             mock.patch.object(cli.subprocess, "run", return_value=policies), \
             mock.patch.object(cli, "wanted_trigger_files", return_value={}), \
             mock.patch.object(cli, "installed_pin", return_value=""), \
             mock.patch.object(cli, "update_notes", return_value=(["ok  updates: auto, following v1"], [])), \
             mock.patch.object(cli, "gh_json", return_value=[]), \
             mock.patch("sys.stdout", out):
            cli.main(["doctor", "--no-work-state"])
        self.assertIn("!!  bundle merges have no production reference", out.getvalue())
        self.assertIn("ok  updates: auto, following v1", out.getvalue())


class ReadmeTests(unittest.TestCase):
    def test_the_readme_has_a_merges_section(self):
        text = (ROOT / "README.md").read_text()
        section = text[text.index("\n## Merges\n"):]
        section = section[:section.index("\n## ", 1)]
        for part in ("SHERIFF_MERGE_MODE", "SHERIFF_BUNDLE_MAX", "--merges bundle", "serial", "bundle full", "waiting for a bundle slot"):
            self.assertIn(part, section)


class DryRunTests(unittest.TestCase):
    def setUp(self):
        cli.DRY_RUN = True
        self.addCleanup(setattr, cli, "DRY_RUN", False)

    def test_writes_are_told_apart_from_reads(self):
        for args, stdin, expected in ((["api", "-X", "POST", "x"], None, True), (["api", "--method", "get", "x"], None, False), (["api", "repos/o/r"], None, False),
                                      (["api", "x", "-f", "a=b"], None, True), (["api", "graphql", "--input", "-"], '{"query": "mutation{x}"}', True),
                                      (["api", "graphql", "--input", "-"], '{"query": "query{x}"}', False), (["secret", "set", "K"], None, True),
                                      (["variable", "get", "V"], None, False), (["pr", "create"], None, True), (["workflow", "run", "w"], None, True),
                                      (["run", "list"], None, False)):
            with self.subTest(args=args):
                self.assertEqual(cli.writes(args, stdin), expected)

    def test_a_write_is_refused_before_anything_runs_and_reads_still_work(self):
        with mock.patch.object(cli.subprocess, "run", side_effect=AssertionError("ran")):
            with self.assertRaisesRegex(cli.SheriffError, "dry run"):
                cli.gh(["api", "-X", "PUT", "repos/o/r/rulesets/1"])
            with self.assertRaisesRegex(cli.SheriffError, "dry run"):
                cli.WORK.gql("mutation{x}")
        with mock.patch.object(cli.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="{}", stderr="")):
            self.assertEqual(cli.gh_json(["api", "repos/o/r"]), {})

    def test_variables_and_secrets_are_only_described(self):
        out = io.StringIO()
        with mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: {"A": "1"}.get(name, "")), \
                mock.patch.object(cli.subprocess, "run", side_effect=AssertionError("ran")), mock.patch("sys.stdout", out):
            cli.set_variable("o/r", "A", "1")
            cli.set_variable("o/r", "A", "2")
            cli.set_variable("o/r", "B", "x")
            cli.set_env_secret("o/r", "KEY", "secret-value")
        self.assertEqual(out.getvalue().splitlines(), ["would set A: 1 -> 2", "would set B: (unset) -> x",
                                                       "would store the secret KEY in the 'sheriff' environment"])
        self.assertNotIn("secret-value", out.getvalue())

    def test_the_trigger_files_pull_request_is_only_described(self):
        out = io.StringIO()
        with mock.patch.object(cli, "wanted_files", lambda info, pin: {".github/workflows/sheriff.yml": "new"}), \
                mock.patch.object(cli, "remote_file", lambda repo, path, ref: "old"), mock.patch("sys.stdout", out):
            self.assertIsNone(cli.ensure_trigger_files({"repo": "o/r", "branch": "main"}))
        self.assertIn("would open the pull request 'Install Sheriff' with .github/workflows/sheriff.yml", out.getvalue())

    def test_the_first_sync_preview_counts_moves_reopens_and_closes(self):
        result = {"changes": [{"to": "Released", "open": False, "why": cli.WORK.REVERT_WHY}, {"to": "Verified", "open": True}, {"to": "Candidate", "open": True}]}
        out = io.StringIO()
        with mock.patch.object(cli.WORK, "use_repo", lambda repo: repo), mock.patch.object(cli.WORK, "sync", lambda apply: result), mock.patch("sys.stdout", out):
            cli.sync_preview("o/r", "2026-11-25T00:00:00Z", "r work")
        self.assertIn("next sync would move 3 task(s), reopen 1 and close 1", out.getvalue())
        self.assertEqual(cli.WORK.VARIABLES["SHERIFF_WORK_STATE_SINCE"], "2026-11-25T00:00:00Z")


class RulesetUpdateTests(unittest.TestCase):
    def run_ruleset(self, current, create=True, dry=False, strict=None):
        calls, out = [], io.StringIO()
        self.payload = None
        wanted = cli.build_ruleset({}, 42)

        def fake(args, stdin=None):
            calls.append(args[:3])
            if stdin:
                self.payload = json.loads(stdin)
            if args == ["api", "repos/o/r/rulesets"]:
                return [{"id": 7, "name": "Sheriff"}] if current is not None else []
            if args == ["api", "repos/o/r/rulesets/7"]:
                return current
            return {"id": 8}
        cli.DRY_RUN = dry
        self.addCleanup(setattr, cli, "DRY_RUN", False)
        with mock.patch.object(cli, "gh_json", fake), mock.patch.object(cli, "existing_required_checks", lambda repo, branch: {}), mock.patch("sys.stdout", out):
            cli.ensure_ruleset({"repo": "o/r", "branch": "main", "strict_checks": strict}, 42, True, create)
        return [call for call in calls if "-X" in call], wanted, out.getvalue()

    def test_a_current_ruleset_is_not_rewritten(self):
        wanted = cli.build_ruleset({}, 42)
        current = dict(wanted, id=7, source="o/r", rules=[dict(rule, extra=1) for rule in wanted["rules"]])
        self.assertEqual(self.run_ruleset(current)[0], [])

    def test_an_outdated_ruleset_is_rewritten_unless_dry(self):
        outdated = dict(cli.build_ruleset({}, 41), id=7)
        self.assertEqual(self.run_ruleset(outdated)[0], [["api", "-X", "PUT"]])
        writes, _, out = self.run_ruleset(outdated, dry=True)
        self.assertEqual((writes, "would rewrite the 'Sheriff' ruleset" in out), ([], True))

    def test_update_never_creates_a_missing_ruleset(self):
        writes, _, out = self.run_ruleset(None, create=False)
        self.assertEqual((writes, "gh sheriff install creates it" in out), ([], True))

    def test_strict_on_creation_pins_ci_and_survives_update_without_flags(self):
        self.assertEqual(self.run_ruleset(None, strict="Build")[0], [["api", "-X", "POST"]])
        current = self.payload
        self.assertEqual(current, cli.build_ruleset({"Build": 15368}, 42, True))
        self.assertEqual(self.run_ruleset(current, create=False)[0], [])

    def test_tightening_checks_keeps_reviews_and_existing_rules(self):
        current = cli.build_ruleset({"Build": 15368}, 42)
        current["rules"][2]["parameters"]["required_approving_review_count"] = 2
        current["rules"].append(dict(type="required_signatures"))
        self.assertFalse(self.run_ruleset(current, strict="", dry=True)[0])
        self.run_ruleset(current, strict="")
        current["rules"][3]["parameters"]["strict_required_status_checks_policy"] = True
        self.assertEqual(self.payload, current)
        with self.assertRaises(cli.SheriffError):
            self.run_ruleset(cli.build_ruleset({"Build": 12}, 42), strict="Build")


class WorkStateSwitchTests(unittest.TestCase):
    def switch(self, variables, explicit=None):
        written = {}
        with mock.patch.object(cli, "repo_variable", side_effect=lambda repo, name: variables.get(name, "")), \
                mock.patch.object(cli, "set_variable", side_effect=lambda repo, name, value: written.__setitem__(name, value)), \
                mock.patch.object(cli, "ensure_work_state", lambda info, title, wait: True), mock.patch.object(cli.time, "strftime", lambda fmt, at: "NOW"), \
                mock.patch("sys.stdout", io.StringIO()):
            cli.turn_on_work_state(ORG, explicit, False)
        return written

    def test_turning_on_starts_a_fresh_cutoff_and_saves_the_board(self):
        self.assertEqual(self.switch({"SHERIFF_WORK_STATE": "off", "SHERIFF_WORK_STATE_SINCE": "OLD"}, "Team board"),
                         {"SHERIFF_PROJECT": "Team board", "SHERIFF_WORK_STATE_SINCE": "NOW", "SHERIFF_WORK_STATE": "on"})

    def test_work_state_already_on_keeps_its_cutoff_or_fills_a_missing_one(self):
        self.assertEqual(self.switch({"SHERIFF_WORK_STATE": "on", "SHERIFF_WORK_STATE_SINCE": "OLD", "SHERIFF_PROJECT": "B"}, "B"), {})
        self.assertEqual(self.switch({"SHERIFF_WORK_STATE": "on"}), {"SHERIFF_WORK_STATE_SINCE": "NOW"})


class UpdateCommandTests(unittest.TestCase):
    def update(self, variables, *flags, failing=False):
        calls, written, out = [], {}, io.StringIO()
        refused = {name: mock.Mock(side_effect=AssertionError(name + " must not run")) for name in
                   ("ensure_environment", "ensure_gate_app", "ensure_secrets", "choose_reviewers", "ensure_planning", "ensure_merges", "first_run", "ensure_auto_merge")}
        patches = dict(refused, repo_info=lambda repo: {"repo": "o/r", "owner": "o", "kind": "Organization", "branch": "main", "admin": True},
                       repo_variable=lambda repo, name: variables.get(name, ""), set_variable=lambda repo, name, value: written.__setitem__(name, value),
                       update_pin=lambda info, choice: calls.append(("pin", choice)) or "",
                       ensure_trigger_files=lambda info, wait_merge=True, pin="": calls.append(("files", pin)),
                       ensure_ruleset=lambda info, app_id, assume_yes=False, create=True: calls.append(("ruleset", app_id, create)),
                       turn_on_work_state=lambda info, explicit, wait: calls.append(("work state", explicit)) or not failing)
        with mock.patch.multiple(cli, **patches), mock.patch("sys.stdout", out):
            code = cli.main(["update", "--repo", "o/r"] + list(flags))
        return code, calls, written, out.getvalue()

    def test_a_repository_without_sheriff_is_sent_to_install(self):
        code, calls, written, out = self.update({})
        self.assertEqual((code, calls, written), (1, [], {}))
        self.assertIn("run gh sheriff install", out)

    def test_update_refreshes_files_and_ruleset_and_keeps_work_state_as_it_is(self):
        installed = {"SHERIFF_APP_SLUG": "o-sheriff", "SHERIFF_APP_ID": "42"}
        code, calls, written, out = self.update(installed)
        self.assertEqual((code, calls, written), (0, [("pin", None), ("files", ""), ("ruleset", 42, False)], {}))
        self.assertIn("update --work-state on turns it on", out)
        self.assertEqual(self.update(dict(installed, SHERIFF_WORK_STATE="on"))[1][-1], ("work state", None))

    def test_work_state_is_switched_only_when_asked(self):
        installed = {"SHERIFF_APP_SLUG": "o-sheriff", "SHERIFF_APP_ID": "42"}
        self.assertEqual(self.update(installed, "--work-state", "on", "--project-name", "Team board")[1][-1], ("work state", "Team board"))
        self.assertEqual(self.update(dict(installed, SHERIFF_WORK_STATE="on"), "--work-state", "off")[2], {"SHERIFF_WORK_STATE": "off"})

    def test_dry_run_is_switched_on_for_the_command_and_off_afterwards(self):
        seen = []
        with mock.patch.object(cli, "update", side_effect=lambda args: seen.append(cli.DRY_RUN)):
            cli.main(["update", "--dry-run"])
        with mock.patch.object(cli, "install", side_effect=lambda args: seen.append(cli.DRY_RUN)):
            cli.main(["install"])
        self.assertEqual(seen, [True, False])


class PersonalInstallTests(unittest.TestCase):
    def exercise(self, command, variables, *flags):
        steps = {name: mock.Mock(return_value=(42, None) if name == "ensure_gate_app" else set()) for name in
                 ("ensure_environment", "ensure_gate_app", "ensure_installed", "ensure_secrets", "ensure_merges",
                  "ensure_trigger_files", "ensure_auto_merge", "first_run", "ensure_ruleset", "turn_on_work_state")}
        steps["turn_on_work_state"].return_value = True
        info = dict(repo="o/r", owner="o", kind="Organization", branch="main", id=42, admin=True)
        output = io.StringIO()
        with mock.patch.multiple(cli, **steps, repo_info=lambda repo: info,
                                 repo_variable=lambda repo, name: variables.get(name, ""), update_pin=lambda info, choice: "",
                                 ensure_planning=lambda *args: {"CLAUDE_CODE_OAUTH_TOKEN"},
                                 gh=mock.Mock(side_effect=AssertionError("unexpected network call")),
                                 set_variable=lambda repo, name, value: variables.update({name: value})), \
                mock.patch("sys.stdout", output):
            code = cli.main([command, "--repo", "o/r", "--first-pass", "opencode:cheap", *flags])
        return code, steps, output.getvalue()

    def test_personal_install_skips_provider_setup_and_survives_reinstall_and_models(self):
        variables = {}
        for command, flags in [("install", ["--personal"]), ("install", []), ("models", [])]:
            with self.subTest(command=command, flags=flags):
                code, steps, message = self.exercise(command, variables, *flags)
                self.assertEqual(code, 0)
                self.assertEqual(variables["SHERIFF_PERSONAL"], "on")
                self.assertEqual(variables["SHERIFF_FIRST_PASS"], "opencode:cheap")
                self.assertEqual(variables["SHERIFF_REVIEW_MODEL"], cli.DEFAULT_FINAL)
                steps["ensure_secrets"].assert_not_called()
                self.assertIn("SHERIFF_RUNS_ON", message)
                if command == "install":
                    steps["ensure_gate_app"].assert_called_once()
                    steps["first_run"].assert_called_once()
                    self.assertIn("account add --repo-id 42", message)

    def test_personal_install_defers_required_checks_until_runner_is_configured(self):
        variables = {}
        for flags in [("--personal", "--yes"), ("--yes",), ("--dry-run",)]:
            code, steps, message = self.exercise("install", variables, *flags)
            self.assertEqual(code, 0)
            steps["ensure_ruleset"].assert_not_called()
            self.assertIn("run gh sheriff install again", message)
            self.assertIn("SHERIFF_RUNS_ON", message)
        variables["SHERIFF_RUNS_ON"] = "isolated"
        code, steps, _ = self.exercise("install", variables, "--yes")
        self.assertEqual(code, 0)
        steps["ensure_ruleset"].assert_called_once()

    def test_new_install_requires_a_choice_before_any_writes(self):
        self.addCleanup(setattr, cli, "DRY_RUN", False)
        for flags in [[], ["--yes"], ["--dry-run"], ["--rotate-secrets"]]:
            variables = {}
            with self.subTest(flags=flags), mock.patch("sys.stdin.isatty", return_value="--yes" in flags), \
                    mock.patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                code, steps, message = self.exercise("install", variables, *flags)
                self.assertEqual(code, 1)
                self.assertIn("--personal", message)
                self.assertIn("--shared", message)
                self.assertEqual(variables, {})
                for step in steps.values():
                    step.assert_not_called()

    def test_prompt_has_no_default_and_records_both_choices(self):
        for answer, mode in [("1", "on"), ("2", "off")]:
            variables = {}
            with self.subTest(answer=answer), mock.patch("sys.stdin.isatty", return_value=True), \
                    mock.patch("builtins.input", side_effect=["", "unknown", answer]) as ask:
                code, steps, message = self.exercise("install", variables, "--review-model", "claude:final")
                self.assertEqual(code, 0)
                self.assertIn("Who pays", message)
                self.assertEqual(ask.call_count, 3)
                self.assertEqual(variables["SHERIFF_PERSONAL"], mode)
                self.assertEqual(steps["ensure_secrets"].call_count, int(mode == "off"))

    def test_cancelled_choice_makes_no_changes(self):
        variables = {}
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", side_effect=EOFError):
            code, steps, _ = self.exercise("install", variables)
        self.assertEqual(code, 1)
        self.assertEqual(variables, {})
        steps["ensure_environment"].assert_not_called()

    def test_explicit_flags_and_reinstalls_skip_the_billing_prompt(self):
        for initial, flags, shared in [({}, ["--shared"], True), ({}, ["--personal"], False),
                                       ({"SHERIFF_APP_SLUG": "o-sheriff"}, [], True),
                                       ({"SHERIFF_PERSONAL": "off"}, [], True), ({"SHERIFF_PERSONAL": "on"}, [], False)]:
            with self.subTest(initial=initial, flags=flags), mock.patch("sys.stdin.isatty", return_value=True), \
                    mock.patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
                code, steps, _ = self.exercise("install", initial, "--review-model", "claude:final", *flags)
                self.assertEqual(code, 0)
                self.assertEqual(steps["ensure_secrets"].called, shared)

    def test_conflicting_flags_rejected_before_install(self):
        with mock.patch("sys.stderr", io.StringIO()), mock.patch.object(cli, "install") as install, self.assertRaises(SystemExit):
            cli.main(["install", "--personal", "--shared"])
        install.assert_not_called()

    def test_repository_billing_still_installs_both_provider_secrets(self):
        variables = {}
        for command, flags in [("install", ["--shared", "--yes"]), ("models", [])]:
            code, steps, _ = self.exercise(command, variables, *flags)
            self.assertEqual(variables["SHERIFF_PERSONAL"], "off")
            self.assertEqual(code, 0)
            self.assertEqual(steps["ensure_secrets"].call_args.args[1], ["CLAUDE_CODE_OAUTH_TOKEN", "OPENCODE_API_KEY"])
            if command == "install":
                steps["ensure_ruleset"].assert_called_once()

    def test_invalid_mode_and_personal_rotation_rejected_before_writes(self):
        for command, mode, flags in [("install", "maybe", []), ("install", "", ["--personal", "--rotate-secrets"]),
                                     ("models", "on", ["--rotate-secrets"]), ("install", "on", ["--shared"])]:
            variables = {"SHERIFF_PERSONAL": mode}
            code, steps, _ = self.exercise(command, variables, *flags)
            self.assertEqual(code, 1)
            self.assertEqual(variables, {"SHERIFF_PERSONAL": mode})
            steps["ensure_environment"].assert_not_called()
            steps["ensure_secrets"].assert_not_called()

    def test_billing_read_errors_do_not_select_repository_credentials(self):
        with mock.patch.object(cli, "gh_json", side_effect=cli.SheriffError("unable to read variables")), self.assertRaises(cli.SheriffError):
            cli.repo_variable("o/r", "SHERIFF_PERSONAL")
        pages = [{"variables": []}, {"variables": [{"name": "SHERIFF_PERSONAL", "value": "on"}]}]
        with mock.patch.object(cli, "gh_json", return_value=pages):
            self.assertEqual(cli.repo_variable("o/r", "SHERIFF_PERSONAL"), "on")

    def test_upgrade_an_old_workflow_before_switching_billing(self):
        variables = {"SHERIFF_APP_SLUG": "o-sheriff"}
        with mock.patch.object(cli, "installed_pin", return_value=""), mock.patch.object(cli, "trigger_files_current", return_value=False):
            code, steps, message = self.exercise("install", variables, "--personal")
        self.assertEqual(code, 1)
        self.assertIn("gh sheriff update", message)
        self.assertNotIn("SHERIFF_PERSONAL", variables)
        steps["ensure_environment"].assert_not_called()

    def test_personal_dry_run_changes_nothing(self):
        out = io.StringIO()
        self.addCleanup(setattr, cli, "DRY_RUN", False)
        with mock.patch.object(cli, "DRY_RUN", True), mock.patch.object(cli, "repo_variable", return_value=""), \
                mock.patch.object(cli, "gh") as run, mock.patch("sys.stdout", out):
            args = mock.Mock(billing="personal", rotate_secrets=False)
            self.assertTrue(cli.personal_mode({"repo": "o/r"}, args, new=True))
            self.assertIn("would set SHERIFF_PERSONAL", out.getvalue())
            run.assert_not_called()


class AccountCommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name)
        patch = mock.patch.object(cli.PLAN.accounts, "CONFIG", self.root)
        patch.start()
        self.addCleanup(patch.stop)
        self.ref = "11111111-2222-3333-4444-555555555555"

    def account(self, *args, status=0):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch.object(cli.subprocess, "run", side_effect=AssertionError("unexpected vault call")):
            code = cli.main(["account", *args])
        self.assertEqual(code, status, out.getvalue())
        self.assertNotIn(self.ref, out.getvalue())
        return out.getvalue()

    def test_add_and_inspect_accounts_per_repository(self):
        for repo in ["42", "43"]:
            self.account("add", "--repo-id", repo, "--user-id", "11", "--claude-item", self.ref,
                         "--first-pass", "", "--plan-model", "claude:planner", "--review-model", "claude:final",
                         *(["--auto-plan"] if repo == "42" else []))
            data = json.loads((self.root / (repo + ".json")).read_text())
            self.assertEqual(data["11"]["auto_plan"], repo == "42")
            self.assertEqual(data["11"]["claude"], self.ref)
            text = self.account("list", "--repo-id", repo)
            self.assertIn("providers=claude", text)
            self.assertIn("plan=claude:planner first=off final=claude:final", text)

    def test_advisor_registration(self):
        spec = "claude:claude-opus-5-5+fable"
        self.account("add", "--repo-id", "42", "--user-id", "11", "--claude-item", self.ref,
                     "--plan-model", spec, "--review-model", spec, "--first-pass", "claude:claude-sonnet-5-5")
        text = self.account("list", "--repo-id", "42")
        self.assertIn("plan=" + spec + " first=claude:claude-sonnet-5-5 final=" + spec, text)

    def test_add_preserves_existing_mapping_and_rejects_shared_or_invalid_items(self):
        add = ["add", "--repo-id", "42", "--user-id"]
        self.account(*add, "11", "--claude-item", self.ref)
        path = self.root / "42.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.chmod(0o640)
        original = path.read_bytes()
        for user, item, flags in [("11", self.ref, []), ("22", self.ref, []), ("22", "invalid", []),
                                  ("22", self.ref, ["--first-pass", "opencode:cheap"]), ("22", self.ref, ["--review-model", ""]),
                                  ("22", self.ref, ["--plan-model", "bogus:model"]), ("../33", self.ref, [])]:
            self.account(*add, user, "--claude-item", item, *flags, status=1)
            self.assertEqual(path.read_bytes(), original)
        self.account("list", "--repo-id", "../42", status=1)
        self.account(*add, "22", "--claude-item", self.ref.replace("1", "2"))
        self.assertEqual(set(json.loads(path.read_text())), {"11", "22"})
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)


class InstallWorkStateTests(unittest.TestCase):
    def test_a_rerun_never_turns_work_state_on_for_an_existing_install(self):
        for variables, expected in (({"SHERIFF_APP_SLUG": "o-sheriff"}, []), ({"SHERIFF_APP_SLUG": "o-sheriff", "SHERIFF_WORK_STATE": "on"}, [None]), ({}, [None])):
            with self.subTest(variables=variables):
                turned = []
                steps = {name: mock.Mock(return_value=(42, None) if name == "ensure_gate_app" else set()) for name in
                         ("ensure_environment", "ensure_gate_app", "ensure_installed", "ensure_secrets", "choose_reviewers", "ensure_planning", "ensure_merges",
                          "ensure_trigger_files", "ensure_auto_merge", "first_run", "ensure_ruleset", "set_variable")}
                with mock.patch.multiple(cli, **steps, repo_info=lambda repo: {"repo": "o/r", "owner": "o", "kind": "Organization", "branch": "main", "admin": True},
                                         repo_variable=lambda repo, name: variables.get(name, ""), update_pin=lambda info, choice: "",
                                         turn_on_work_state=lambda info, explicit, wait: turned.append(explicit)), mock.patch("sys.stdout", io.StringIO()):
                    cli.main(["install", "--repo", "o/r", "--shared", "--yes"])
                self.assertEqual(turned, expected)


class BoardItemsTests(unittest.TestCase):
    def test_only_open_tasks_missing_from_the_board_are_added(self):
        added, out = [], io.StringIO()
        items = [{"id": "A", "stage": None, "node": "N1"}, {"id": "B", "stage": "Candidate", "node": "N2"}, {"id": None, "stage": None, "node": "N3"}]
        with mock.patch.multiple(cli, ensure_issue_fields=lambda info: repository(ALL_FIELDS), ensure_project=lambda info, title, repo: {"id": "P", "url": "u"},
                                 wait_for_auto_add=lambda info, project, wait: True), \
                mock.patch.multiple(cli.WORK, use_repo=lambda repo: repo, board_issues=lambda board: {"N1"}, issues=lambda state="OPEN", pages=0: items,
                                    add_to_board=lambda board, tasks: added.extend(tasks) or len(tasks)), mock.patch("sys.stdout", out):
            self.assertTrue(cli.ensure_work_state(ORG, "r work"))
        self.assertEqual([item["id"] for item in added], ["B"])


class ReviewFindingTests(unittest.TestCase):
    def test_tag_named_main_is_not_a_branch_policy(self):
        current = {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
        policies = {"branch_policies": [{"id": 2, "name": "main", "type": "tag"}]}
        with mock.patch.object(cli, "gh_status", return_value=True), mock.patch.object(cli, "DRY_RUN", True), \
                mock.patch.object(cli, "gh_json", side_effect=[current, [policies]]), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cli.ensure_environment({"repo": "o/r", "branch": "main"})
        self.assertIn("remove the tag policy 'main'", out.getvalue())
        self.assertIn("limit the 'sheriff' environment to main", out.getvalue())

    def test_unreadable_policies_block_install(self):
        current = {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
        with mock.patch.object(cli, "gh_status", return_value=True), mock.patch.object(cli, "DRY_RUN", True), \
                mock.patch.object(cli, "gh_json", side_effect=[current, cli.SheriffError("403")]), self.assertRaises(cli.SheriffError):
            cli.ensure_environment({"repo": "o/r", "branch": "main"})

    def test_a_pinned_install_uses_its_own_release_template(self):
        with mock.patch.object(cli, "remote_file", return_value="pinned") as remote, \
                mock.patch.object(cli, "pr_workflow_names", return_value=[]), mock.patch.object(cli, "required_contexts"), mock.patch("builtins.print"):
            cli.wanted_trigger_files({"repo": "o/r", "branch": "main"}, "v1.1.0")
        self.assertEqual({call.args[2] for call in remote.call_args_list}, {"v1.1.0"})

    def test_first_run_follows_the_dispatched_run_even_with_other_events(self):
        with mock.patch.object(cli, "gh", return_value="https://github.com/o/r/actions/runs/44\n"), \
                mock.patch.object(cli, "run_ids", side_effect=[set(), {44, 99}]), \
                mock.patch.object(cli, "gh_json", return_value={"status": "completed", "conclusion": "success"}) as read, mock.patch("builtins.print"):
            cli.first_run({"repo": "o/r", "branch": "main"})
        self.assertEqual(read.call_args.args[0][2], "44")

    def test_a_graphql_read_naming_mutation_is_not_a_write(self):
        read = json.dumps({"query": 'query{repository(owner:"mutation-testing",name:"mutation"){id}}'})
        self.assertFalse(cli.writes(["api", "graphql", "--input", "-"], read))
        self.assertTrue(cli.writes(["api", "graphql", "--input", "-"], json.dumps({"query": "  mutation($id:ID!){x}"})))
        self.assertTrue(cli.writes(["api", "graphql", "-f", "query=mutation{x}"]))
        self.assertFalse(cli.writes(["api", "graphql", "-f", "query=query{mutation:viewer{login}}"]))

    def test_a_retried_first_install_still_counts_as_new_because_the_slug_is_written_last(self):
        order = []
        steps = {name: mock.Mock(return_value=(42, None) if name == "ensure_gate_app" else set()) for name in
                 ("ensure_environment", "ensure_gate_app", "ensure_installed", "ensure_secrets", "choose_reviewers", "ensure_planning", "ensure_merges",
                  "ensure_trigger_files", "ensure_auto_merge", "first_run", "ensure_ruleset")}
        with mock.patch.multiple(cli, **steps, repo_info=lambda repo: {"repo": "o/r", "owner": "o", "kind": "Organization", "branch": "main", "admin": True},
                                 repo_variable=lambda repo, name: "", update_pin=lambda info, choice: "",
                                 set_variable=lambda repo, name, value: order.append(name),
                                 turn_on_work_state=lambda info, explicit, wait: order.append("work state") or True), mock.patch("sys.stdout", io.StringIO()):
            cli.main(["install", "--repo", "o/r", "--shared", "--yes"])
        self.assertEqual(order[-2:], ["work state", "SHERIFF_APP_SLUG"])

    def test_an_incomplete_work_state_setup_is_not_reported_as_done(self):
        out = io.StringIO()
        with mock.patch.multiple(cli, repo_variable=lambda repo, name: "on" if name == "SHERIFF_WORK_STATE" else "", ensure_work_state=lambda info, title, wait: False,
                                 set_variable=mock.Mock(side_effect=AssertionError("no write"))), mock.patch("sys.stdout", out):
            self.assertFalse(cli.turn_on_work_state(ORG, None, False))
        self.assertIn("work state stays on, but its setup is incomplete", out.getvalue())
        code, _, _, text = UpdateCommandTests.update(self, {"SHERIFF_APP_SLUG": "s", "SHERIFF_APP_ID": "42", "SHERIFF_WORK_STATE": "on"}, failing=True)
        self.assertEqual((code, "Done" in text), (1, False))

    def test_messages_say_what_would_happen_and_warn_about_an_unused_board(self):
        installed = {"SHERIFF_APP_SLUG": "s", "SHERIFF_APP_ID": "42"}
        cli.DRY_RUN = True
        self.addCleanup(setattr, cli, "DRY_RUN", False)
        _, _, _, text = UpdateCommandTests.update(self, dict(installed, SHERIFF_WORK_STATE="on"), "--work-state", "off", "--project-name", "B", "--dry-run")
        self.assertNotIn("ok  work state is off", text)
        self.assertIn("--project-name has no effect", text)

    def test_a_dry_run_lists_the_branch_policies_an_existing_environment_would_lose(self):
        out = io.StringIO()
        current = {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
        policies = {"branch_policies": [{"id": 1, "name": "main", "type": "branch"}, {"id": 2, "name": "release/*", "type": "branch"}]}
        cli.DRY_RUN = True
        self.addCleanup(setattr, cli, "DRY_RUN", False)
        with mock.patch.object(cli, "gh_status", lambda args: True), mock.patch.object(cli, "gh_json", lambda args, stdin=None: [policies] if args[-1].endswith("policies") else current), \
                mock.patch("sys.stdout", out):
            cli.ensure_environment({"repo": "o/r", "branch": "main"})
        self.assertEqual(out.getvalue().splitlines(), ["would remove the branch policy 'release/*' from the 'sheriff' environment"])

    def test_a_differently_configured_environment_still_has_its_policies_read(self):
        out = io.StringIO()
        policies = {"branch_policies": [{"id": 2, "name": "dev", "type": "branch"}]}
        cli.DRY_RUN = True
        self.addCleanup(setattr, cli, "DRY_RUN", False)
        with mock.patch.object(cli, "gh_status", lambda args: True), \
                mock.patch.object(cli, "gh_json", lambda args, stdin=None: [policies] if args[-1].endswith("policies") else {"deployment_branch_policy": None}), \
                mock.patch("sys.stdout", out):
            cli.ensure_environment({"repo": "o/r", "branch": "main"})
        self.assertIn("would remove the branch policy 'dev'", out.getvalue())
        self.assertNotIn("ok  environment", out.getvalue())

    def test_a_different_integration_id_on_a_required_check_rewrites_the_ruleset(self):
        wanted = cli.build_ruleset({"Lint": None}, 42)
        current = cli.build_ruleset({"Lint": 5}, 42)
        self.assertFalse(cli.ruleset_current(current, wanted))
        self.assertTrue(cli.ruleset_current(cli.build_ruleset({"Lint": None}, 42), wanted))

    def test_update_by_a_non_admin_says_so(self):
        out = io.StringIO()
        with mock.patch.multiple(cli, repo_info=lambda repo: {"repo": "o/r", "owner": "o", "kind": "User", "branch": "main", "admin": False},
                                 repo_variable=lambda repo, name: ""), mock.patch("sys.stdout", out):
            self.assertEqual(cli.main(["update", "--repo", "o/r"]), 1)
        self.assertIn("needs admin rights", out.getvalue())


if __name__ == "__main__":
    unittest.main()
