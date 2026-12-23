#!/usr/bin/env python3
import importlib.util
import json
import pathlib
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("reviewers", ROOT / "scripts/reviewers.py")
reviewers = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reviewers)


class SpecTests(unittest.TestCase):
    def test_provider_and_model_are_parsed_and_a_bare_model_means_claude(self):
        self.assertEqual(reviewers.parse_spec("opencode:opencode-go/deepseek-v4.1-flash"), ("opencode", "opencode-go/deepseek-v4.1-flash"))
        self.assertEqual(reviewers.parse_spec("claude-haiku-5-5"), ("claude", "claude-haiku-5-5"))
        self.assertIsNone(reviewers.parse_spec(""))
        for bad in ("gemini:x", "claude:", "claude:two words"):
            with self.subTest(bad=bad), self.assertRaises(reviewers.ReviewerError):
                reviewers.parse_spec(bad)


class OutputTests(unittest.TestCase):
    def test_chatgpt_uses_only_openai_in_the_read_only_opencode_agent(self):
        def finish(command, *, env, **kwargs):
            self.assertEqual(command[command.index("--model") + 1], "openai/gpt-6-luna")
            self.assertEqual(command[command.index("--agent") + 1], "sheriff-review")
            self.assertNotIn("fixture", " ".join(command))
            self.assertEqual(env["OPENCODE_AUTH_CONTENT"], "fixture")
            self.assertNotIn("OPENCODE_API_KEY", env)
            self.assertEqual(env["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
            config = pathlib.Path(env["OPENCODE_CONFIG"]).read_text()
            self.assertNotIn("fixture", config)
            self.assertEqual(json.loads(config), dict(reviewers.opencode_config(), enabled_providers=["openai"]))
            return mock.Mock(returncode=0, stdout='{"type":"text","part":{"text":"ok"}}\n{"type":"step_finish"}')

        spec = ("chatgpt", "gpt-6-luna")
        with self.assertRaises(reviewers.ReviewerError):
            reviewers.parse_spec(":".join(spec))
        with mock.patch.object(reviewers.subprocess, "run", side_effect=finish):
            with self.assertRaises(reviewers.ReviewerError):
                reviewers.run(spec, "prompt", ".", {"OPENCODE_API_KEY": "unused"})
            result = reviewers.run(spec, "prompt", ".", {"OPENCODE_AUTH_CONTENT": "fixture", "OPENCODE_API_KEY": "unused"})
            self.assertEqual((result["provider"], result["model"]), spec)

    def test_failed_process_cannot_supply_a_result_even_with_valid_output(self):
        outputs = {"claude": json.dumps({"result": "VERDICT: CLEAN"}),
                   "opencode": '\n'.join([json.dumps({"type": "text", "part": {"text": "VERDICT: CLEAN"}}),
                                         json.dumps({"type": "step_finish"})])}
        for provider, stdout in outputs.items():
            env = {reviewers.SECRETS[provider]: "fixture"}
            failed = mock.Mock(returncode=1, stdout=stdout, stderr="private diagnostic")
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as folder, \
                    mock.patch.object(tempfile, "tempdir", folder), \
                    mock.patch.object(reviewers.subprocess, "run", return_value=failed):
                with self.assertRaises(reviewers.ReviewerError) as error:
                    reviewers.run((provider, "model"), "prompt", folder, env)
                self.assertNotIn("private diagnostic", str(error.exception))
                self.assertEqual(list(pathlib.Path(folder).iterdir()), [])

    def test_successful_opencode_run_removes_its_private_state(self):
        def finish(command, *, env, **kwargs):
            self.assertTrue(pathlib.Path(env["OPENCODE_CONFIG"]).is_file())
            data = pathlib.Path(env["XDG_DATA_HOME"])
            data.mkdir()
            (data / "session").write_text("fixture")
            return mock.Mock(returncode=0, stdout='{"type":"text","part":{"text":"ok"}}\n{"type":"step_finish"}')

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(tempfile, "tempdir", folder), \
                mock.patch.object(reviewers.subprocess, "run", side_effect=finish):
            result = reviewers.run(("opencode", "model"), "prompt", folder, {"OPENCODE_API_KEY": "fixture"})
            self.assertEqual(result["text"], "ok")
            self.assertEqual(list(pathlib.Path(folder).iterdir()), [])

    def test_claude_result_and_usage(self):
        raw = json.dumps({"result": "ok\nVERDICT: CLEAN", "is_error": False, "total_cost_usd": 0.5,
                          "modelUsage": {"claude-opus-5-5": {"inputTokens": 3, "outputTokens": 4, "cacheReadInputTokens": 5,
                                                             "cacheCreationInputTokens": 6, "thinkingTokens": 7}}})
        text, usage = reviewers.claude_result(raw)
        self.assertEqual(text, "ok\nVERDICT: CLEAN")
        self.assertEqual(usage, {"input": 3, "cache_read": 5, "cache_write": 6, "output": 4, "reasoning": 7, "cost_usd": 0.5})

    def test_opencode_takes_the_last_real_step_and_sums_every_step(self):
        events = [{"type": "step_start", "part": {}}, {"type": "text", "part": {"text": "draft"}},
                  {"type": "step_finish", "part": {"tokens": {"input": 10, "output": 2, "reasoning": 1, "cache": {"read": 3, "write": 0}}, "cost": 0.01}},
                  {"type": "text", "part": {"text": "Continue if you have next steps", "synthetic": True}},
                  {"type": "step_start", "part": {}}, {"type": "text", "part": {"text": "final\nVERDICT: BLOCKED"}},
                  {"type": "step_finish", "part": {"tokens": {"input": 5, "output": 1, "reasoning": 0, "cache": {"read": 0, "write": 4}}, "cost": 0.02}}]
        text, usage = reviewers.opencode_result("\n".join(json.dumps(e) for e in events) + "\nnot json\n")
        self.assertEqual(text, "final\nVERDICT: BLOCKED")
        self.assertEqual((usage["input"], usage["output"], usage["cache_read"], usage["cache_write"]), (15, 3, 3, 4))
        self.assertAlmostEqual(usage["cost_usd"], 0.03)

    def test_empty_output_is_an_error(self):
        with self.assertRaises(reviewers.ReviewerError):
            reviewers.opencode_result("")
        with self.assertRaises(reviewers.ReviewerError):
            reviewers.claude_result(json.dumps({"result": "", "is_error": True}))

    def test_empty_steps_keep_only_known_reasons_and_aggregate_usage(self):
        events = [{"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {"input": 5}}},
                  {"type": "step_start"}, {"type": "text", "part": {"text": "  "}},
                  {"type": "step_finish", "part": {"reason": "content_filter", "tokens": {"input": 7, "reasoning": 3}}}]
        for reason, expected in (("content_filter", "content_filter"), ("private-data", "unknown")):
            events[-1]["part"]["reason"] = reason
            with self.assertRaises(reviewers.EmptyResult) as caught:
                reviewers.opencode_result("\n".join(map(json.dumps, events)))
            self.assertIn("finish=" + expected, str(caught.exception))
            self.assertIn("steps=2", str(caught.exception))
            self.assertNotIn("private-data", str(caught.exception))
            self.assertEqual((caught.exception.usage["input"], caught.exception.usage["reasoning"]), (12, 3))

    def test_empty_claude_success_and_incomplete_opencode_are_distinct(self):
        with self.assertRaises(reviewers.EmptyResult) as caught:
            reviewers.claude_result(json.dumps({"result": "", "subtype": "success", "num_turns": 2,
                                               "modelUsage": {"model": {"outputTokens": 16}}}))
        self.assertEqual(caught.exception.usage["output"], 16)
        for raw in ('{"type":"step_start"}', '{"type":"text","part":{"text":"VERDICT: CLEAN"}}',
                    '{"type":"error"}', 'not json', '{"type":"step_finish","part":{"reason":"error"}}'):
            with self.subTest(raw=raw), self.assertRaises(reviewers.ReviewerError) as error:
                reviewers.opencode_result(raw)
            self.assertNotIsInstance(error.exception, reviewers.EmptyResult)

    def test_an_empty_intermediate_step_does_not_end_the_review_or_reuse_draft_text(self):
        rows = ['{"type":"text","part":{"text":"draft"}}', '{"type":"step_finish"}',
                '{"type":"step_start"}', '{"type":"step_finish"}']
        with self.assertRaisesRegex(reviewers.ReviewerError, "partial text"):
            reviewers.opencode_result("\n".join(rows))
        rows.extend(['{"type":"text","part":{"text":"final"}}', '{"type":"step_finish"}'])
        self.assertEqual(reviewers.opencode_result("\n".join(rows))[0], "final")


class LockdownTests(unittest.TestCase):
    def test_cli_errors_keep_only_known_codes_even_on_nonzero_exit(self):
        private = "private-fixture-must-never-appear"
        cases = [
            ("claude", 1, {"is_error": True, "subtype": "success", "api_error_status": 401,
                           "api_error_type": "authentication_error", "result": private}, "HTTP 401 authentication_error"),
            ("claude", 0, {"is_error": True, "api_error_status": 403, "api_error_type": "permission_error"},
             "HTTP 403 permission_error"),
            ("claude", 1, {"is_error": True, "api_error_type": "rate_limit_error"}, "rate_limit_error"),
            ("claude", 0, {"subtype": "error_max_turns", "result": private}, "error_max_turns"),
            ("claude", 1, {"api_error_status": private, "api_error_type": private, "result": "API Error: 401 " + private},
             "no recognized error code"),
            ("opencode", 1, {"type": "error", "error": {"name": "APIError", "data": {"statusCode": 429,
                             "responseBody": private, "message": private}}}, "HTTP 429 APIError"),
            ("opencode", 0, {"type": "error", "error": {"name": "ProviderAuthError"}}, "ProviderAuthError"),
            ("opencode", 1, {"type": "error", "error": {"name": private, "data": [private]}}, "no recognized error code"),
        ]
        for provider, status, event, expected in cases:
            fake = mock.Mock(returncode=status, stdout=json.dumps(event), stderr=private)
            with self.subTest(event=event), mock.patch.object(reviewers.subprocess, "run", return_value=fake):
                with self.assertRaises(reviewers.ReviewerError) as raised:
                    reviewers.run((provider, "model"), private, ".", {reviewers.SECRETS[provider]: private})
                reason = str(raised.exception)
                self.assertIn(expected, reason)
                self.assertNotIn(private, reason)
                if status:
                    self.assertIn("exit 1", reason)

    def test_cli_startup_failure_is_distinct_from_a_provider_rejection(self):
        fake = mock.Mock(returncode=1, stdout="", stderr="npm error code ENETUNREACH\nprivate")
        with mock.patch.object(reviewers.subprocess, "run", return_value=fake):
            with self.assertRaisesRegex(reviewers.ReviewerError, "npm ENETUNREACH$"):
                reviewers.run(("claude", "model"), "prompt", ".", {"CLAUDE_CODE_OAUTH_TOKEN": "fixture"})

    def test_opus_can_consult_fable_and_reports_combined_usage(self):
        usage = {"claude-opus-5-5": {"inputTokens": 3}, "claude-fable-5-2": {"inputTokens": 7}}
        fake = mock.Mock(returncode=0, stdout=json.dumps({"result": "ok", "modelUsage": usage}))
        with mock.patch.object(reviewers.subprocess, "run", return_value=fake) as call:
            result = reviewers.run(("claude", "claude-opus-5-5+fable"), "prompt", ".", {"CLAUDE_CODE_OAUTH_TOKEN": "fixture"})
        command = call.call_args.args[0]
        self.assertEqual(command[command.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(command[command.index("--advisor") + 1], "claude-fable-5-2")
        self.assertEqual(result["model"], "claude-opus-5-5")
        self.assertEqual(result["usage"]["input"], 10)
        self.assertEqual(result["usage"]["fable_input"], 7)
        self.assertNotIn("--advisor", reviewers.claude_command("claude-opus-5-5", "prompt"))

    def test_advisor_credit_preflight_falls_back_once_and_rechecks_on_the_next_job(self):
        denied = mock.Mock(returncode=1, stdout="", stderr="Fable 5.2 as the advisor bills to usage credits, "
                           "which need to be set up for your account.\nprivate")
        ok = mock.Mock(returncode=0, stdout=json.dumps({"result": "ok"}))
        spec = ("claude", "claude-opus-5-5+fable")
        with mock.patch.object(reviewers.subprocess, "run", side_effect=[denied, ok, ok]) as run:
            result = reviewers.run(spec, "prompt", ".", {"CLAUDE_CODE_OAUTH_TOKEN": "fixture"}, web=("WebSearch",))
            fresh = reviewers.run(spec, "prompt", ".", {"CLAUDE_CODE_OAUTH_TOKEN": "new"})
        first, fallback, later = run.call_args_list
        self.assertIn("--advisor", first.args[0])
        self.assertEqual(fallback.args[0], first.args[0][:-2])
        self.assertEqual(fallback.kwargs, first.kwargs)
        self.assertEqual(result["usage"]["advisor_credits_unavailable"], 1)
        self.assertIn("--advisor", later.args[0])
        self.assertEqual(later.kwargs["env"]["CLAUDE_CODE_OAUTH_TOKEN"], "new")
        self.assertNotIn("advisor_credits_unavailable", fresh["usage"])

    def test_no_retry_for_provider_output_or_other_errors_even_with_an_advisor(self):
        message = "Fable 5.2 " + reviewers.ADVISOR_CREDITS
        for model, status, stdout, stderr in [
                ("claude-opus-5-5", 1, "", message), ("claude-opus-5-5+fable", 1, "{}", message),
                ("claude-opus-5-5+fable", 1, "", "Fable: credits low"), ("claude-opus-5-5+fable", 2, "", message)]:
            fake = mock.Mock(returncode=status, stdout=stdout, stderr=stderr)
            with mock.patch.object(reviewers.subprocess, "run", return_value=fake) as run, self.assertRaises(reviewers.ReviewerError):
                reviewers.run(("claude", model), "prompt", ".", {"CLAUDE_CODE_OAUTH_TOKEN": "fixture"})
            run.assert_called_once()

    def test_claude_gets_read_only_tools_and_denied_paths(self):
        command = reviewers.claude_command("claude-opus-5-5", "p")
        self.assertIn("Bash", command[command.index("--disallowedTools"):])
        self.assertIn("Read(//proc/**)", command)
        self.assertIn("Read(./**)", command[command.index("--allowedTools"):command.index("--disallowedTools")])

    def test_opencode_agent_denies_everything_but_reading_the_workspace(self):
        permission = reviewers.opencode_config()["agent"]["sheriff-review"]["permission"]
        for name in ("edit", "bash", "webfetch", "websearch", "task", "external_directory"):
            self.assertEqual(permission[name], "deny")
        self.assertEqual(permission["read"]["pr/.git/**"], "deny")

    def test_the_model_process_gets_only_its_own_secret(self):
        seen = {}
        fake = mock.Mock(returncode=0, stdout=json.dumps({"result": "x\nVERDICT: CLEAN", "modelUsage": {}}))
        environ = {"PATH": "/bin", "HOME": "/home/x", "CLAUDE_CODE_OAUTH_TOKEN": "t", "GH_TOKEN": "gh", "OPENCODE_API_KEY": "o"}
        with mock.patch.object(reviewers.subprocess, "run", side_effect=lambda *a, **k: seen.update(k["env"]) or fake):
            reviewers.run(("claude", "claude-opus-5-5"), "p", ".", environ)
        self.assertEqual(sorted(seen), ["CLAUDE_CODE_OAUTH_TOKEN", "HOME", "PATH"])

    def test_a_missing_secret_fails_before_running(self):
        with self.assertRaises(reviewers.ReviewerError):
            reviewers.run(("opencode", "opencode-go/x"), "p", ".", {"PATH": "/bin"})


class WebTests(unittest.TestCase):
    def test_web_modes_map_to_claude_tools(self):
        self.assertEqual(reviewers.web_tools("", ""), ("WebSearch",))
        self.assertEqual(reviewers.web_tools("search", "x.org"), ("WebSearch",))
        self.assertEqual(reviewers.web_tools("allowlist", "docs.python.org, *.github.com"),
                         ("WebSearch", "WebFetch(domain:docs.python.org)", "WebFetch(domain:*.github.com)"))
        self.assertEqual(reviewers.web_tools("any", ""), ("WebSearch", "WebFetch"))

    def test_bad_web_settings_are_refused(self):
        for mode, domains in (("all", ""), ("allowlist", ""), ("allowlist", "a.org) Bash(x"), ("allowlist", "localhost")):
            with self.subTest(mode=mode, domains=domains), self.assertRaises(reviewers.ReviewerError):
                reviewers.web_tools(mode, domains)

    def test_a_planner_gets_its_web_tools_and_turns_but_never_a_shell(self):
        command = reviewers.claude_command("m", "p", turns=40, web=("WebSearch",))
        allowed, denied = command[command.index("--allowedTools"):command.index("--disallowedTools")], command[command.index("--disallowedTools"):]
        self.assertIn("WebSearch", allowed)
        self.assertNotIn("WebSearch", denied)
        self.assertTrue({"Bash", "Write", "Edit", "NotebookEdit", "Task", "WebFetch"} <= set(denied))
        self.assertEqual(command[command.index("--max-turns") + 1], "40")

    def test_a_fetch_allowlist_keeps_bare_webfetch_off_the_deny_list(self):
        command = reviewers.claude_command("m", "p", web=("WebSearch", "WebFetch(domain:a.org)"))
        self.assertIn("WebFetch(domain:a.org)", command[:command.index("--disallowedTools")])
        self.assertNotIn("WebFetch", command[command.index("--disallowedTools"):])

    def test_the_reviewer_command_is_unchanged_by_default(self):
        command = reviewers.claude_command("m", "p")
        self.assertTrue({"WebFetch", "WebSearch"} <= set(command[command.index("--disallowedTools"):]))
        self.assertEqual(command[command.index("--max-turns") + 1], "80")

    def test_only_web_tools_can_be_granted(self):
        command = reviewers.claude_command("m", "p", web=("Bash", "Write", "WebSearch"))
        self.assertNotIn("Bash", command[:command.index("--disallowedTools")])
        self.assertNotIn("Write", command[:command.index("--disallowedTools")])
        self.assertTrue({"Bash", "Write"} <= set(command[command.index("--disallowedTools"):]))
        self.assertIn("WebSearch", command[:command.index("--disallowedTools")])

    def test_the_claude_run_ignores_user_settings(self):
        command = reviewers.claude_command("m", "p")
        self.assertEqual(command[command.index("-p") + 2:command.index("-p") + 4], ["--setting-sources", "project"])

    def test_opencode_takes_the_turn_budget_and_never_the_web(self):
        agent = reviewers.opencode_config(40)["agent"]["sheriff-review"]
        self.assertEqual((agent["steps"], agent["permission"]["webfetch"], agent["permission"]["websearch"]), (40, "deny", "deny"))

    def test_run_hands_turns_and_web_to_claude(self):
        seen, fake = [], mock.Mock(returncode=0, stdout=json.dumps({"result": "x", "modelUsage": {}}))
        with mock.patch.object(reviewers.subprocess, "run", side_effect=lambda command, **k: seen.append(command) or fake):
            reviewers.run(("claude", "m"), "p", ".", {"PATH": "/bin", "CLAUDE_CODE_OAUTH_TOKEN": "t"}, turns=40, web=("WebSearch",))
        self.assertIn("WebSearch", seen[0][:seen[0].index("--disallowedTools")])
        self.assertEqual(seen[0][seen[0].index("--max-turns") + 1], "40")


if __name__ == "__main__":
    unittest.main()
