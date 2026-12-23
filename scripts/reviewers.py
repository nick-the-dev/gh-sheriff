#!/usr/bin/env python3
"""Sheriff reviewer providers: run one read-only review with a chosen provider and model, and report its usage.

A provider spec is `provider:model`, for example `claude:claude-opus-5-5` or
`opencode:opencode-go/deepseek-v4.1-flash`. A bare model name means the Claude provider.
"""
import contextlib
import json
import os
import pathlib
import re
import subprocess
import tempfile

CLAUDE_PACKAGE = "@anthropic-ai/claude-code@2.1.330"
OPENCODE_PACKAGE = "opencode-ai@1.19.5"
FABLE = "claude-fable-5-2"
ADVISOR_CREDITS = "as the advisor bills to usage credits, which need to be set up for your account."
MAX_TURNS = 80
WEB_MODES = ("search", "allowlist", "any")
SECRETS = {"claude": "CLAUDE_CODE_OAUTH_TOKEN", "opencode": "OPENCODE_API_KEY"}
DENIED_READS = ("//proc/**", "//sys/**", "//etc/**", "~/.claude/**", "~/.config/**", "~/.npm/**",
                "//home/runner/work/_temp/**", "./pr/.git/**", "./base/.git/**")


class ReviewerError(Exception):
    pass


class EmptyResult(ReviewerError):
    """A successful provider process completed without any answer text."""
    def __init__(self, provider, reason, steps, usage):
        if reason not in ("stop", "end_turn", "length", "max_tokens", "content_filter", "content-filter",
                          "tool_calls", "tool-calls", "tool_use", "other", "step_limit"):
            reason = "unknown"
        count = steps if type(steps) is int and steps >= 0 else "unknown"
        self.usage = usage
        totals = " ".join(f"{key}={usage[key]}" for key in ("input", "output", "reasoning", "cache_read", "cache_write")
                          if type(usage.get(key)) is int)
        super().__init__(f"{provider} ended without a result (finish={reason} steps={count} {totals or 'usage unavailable'})")


def parse_spec(spec):
    text = (spec or "").strip()
    if not text:
        return None
    provider, _, model = text.partition(":") if ":" in text else ("claude", "", text)
    provider, model = provider.strip().lower(), model.strip()
    if provider not in SECRETS or not model or any(c.isspace() for c in model):
        raise ReviewerError("unsupported reviewer '" + text + "': use claude:<model> or opencode:<provider/model>")
    return provider, model


def empty_usage():
    return {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "reasoning": 0, "cost_usd": 0.0}


def web_tools(mode, domains):
    mode = (mode or "").strip().lower() or "search"
    if mode not in WEB_MODES:
        raise ReviewerError("SHERIFF_PLAN_WEB must be search, allowlist or any")
    if mode == "search":
        return ("WebSearch",)
    if mode == "any":
        return ("WebSearch", "WebFetch")
    names = [d.strip().lower() for d in (domains or "").split(",") if d.strip()]
    if not names:
        raise ReviewerError("SHERIFF_PLAN_WEB=allowlist needs SHERIFF_PLAN_FETCH_DOMAINS")
    for name in names:
        if not re.fullmatch(r"(?:\*\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+", name):
            raise ReviewerError("not a domain in SHERIFF_PLAN_FETCH_DOMAINS: " + name)
    return ("WebSearch",) + tuple("WebFetch(domain:" + name + ")" for name in names)


def claude_command(model, prompt, turns=MAX_TURNS, web=(), advisor=False):
    web = tuple(item for item in web if item.split("(")[0] in ("WebSearch", "WebFetch"))
    granted = {item.split("(")[0] for item in web}
    denied = [tool for tool in ("Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Task") if tool not in granted]
    command = ["npm", "exec", "--yes", "--package=" + CLAUDE_PACKAGE, "--", "claude", "-p", prompt, "--setting-sources", "project", "--model", model,
               "--output-format", "json", "--max-turns", str(turns), "--allowedTools", "Read(./**)", "Grep", "Glob", *web,
               "--disallowedTools", *denied]
    command.extend("Read(" + path + ")" for path in DENIED_READS)
    if advisor:
        command.extend(["--advisor", FABLE])
    return command


# Provider text, stderr, headers and response bodies can contain secrets or prompt content.
# Only publish known machine codes and HTTP error statuses.
ERROR_CODES = (
    "invalid_request_error", "authentication_error", "billing_error", "permission_error",
    "not_found_error", "request_too_large", "rate_limit_error", "api_error", "overloaded_error",
    "timeout_error", "error_max_turns", "error_max_budget_usd", "error_during_execution",
    "error_max_structured_output_retries", "ProviderAuthError", "APIError", "ModelNotFoundError",
    "MessageOutputLengthError", "MessageAbortedError", "ContextOverflowError",
)


def provider_reason(event):
    error = event.get("error")
    error = error if isinstance(error, dict) else {}
    data = error.get("data")
    data = data if isinstance(data, dict) else {}
    status = event.get("api_error_status") or data.get("statusCode")
    code = next((v for v in (event.get("api_error_type"), error.get("type"), error.get("name"),
                             event.get("subtype")) if v in ERROR_CODES), "")
    http = f"HTTP {status}" if type(status) is int and 400 <= status <= 599 else ""
    return " ".join(filter(None, (http, code))) or "no recognized error code"


def process_failure(provider, result):
    # Claude emits one JSON result. OpenCode may emit several events before failing.
    for raw in ([result.stdout] if provider == "claude" else result.stdout.splitlines()):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict) and (provider == "claude" or event.get("type") == "error"):
            return provider_reason(event)
    match = re.search(r"^npm (?:error|ERR!) code (ENETUNREACH|ENOTFOUND|EAI_AGAIN|ECONNRESET|ETIMEDOUT|E404|ETARGET|EACCES|ENOSPC)$",
                      result.stderr or "", re.MULTILINE)
    return "npm " + match[1] if match else "no recognized error code"


def claude_result(raw):
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ReviewerError("Claude Code produced no readable output") from exc
    if isinstance(data, dict) and (data.get("is_error") or str(data.get("subtype")).startswith("error_")):
        raise ReviewerError("Claude Code failed with " + provider_reason(data))
    if not isinstance(data, dict) or not isinstance(data.get("result"), str):
        raise ReviewerError("Claude Code produced no readable result")
    usage = empty_usage()
    for model, numbers in (data.get("modelUsage") or {}).items():
        if model == FABLE:
            usage["fable_input"] = int(numbers.get("inputTokens") or 0)
        usage["input"] += int(numbers.get("inputTokens") or 0)
        usage["cache_read"] += int(numbers.get("cacheReadInputTokens") or 0)
        usage["cache_write"] += int(numbers.get("cacheCreationInputTokens") or 0)
        usage["output"] += int(numbers.get("outputTokens") or 0)
        usage["reasoning"] += int(numbers.get("thinkingTokens") or 0)
    usage["cost_usd"] = float(data.get("total_cost_usd") or 0)
    if not data["result"].strip():
        if data.get("subtype") != "success" or data.get("stop_reason") == "error":
            raise ReviewerError("Claude Code ended without a successful result")
        raise EmptyResult("Claude Code", data.get("stop_reason"), data.get("num_turns"), usage)
    return str(data["result"]), usage


def opencode_config(turns=MAX_TURNS):
    read_rules = {"*": "allow", "pr/.git/**": "deny", "base/.git/**": "deny"}
    denied = ("edit", "bash", "webfetch", "websearch", "task", "skill", "lsp", "question", "todowrite", "external_directory")
    return {"autoupdate": False, "share": "disabled",
            "agent": {"sheriff-review": {"description": "Sheriff read-only reviewer", "mode": "primary", "steps": turns,
                                         "permission": {**{name: "deny" for name in denied}, "read": read_rules,
                                                        "glob": "allow", "grep": "allow", "list": "allow"}}}}


def opencode_command(model, prompt):
    return ["npm", "exec", "--yes", "--package=" + OPENCODE_PACKAGE, "--", "opencode", "run", "--model", model,
            "--agent", "sheriff-review", "--format", "json", prompt]


def opencode_result(raw):
    usage, current = empty_usage(), []
    steps, reason, answer = 0, None, ""
    pending = malformed = had_text = False
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            malformed = malformed or bool(line.strip())
            continue
        if not isinstance(event, dict):
            malformed = True
            continue
        part = event.get("part") or {}
        kind = event.get("type")
        if kind == "error":
            raise ReviewerError("OpenCode failed with " + provider_reason(event))
        if not isinstance(part, dict):
            raise ReviewerError("OpenCode produced an invalid event")
        if kind == "step_start":
            malformed = malformed or pending
            pending = True
            current = []
        elif kind == "text" and not part.get("synthetic"):
            if not isinstance(part.get("text"), str):
                raise ReviewerError("OpenCode produced an invalid text event")
            pending = True
            current.append(part["text"])
            had_text = had_text or bool(part["text"].strip())
        elif kind == "step_finish":
            pending = False
            steps += 1
            reason = part.get("reason")
            if reason == "error":
                raise ReviewerError("OpenCode failed with finish=error")
            tokens = part.get("tokens") or {}
            cache = tokens.get("cache") or {}
            usage["input"] += int(tokens.get("input") or 0)
            usage["output"] += int(tokens.get("output") or 0)
            usage["reasoning"] += int(tokens.get("reasoning") or 0)
            usage["cache_read"] += int(cache.get("read") or 0)
            usage["cache_write"] += int(cache.get("write") or 0)
            usage["cost_usd"] += float(part.get("cost") or 0)
            answer = "".join(current)
            current = []
    if pending or (not steps and raw.strip()):
        raise ReviewerError(f"OpenCode ended with incomplete output (completed steps={steps})")
    if not answer.strip():
        if malformed:
            raise ReviewerError("OpenCode produced unreadable events")
        if had_text:
            raise ReviewerError("OpenCode ended with an empty step after partial text")
        raise EmptyResult("OpenCode", reason, steps, usage if steps else {})
    return answer, usage


def run(spec, prompt, workdir, environ=None, turns=MAX_TURNS, web=()):
    provider, model = spec
    environ = dict(os.environ if environ is None else environ)
    secret = "OPENCODE_AUTH_CONTENT" if provider == "chatgpt" else SECRETS[provider]
    if not (environ.get(secret) or "").strip():
        raise ReviewerError("the sheriff environment needs the secret " + secret + " for the " + provider + " reviewer")
    keep = {name: value for name, value in environ.items()
            if name in ("PATH", "HOME", "LANG", "TMPDIR", "RUNNER_TEMP", secret) or name.startswith("npm_config_")}
    with contextlib.ExitStack() as stack:
        if provider == "claude":
            advisor = model == "claude-opus-5-5+fable"
            if advisor:
                model = "claude-opus-5-5"
            command = claude_command(model, prompt, turns, web, advisor)
            parse = claude_result
        else:
            home = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="sheriff-opencode-")))
            config = home / "opencode.json"
            options = opencode_config(turns)
            if provider == "chatgpt":
                options["enabled_providers"] = ["openai"]
                keep["OPENCODE_DISABLE_PROJECT_CONFIG"] = "1"
            config.write_text(json.dumps(options))
            keep.update({"OPENCODE_CONFIG": str(config), "XDG_CONFIG_HOME": str(home / "config"),
                         "XDG_DATA_HOME": str(home / "data"), "XDG_STATE_HOME": str(home / "state"),
                         "XDG_CACHE_HOME": str(home / "cache"), "OPENCODE_DISABLE_AUTOUPDATE": "1"})
            command = opencode_command("openai/" + model if provider == "chatgpt" else model, prompt)
            parse = opencode_result
        def execute(command):
            return subprocess.run(command, cwd=workdir, env=keep, capture_output=True, text=True, errors="replace", check=False)

        # Claude Code rejects the optional advisor before starting Opus. Never
        # replay a provider result, a timeout or an ambiguous launch failure.
        skipped_advisor = False
        try:
            result = execute(command)
            if (provider == "claude" and advisor and result.returncode == 1 and not result.stdout.strip()
                    and "Fable" in result.stderr and ADVISOR_CREDITS in result.stderr):
                skipped_advisor = True
                result = execute(claude_command(model, prompt, turns, web))
        except OSError as exc:
            raise ReviewerError(f"could not start npm for {provider} (errno {exc.errno})") from None
    if result.returncode:
        raise ReviewerError(f"{provider} exit {result.returncode}, " + process_failure(provider, result))
    try:
        text, usage = parse(result.stdout)
    except (ValueError, TypeError, AttributeError, OverflowError):
        raise ReviewerError(provider + " returned invalid response data") from None
    if skipped_advisor:
        usage["advisor_credits_unavailable"] = 1
    return {"provider": provider, "model": model, "text": text, "usage": usage}


def advisor_note(usage):
    if usage.get("advisor_credits_unavailable") == 1:
        return "Opus ran without Fable because the advisor requires usage credits on this account.\n\n"
    return ""
