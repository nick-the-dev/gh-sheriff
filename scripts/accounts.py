"""Personal mode. Only trusted runner configuration and GitHub user identities can select a payer."""
import json
import os
import pathlib
import re
import subprocess
import tempfile
import time

CONFIG = pathlib.Path("/etc/gh-sheriff")
ITEM = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
MODEL = re.compile(r"(claude|opencode):[A-Za-z0-9][A-Za-z0-9._:/-]{0,79}")
ADVISED_OPUS = ("claude", "claude-opus-5-5+fable")
PROVIDERS = ("claude", "opencode", "chatgpt")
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


def config_path(repo_id):
    if not re.fullmatch("[1-9][0-9]*", repo_id):
        raise Paused("expected a numeric GitHub repository ID")
    return CONFIG / (repo_id + ".json")


def valid_model(stage, value):
    if stage not in ("plan", "first", "final") or not isinstance(value, str):
        return False
    if value == ":".join(ADVISED_OPUS):
        return stage != "first"
    if value.startswith("chatgpt:"):
        return stage == "first" and re.fullmatch(r"chatgpt:gpt-[A-Za-z0-9._-]{1,64}", value)
    return stage == "first" and value == "" or MODEL.fullmatch(value)


def validate(data):
    if not isinstance(data, dict):
        raise Paused("invalid personal account configuration")
    owners = {}
    for user, row in data.items():
        if not re.fullmatch("[1-9][0-9]*", user) or not isinstance(row, dict):
            raise Paused("invalid personal account configuration")
        models = row.get("models", {})
        if not isinstance(models, dict) or any(not valid_model(stage, value) for stage, value in models.items()):
            raise Paused("invalid personal model for user " + user + ". Use provider:model")
        if "temporary_first" in row:
            temp = row["temporary_first"]
            if (not isinstance(temp, dict) or set(temp) != {"model", "until"} or type(temp["until"]) is not int
                    or temp["until"] <= 0 or not temp["model"] or not valid_model("first", temp["model"])
                    or temp["model"].split(":")[0] not in row):
                raise Paused("invalid temporary first reviewer for user " + user)
        for provider in PROVIDERS:
            if provider not in row:
                continue
            ref = row[provider]
            if not isinstance(ref, str) or not ITEM.fullmatch(ref):
                raise Paused("expected a vault item UUID for " + provider + " for user " + user)
            if owners.setdefault(ref, user) != user:
                raise Paused("a vault item cannot be shared between collaborators")


def load_policy(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise Paused("personal accounts unavailable for this repository") from None
    validate(data)
    return data


def policy():
    return load_policy(config_path(repository()))


def add_commands(parser):
    commands = parser.add_subparsers(dest="action", required=True)
    add = commands.add_parser("add", help="register one consenting collaborator, using vault item UUIDs only")
    show = commands.add_parser("list", help="show enrolled GitHub IDs, providers and models without reading secrets")
    for command in (add, show):
        command.add_argument("--repo-id", required=True, help="numeric GitHub repository ID")
    add.add_argument("--user-id", required=True, help="numeric GitHub ID of the individual payer")
    for provider in PROVIDERS:
        add.add_argument("--" + provider + "-item", metavar="UUID", help="vault login item UUID for " + provider)
    add.add_argument("--auto-plan", action="store_true", help="authorize automatic planning of this person's issues")
    add.add_argument("--plan-model", help="planner as provider:model")
    add.add_argument("--first-pass", help="first reviewer as provider:model, or '' to skip")
    add.add_argument("--review-model", help="final reviewer as provider:model")


def enroll(path, args):
    import fcntl
    user = args.user_id
    if not re.fullmatch("[1-9][0-9]*", user):
        raise Paused("expected a numeric GitHub user ID")
    row = {p: getattr(args, p + "_item") for p in PROVIDERS if getattr(args, p + "_item") is not None}
    if not row:
        raise Paused("supply at least one provider item UUID")
    row["auto_plan"] = args.auto_plan
    models = {"plan": args.plan_model, "first": args.first_pass, "final": args.review_model}
    row["models"] = {k: v for k, v in models.items() if v is not None}
    validate({user: row})
    for spec in row["models"].values():
        if spec and spec.split(":")[0] not in row:
            raise Paused("missing provider item for " + spec.split(":")[0])
    try:
        # Keep the lock across the read and atomic replacement, even on first enrollment.
        with path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            previous = path.stat() if path.exists() else None
            data = load_policy(path) if previous else {}
            if user in data:
                raise Paused("user is already enrolled. Edit the existing runner entry to change it")
            data[user] = row
            validate(data)
            # Preserve the runner's read access when the operator replaces an existing map.
            with tempfile.TemporaryDirectory(dir=path.parent) as directory:
                temp = pathlib.Path(directory) / path.name
                temp.write_text(json.dumps(data, indent=2) + "\n")
                if previous:
                    os.chown(temp, previous.st_uid, previous.st_gid)
                temp.chmod(previous.st_mode & 0o777 if previous else 0o600)
                temp.replace(path)
    except OSError:
        raise Paused("cannot write the runner map. Check permissions on " + str(path.parent)) from None


def run_cli(args):
    path = config_path(args.repo_id)
    if args.action == "add":
        enroll(path, args)
        print("Registered user " + args.user_id + " for repository " + args.repo_id)
        return 0
    data = load_policy(path)
    print("Repository " + args.repo_id + " has " + str(len(data)) + " accounts. References only, no vault or provider calls.")
    for user, row in sorted(data.items()):
        providers = ",".join(p for p in PROVIDERS if row.get(p)) or "none"
        models = review_models(row)
        choices = " ".join(stage + "=" + (models.get(stage, "default") or "off") for stage in ("plan", "first", "final"))
        if "temporary_first" in row:
            choices += " temporary-first-until=" + str(row["temporary_first"]["until"])
        print(user, "providers=" + providers, "auto-plan=" + ("on" if row.get("auto_plan") is True else "off"), choices)
    return 0


def review_models(row):
    models = row.get("models", {})
    temp = row.get("temporary_first")
    if temp and time.time() < temp["until"]:
        return dict(models, first=temp["model"])
    return models


def model(binding, stage, default):
    if binding is None or stage not in binding.get("models", {}):
        # A repository can choose the main model, but cannot opt an individual into advisor usage.
        if default == ADVISED_OPUS and (binding is not None or stage == "first"):
            return ("claude", "claude-opus-5-5")
        return default
    value = binding["models"][stage]
    if stage == "first" and value == "":
        return None
    if not valid_model(stage, value):
        raise Paused("invalid personal model")
    return tuple(value.split(":", 1))


def command(comments, text):
    return next((row for row in reversed(comments) if row.get("user_id") and not row.get("edited")
                 and row["body"].strip() == text), None)


def acceptance(comments):
    return command(comments, "/sheriff accept")


def authorized_head(comments, accepted, pr, head):
    approval = "/sheriff authorize " + str(pr) + " " + head
    return any(row["id"] > accepted["id"] and row.get("user_id") == accepted["user_id"] and not row["edited"]
               and row["body"].strip() == approval for row in comments)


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
            if not authorized_head(issue["comments"], accepted, pr, head):
                raise Paused("the owner must confirm this PR head on the task with `" + approval + "`")
    elif not accepted and not sponsor and account.get("auto_plan") is not True:
        raise Paused("the issue author has not enabled automatic planning")
    binding = {"repository": repository(), "issue": issue["number"], "payer": payer,
               "acceptance": (accepted or sponsor or {}).get("id", 0)}
    models = review_models(account) if pr else account.get("models")
    if models:
        binding["models"] = models
    return binding


def payer_notice(issue, binding):
    # Keep display names out of the identity used to recheck authorization.
    login = issue.get("author") if issue.get("author_id") == binding["payer"] else next(
        (row.get("author") for row in issue["comments"] if row.get("user_id") == binding["payer"]), None)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", login or ""):
        return "Using a personal AI account."
    return "AI usage goes to `@" + login + "`."


def credential(binding, provider):
    ref = policy().get(str(binding["payer"]), {}).get(provider)
    if not isinstance(ref, str) or not ITEM.fullmatch(ref):
        raise Paused("no personal " + provider + " credential for this account")
    # Use a dedicated, unlocked Vaultwarden service account on an isolated runner.
    # Sync before every read so a revoked item cannot be recovered from a stale cache.
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "BW_SESSION", "BITWARDENCLI_APPDATA_DIR")}
    # A runner's FIFO can expire while GitHub is still reporting job state.
    # Retry only that timeout, with a new sync, before reserving any provider call.
    for attempt in range(2):
        try:
            for args in (["sync"], ["get", "item", ref]):
                result = subprocess.run(["bw", *args], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                        text=True, timeout=60, check=True)
            break
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            if not attempt and isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 124:
                continue
            raise Paused("personal credential unavailable from Vaultwarden during " + args[0]) from None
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


def chatgpt_auth(key):
    """Only pass short-lived access to OpenCode. The login that refreshes it stays outside CI."""
    try:
        token = json.loads(key)
        if (not isinstance(token, dict) or set(token) != {"access", "accountId", "expires"}
                or not all(isinstance(token[k], str) and token[k] for k in ("access", "accountId"))
                or type(token["expires"]) is not int):
            raise ValueError
    except ValueError:
        raise Paused("invalid ChatGPT access credential") from None
    if token["expires"] <= (time.time() + 1800) * 1000:
        raise Paused("renew the ChatGPT access credential before review")
    return json.dumps({"openai": dict(token, type="oauth", refresh="")})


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
        call = operation()
        if provider == "chatgpt" and (not call.startswith("review-") or not call.endswith("-first")
                                      or model(binding, "first", None) != spec):
            raise Paused("ChatGPT requires a personal first review")
        key = credential(binding, provider)
        env = {name: os.environ[name] for name in ("PATH", "LANG", "RUNNER_TEMP") if name in os.environ}
        if provider == "chatgpt":
            env["OPENCODE_AUTH_CONTENT"] = chatgpt_auth(key)
        else:
            env[reviewers.SECRETS[provider]] = key
        # Do not let either CLI discover ambient logins, GitHub or the vault session.
        with tempfile.TemporaryDirectory(prefix="sheriff-home-") as home:
            env["HOME"] = home
            if check() != binding:
                raise Paused("personal authorization changed during credential lookup")
            reserve_call(binding, call, spec)
            try:
                result = reviewers.run(spec, prompt, workdir, environ=env, **options)
            except reviewers.EmptyResult as exc:
                exc.usage["payer_id"] = binding["payer"]
                raise
        result["usage"]["payer_id"] = binding["payer"]
        return result

    return invoke
