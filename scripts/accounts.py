"""Personal mode. Only trusted runner configuration and GitHub user identities can select a payer."""
import json
import os
import pathlib
import re
import subprocess
import tempfile

STATE = pathlib.Path("/var/lib/gh-sheriff")


class Paused(Exception):
    pass


def enabled():
    mode = os.environ.get("SHERIFF_PERSONAL", "").lower()
    if mode not in ("", "off", "on"):
        raise Paused("SHERIFF_PERSONAL must be on or off")
    return mode == "on"


def repository():
    value = os.environ.get("GITHUB_REPOSITORY_ID", "")
    if not re.fullmatch("[1-9][0-9]*", value):
        raise Paused("missing GitHub repository ID")
    return value


def policy():
    path = pathlib.Path("/etc/gh-sheriff") / (repository() + ".json")
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Paused("personal accounts unavailable for this repository") from None
    if not isinstance(data, dict) or not all(re.fullmatch("[1-9][0-9]*", key) and isinstance(row, dict)
                                             for key, row in data.items()):
        raise Paused("invalid personal account configuration")
    return data


def command(comments, text):
    return next((row for row in reversed(comments) if row.get("user_id") and not row.get("edited")
                 and row["body"].strip() == text), None)


def acceptance(comments):
    return command(comments, "/sheriff accept")


def resolve(issue, pr=0, head="", pr_author=None):
    if not issue or not issue["open"]:
        raise Paused("need an open task")
    accounts = policy()
    accepted = acceptance(issue["comments"])
    sponsor = None if accepted or pr else command(issue["comments"], "/sheriff sponsor")
    payer = (accepted or sponsor or {}).get("user_id", issue.get("author_id"))
    account = accounts.get(str(payer))
    if not account:
        raise Paused("the responsible person has no account for this repository")
    if pr:
        if not accepted:
            raise Paused("a registered person must accept the task before review")
        if pr_author != payer:
            approval = "/sheriff authorize " + str(pr) + " " + head
            if not any(row["id"] > accepted["id"] and row.get("user_id") == payer and not row["edited"]
                       and row["body"].strip() == approval for row in issue["comments"]):
                raise Paused("the owner must confirm this PR head on the task with `" + approval + "`")
    elif not accepted and not sponsor and account.get("auto_plan") is not True:
        raise Paused("the issue author has not enabled automatic planning")
    return {"repository": repository(), "issue": issue["number"], "payer": payer,
            "acceptance": (accepted or sponsor or {}).get("id", 0)}


def credential(binding, provider):
    ref = policy().get(str(binding["payer"]), {}).get(provider)
    if not isinstance(ref, str) or not re.fullmatch("[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", ref):
        raise Paused("no personal " + provider + " credential for this account")
    # Use a dedicated, unlocked Vaultwarden service account on an isolated runner.
    # Sync before every read so a revoked item cannot be recovered from a stale cache.
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "BW_SESSION", "BITWARDENCLI_APPDATA_DIR")}
    try:
        for args in (["sync"], ["get", "item", ref]):
            result = subprocess.run(["bw", *args], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                    text=True, timeout=60, check=True)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise Paused("personal credential unavailable from Vaultwarden") from None
    try:
        item = json.loads(result.stdout)
        if item["id"] != ref or item.get("deletedDate"):
            raise Paused("personal credential is unavailable")
        value = item["login"]["password"].strip()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Paused("invalid personal credential item") from None
    if not value or any(char.isspace() for char in value):
        raise Paused("empty or invalid personal credential")
    return value


def reserve_call(binding, operation, spec):
    # The runner fleet shares one durable directory. Leave the marker even after
    # a timeout. Only the operator can clear it after reconciling provider usage.
    if not re.fullmatch("[a-z0-9-]+", operation):
        raise Paused("invalid personal operation")
    import fcntl
    directory = STATE / repository()
    try:
        # A deleted or edited handoff must never revive an earlier payer.
        with (directory / ("owner-" + str(binding["issue"]))).open("a+") as history:
            fcntl.flock(history, fcntl.LOCK_EX)
            history.seek(0)
            lines = history.read().splitlines()
            last = int(lines[-1]) if lines else 0
            if binding["acceptance"] < last:
                raise Paused("the ownership record changed. Ask the owner to accept again")
            if binding["acceptance"] > last:
                history.write(str(binding["acceptance"]) + "\n")
        with (directory / operation).open("x") as handle:
            json.dump(dict(binding, model=":".join(spec), run=os.environ.get("GITHUB_RUN_ID")), handle)
    except FileExistsError:
        raise Paused("already started " + operation + ". Check provider usage before retrying") from None
    except (OSError, ValueError):
        raise Paused("personal usage directory unavailable") from None


def runner(reviewers, binding, check, operation):
    if not enabled():
        if binding is not None:
            raise Paused("personal reservation requires personal mode")
        return reviewers.run
    if not binding:
        raise Paused("missing personal reservation")

    def invoke(spec, prompt, workdir, **options):
        if check() != binding:
            raise Paused("personal authorization changed since reservation")
        provider = spec[0]
        key = credential(binding, provider)
        env = {name: os.environ[name] for name in ("PATH", "LANG", "RUNNER_TEMP") if name in os.environ}
        env[reviewers.SECRETS[provider]] = key
        # Do not let either CLI discover ambient logins, GitHub or the vault session.
        with tempfile.TemporaryDirectory(prefix="sheriff-home-") as home:
            env["HOME"] = home
            reserve_call(binding, operation(), spec)
            result = reviewers.run(spec, prompt, workdir, environ=env, **options)
        result["usage"]["payer_id"] = binding["payer"]
        return result

    return invoke
