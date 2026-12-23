<p align="center">
  <img src="assets/sheriff.png" alt="Sheriff" width="128">
</p>

<h1 align="center">Sheriff</h1>

<p align="center">
  A GitHub CLI extension that reviews every pull request with AI in CI,<br>
  and only lets it merge when the review passes.
</p>

<p align="center">
  <a href="https://github.com/nick-the-dev/gh-sheriff/actions/workflows/ci.yml"><img src="https://github.com/nick-the-dev/gh-sheriff/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <a href="https://cli.github.com/manual/gh_extension"><img src="https://img.shields.io/badge/gh-extension-black?logo=github" alt="gh extension"></a>
</p>

> [!WARNING]
> **Beta.** Sheriff is in active development. Behaviour, settings and messages can change with any update, and an update
> can break your setup. Pin a release if you need to decide when changes reach you ([Updates](#updates)).

Sheriff is for repositories where AI agents open pull requests. One command sets up:

- a smart model's plan on each task issue, before work starts ([Planning](#planning));
- an AI review on every push: an optional cheap model first, and a smart model only if that passes;
- a ruleset that blocks merging until the review passes, admins included;
- task tracking with Issues and a Projects board, where each task's status follows its pull request and your deploys,
  and an agent claims a task before starting it so no two agents take the same one ([Picking work](#picking-work)).

It is built entirely on GitHub (Actions, a GitHub App, rulesets, Issues, Projects), so it works with any agent tool,
such as Claude Code, Codex or LobeHub, and with people.

For unattended development, we recommend [scheduling a worker in T3 Code](#recommended-setup-with-t3-code).
The worker picks up ready tasks by default, implements Sheriff's plan, opens a pull request and fixes problems
found by CI and Sheriff's independent review. See [the full lifecycle](#from-issue-to-production) and
[how collaborators can use their own subscriptions](COLLABORATION.md).

```sh
gh extension install nick-the-dev/gh-sheriff
cd your-repo
gh sheriff install
```

On first install, Sheriff asks who pays for planning and reviews. Choose **Individual accounts**
(`--personal`) to install without repository AI keys, or **Shared repository account** (`--shared`)
to fund all tasks with the same keys.

With individual accounts, the issue creator can opt into paying for planning. Once
someone accepts a task, their account covers replans and reviews. See [setting up individual accounts](COLLABORATION.md#runner-setup)
before turning on required checks, since a task without an authorized payer cannot pass review.

## From issue to production

Suppose you open a GitHub issue asking for a CSV export of transaction history. Once you've set up a
[scheduled worker](#recommended-setup-with-t3-code), you can answer questions on the issue and follow the
pull request without starting a coding session yourself. This example uses T3 Code. You can use any scheduler
that runs a coding agent with [repository access](#what-your-agents-need).

```mermaid
flowchart TB
    subgraph PLAN["Plan"]
        direction LR
        I["You open an issue"] --> P["Sheriff writes a plan"]
        P -->|decision needed| Q["You answer on the issue"] --> P
    end
    subgraph BUILD["Implement and review"]
        direction LR
        W["Worker claims the task"] --> A["Worker codes, tests and opens a PR"]
        A --> B["CI runs tests and Sheriff reviews"]
        B -->|changes needed| X["Worker pushes a fix"] --> B
    end
    subgraph SHIP["Ship"]
        direction LR
        D["GitHub merges"] --> F["Your pipeline deploys"] --> G["Sheriff records the release"] --> H["You or an agent check the export"]
    end
    PLAN -->|plan ready| BUILD
    BUILD -->|checks pass and auto-merge is on| SHIP
```

Here is who does what with [planning](#planning), [work tracking](#tracking-work-with-issues-and-projects) and
deployment checks enabled. The example uses DeepSeek for the optional first review and Claude Opus for planning
and final review. You can [choose different models](#reviewers).

| Step | Who | What happens |
|---|---|---|
| 1 | You | Open the task issue. The recommended worker picks up tasks by default, so no routing label is needed. |
| 2 | Sheriff · Opus | Read the repository and post a plan with the proposed change, tests and a production check. |
| 3 | You and Sheriff | If the plan asks which time zone to use, answer on the issue. Sheriff updates the plan before work starts. |
| 4 | T3 Code | Start the worker on schedule. It resumes existing work or picks a ready task from `gh sheriff task status --json` and reads the plan on the issue. |
| 5 | Worker | Run `gh sheriff task claim <ID>` so other workers know who is handling the task. |
| 6 | Worker | Create a separate worktree and branch from the default branch. |
| 7 | Worker | Implement the export. If the plan cannot work, request `/sheriff replan <reason>` on the issue. |
| 8 | Worker | Write and run tests, including a case for the time zone you chose. |
| 9 | Worker | Push the branch and open a pull request ready for review. |
| 10 | Your CI | Build the change and run the project's checks. |
| 11 | Sheriff · DeepSeek | Review the diff. A blocking finding sends the PR back to the worker. A clean docs-only change passes without a final review. |
| 12 | Sheriff · Opus | Review the same diff against the plan after a clean first pass, or directly if the first pass is off. |
| 13 | Worker | Read failed checks and review findings, answer comments and push fixes. A later run can resume from the claim and PR. |
| 14 | CI and Sheriff | Check the new commit again. If the review budget runs out, a person decides whether to allow another round. |
| 15 | Sheriff | Check the plan, review, replies, production health and merge order through `Review` and `Merge gate`. |
| 16 | Worker and GitHub | The worker enables auto-merge for the reviewed commit. GitHub merges when all requirements pass. |
| 17 | Your deploy workflow | Ship the merged commit to production. |
| 18 | Sheriff | Mark the task Released once the configured deployment and health checks pass. |
| 19 | You or a verification agent | Download a CSV in production, check the timestamps and record evidence with `gh sheriff task verify`. Sheriff marks the task Verified and closes it. |

For a task marked `Release only`, Sheriff verifies it automatically on release. For a live check, arrange for a
person or a [separate verifier](#following-up-on-live-checks) to exercise the feature. A healthy deployment alone cannot tell you whether the CSV
contains the right timestamps.

### How a pull request gets merged

`Merge gate` checks that all of the following hold:

- When planning applies, the task issue has a current Sheriff plan and `Review` used that version.
- No reviewer has requested changes.
- Every comment from a person has an agent reply. A comment containing only a Sheriff command such as
  `/sheriff review` needs none.
- Production is healthy if you configured a health check.
- The merge fits the [merge mode](#merges). By default, the lowest-numbered eligible auto-merge pull request goes
  first, one per deploy.

An auto-merge pull request also stays pending ("waiting for its checks before merging") until its other required
checks are green.

Docs-only means every changed file is added or modified `.md`, `.mdx` or `.rst`, none is an agent rules file
(`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `copilot-instructions.md`) and none is under `.github/`, `.sheriff/`, `.claude/`
or `.cursor/`. Draft pull requests and pull requests into other branches than the default are not reviewed.

Sheriff identifies PR changes from the patch between the common ancestor and the reviewed commit.
The reviewer reads project rules from a separate checkout of the default branch, which may have advanced.
If a teammate added a test there, its absence from an older PR alone cannot establish that the PR deleted it.
A change that would break that test when combined can still block the PR as an integration finding.
The reviewer sees both revisions and a flag when Sheriff truncates the patch.
Sheriff asks reviewers to check each file and line against the reviewed commit, cite deletions from the old
side of the patch and label references to the default branch separately. If a line number is uncertain,
the reviewer should quote the available evidence and keep the finding.

Each pull request gets 3 cheap and 3 smart reviews. After the cheap ones, the smart model reviews alone; after the smart
ones, `Review` blocks until an admin, a maintainer or a login in `SHERIFF_UNLOCK_AUTHORS` (never the pull request's
author) comments `/sheriff review`, which allows one more smart review. It runs on the next push, or at once with
`gh workflow run sheriff.yml -f pr=<n> -f review=true`. Sheriff reserves a round before starting the reviewer.
A cancelled run still counts. A posted pause before a personal call, including a duplicate receipt, uses
no round for that pass. Starting with v1.19.4, a second request for the same commit, merge base, plan and
owner acceptance skips the reservation while the original workflow attempt is active. Check the run linked
from the review before retrying.

### When a model call fails

Open the workflow run linked from the plan or the review notice. For a failed review, look in
the review job for the first or final pass. Sheriff reports the CLI exit status and any recognized
provider or npm error code. A 401 points to authentication, a 403 to permissions and a 429 to a
usage or rate limit. An exit code alone cannot tell you whether a credential expired. Sheriff keeps
raw provider output out of the failure message because it can contain prompts and credentials.

If the first reviewer finishes successfully with no answer, Sheriff reports the finish reason when known,
step count and available token totals. It asks the configured final reviewer for a verdict, even for docs,
if a final round remains. It never treats silence as approval. A provider error, an incomplete response,
an invalid verdict or an empty final review stops the review.

The App replaces the reservation with a failure notice, fails the required Review check and leaves the
PR eligible for recovery. The posting job reports the failure. If the runner itself was cancelled or lost
before it could save the result, the original reservation links to the run. Check the run and any personal
receipt before retrying. [Personal recovery](COLLABORATION.md#where-the-model-runs) explains which pass can resume.

Sheriff replaces the progress comment with the plan or a failure note. A failed plan leaves
the issue description alone. The model job can succeed by saving a failure record. In v1.15.4 and later the
posting job fails if no plan was produced and no newer plan took its place. A pause before
the model call consumes no failure round. With [individual billing](COLLABORATION.md#where-the-model-runs),
ask the operator to check the receipt and reconcile provider usage before another attempt.

## Requirements

- Admin rights on the repository.
- [GitHub CLI](https://cli.github.com), logged in.
- Python 3.9 or newer.
- For repository billing, a Claude subscription and optionally an OpenCode Go or Zen key ([Reviewers](#reviewers)).
  For individual billing, an isolated Linux runner with access to authorized credentials before the first AI job.
- Runners: Sheriff runs on every pull request event, by default on GitHub-hosted runners, which bill Actions minutes on
  private repositories. Plan for self-hosted ones ([Runners and Actions minutes](#runners-and-actions-minutes)).

## Install

```sh
gh extension install nick-the-dev/gh-sheriff
gh sheriff install --repo owner/name
gh sheriff doctor --repo owner/name
```

Choose who pays before Sheriff writes any settings or asks for credentials. There is no default.
For scripts and `--yes`, pass `--personal` or `--shared` on first install. This also applies to
`--dry-run` without a terminal. Reinstalling keeps the saved choice, including shared billing on older
installations. Sheriff refuses `--shared` on a repository already configured for individual accounts.

`install` sets a repository up for the first time. It works for organisations and personal accounts and is safe to
re-run: it adds what is missing, rewrites the `Sheriff` ruleset only when it differs from the current rules, closes older
install pull requests and keeps the modes you chose. `install --dry-run` changes nothing and prints every change it would
make. A repository that already has Sheriff takes new releases with [`gh sheriff update`](#updates). `install`:

1. Creates two environments only the default branch can use: `sheriff` (the GitHub App key) and `sheriff-review`
   (the reviewer keys).
2. Creates a GitHub App for your account and [sets up its icon](#sheriff-icon). Only this App can post `Review` and `Merge gate`.
3. Asks which reviewers to use. With `--shared`, it stores their keys in `sheriff-review`. With `--personal`, it sets
   `SHERIFF_PERSONAL=on` and skips AI keys. Reinstalling and `gh sheriff models` respect that setting. A new install also turns planning on (`--plan off` skips it) and
   sets `SHERIFF_PLAN_SINCE`; if the App cannot post plans yet, planning stays off and `install` prints how to grant
   the permission. A new install merges one pull request per deploy; `--merges bundle` batches them ([Merges](#merges)).
4. Opens a pull request adding `.github/workflows/sheriff.yml` and `sheriff-relay.yml`, which Sheriff reviews and which
   merges itself. `sheriff.yml` lists your workflows that run on pull requests, so the merge gate re-runs when one
   finishes (those runs never start a review); run `install` again after adding or renaming one.
5. Turns on auto-merge and creates a ruleset named `Sheriff` on the default branch. It requires a pull request,
   `Review` and `Merge gate`, and every review thread resolved, and it blocks deletion and force-pushes. Your existing
   required checks are kept. With individual accounts and no `SHERIFF_RUNS_ON`, installation leaves merge
   rules unchanged even with `--yes`. Set up the isolated runner and verify a payer before running
   `gh sheriff install` again to require reviews.
6. Adds four issue fields to your account and a Projects board named `<repo> work`, or the existing board you name with
   `--project-name` (saved as `SHERIFF_PROJECT`), then turns work state on and sets `SHERIFF_WORK_STATE_SINCE` (skip
   with `--no-work-state`). Re-running `install` on an existing install never turns work state on; use
   `gh sheriff update --work-state on`.

### Sheriff icon

Sheriff includes its [icon](assets/sheriff.png) in published plans and reviews automatically.
GitHub manages the avatar next to the bot's name separately. One avatar applies to every repository using that App.

On a new App registration, `install` can upload the bundled PNG through GitHub's settings page.
For automated upload, install Python Playwright and its Chromium browser in the Python environment that runs Sheriff
(`python3 -m pip install playwright`, then `python3 -m playwright install chromium`). Sign in to GitHub as an
App manager in the temporary browser when prompted. Sheriff selects the file and clicks **Set new avatar**.
Reinstalling or rotating a key preserves an existing App's avatar.

To replace an existing avatar, run `gh sheriff avatar --repo owner/name`. With `--no-browser`, or if automation
is unavailable, Sheriff prints the App settings and image links. In **Display information**, choose **Upload a logo**,
select the PNG and click **Set new avatar**. See [GitHub's badge instructions](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/creating-a-custom-badge-for-your-github-app).

## Updates

Sheriff is released as versions (`v1.0.0`, `v1.1.0`, ...), each an immutable tag with
[release notes](https://github.com/nick-the-dev/gh-sheriff/releases), also kept in [CHANGELOG.md](CHANGELOG.md), that
flag anything breaking. `v1` is a tag that always points at the latest `v1.x` release. While Sheriff is in beta, a
breaking change can still ship within `v1`. A change that existing installs must run `gh sheriff update` for, to keep
working, ships as `v2`; a new feature that needs the new workflow file says so under **Upgrading** in its notes.

To take a release on a repository that already has Sheriff:

```sh
gh extension upgrade sheriff
gh sheriff update --dry-run   # prints every change; nothing is written
gh sheriff update
```

`update` opens the trigger-files pull request only when the templates changed, rewrites the `Sheriff` ruleset only when
it differs, and, while work state is on, adds missing issue fields, board columns, views and open task issues, and sets a
variable a release needs (such as `SHERIFF_WORK_STATE_SINCE`) when it is missing. It never touches secrets or keys,
reviewer models, the plan, merge or updates modes, custom Status options or existing views. It adds missing Stage options to a default Status field.
Feature switches change only when requested. A second `update` changes nothing. On a repository without Sheriff it stops and points to `install`.

On an existing individual-account installation, use `gh sheriff update --issue 42` as the person who
accepted the upgrade task. Replace 42 with its open issue number. The same flag works on `install`.
When files change, Sheriff links the generated pull request to that task and includes its ID in the title.
It never accepts the cost for you. No issue is needed to bootstrap a new install.

Work state is an explicit choice on an existing repository. `gh sheriff update --work-state on [--project-name "<board>"]`
turns it on with `SHERIFF_WORK_STATE_SINCE` set to now, so issues closed before it are never reopened, and reuses the
board you name; `--work-state off` turns it off and keeps the fields, the board and every Stage. With `--dry-run`, turning
it on also previews the first sync: how many tasks it would move, reopen and close.

`gh sheriff install --updates` chooses how your repository takes releases. Running `install` without it keeps the current
mode; in pinned mode it pins the release of your `gh sheriff`, so upgrading the CLI and running `update` moves the pin:

| Mode | Your `sheriff.yml` runs | Updates arrive |
|---|---|---|
| `auto` (the default) | `@v1` | At once, with every release |
| `pinned` | `@v1.0.0`, the release your `gh sheriff` is | As a Dependabot pull request per release, which Sheriff reviews and you merge when ready. Dependabot waits out its cooldown first (3 days after a release by default; `cooldown: default-days: 0` in `.github/dependabot.yml` removes it). `install` adds `.github/dependabot.yml` for GitHub Actions if you have none; if you have one without a `github-actions` entry, it tells you to add one |

`gh sheriff doctor` reports the mode, the release your workflow runs and the latest release, and recommends
`gh sheriff update` for anything an existing install lacks.

## Planning

With `SHERIFF_PLAN=on`, a smart model writes a plan on each task issue before work starts. The plan is a comment from
Sheriff's App with eight sections:

- **Priority**: how urgent the task is, with one sentence why (scale below).
- **Decision needed**: `None.`, or the question a person must answer before work starts ([Planning](#planning)).
- **Problem**: what is wrong or missing, and why it matters.
- **Solution space**: the options, with web research where it changes the answer, and why the others were rejected.
- **Chosen approach**: the design, the files to change, edge cases and risks. It is the minimal readable change: the
  smallest diff that solves the problem and still reads clearly, with no clever compression, drive-by refactors or
  speculative options.
- **Tests**: the tests that prove the change, failing before and passing after.
- **Production check**: how to verify it after release.
- **Out of scope**: what the task must not touch.

Plans and reviews use plain language for someone who knows the project but not that part of the code: short sentences,
everyday words, each section or finding led by one sentence stating its point, and terms or internal names explained
on first use.

**Priority.** Sheriff labels the issue with the planner's judgement:

| Label | Meaning |
|---|---|
| `priority:P0` | Production is broken or unsafe now: users cannot use a core feature, data is lost or wrong, a security hole is open, or trading figures shown to users are wrong. |
| `priority:P1` | A real problem with a workaround, or work that blocks other work. This week. |
| `priority:P2` | A normal fix or improvement. The default. |
| `priority:P3` | Nice to have, cleanup, someday. |

Change the label to override. Sheriff never changes or removes a priority label a person set; a replan re-judges only
Sheriff's own label. Your agents can pick work by these labels.

**Decisions.** When the issue asks for approval or a choice before building, or only someone responsible for the
project can decide, the plan's second section holds the question: one line per option and the planner's
recommendation. Sheriff then labels the issue `sheriff:needs-decision` and posts a comment that @mentions the issue's
author, or the logins in `SHERIFF_DECIDERS`, with the question. A reply from an admin, a maintainer or one of those
logins on the labelled issue is the answer: Sheriff writes the next plan from it and removes the label once no
question is left. Replies count against the plan budget like a replan. The review blocks a pull request that builds a
plan whose question is still open, and your agents should skip labelled issues ([Picking work](#picking-work)). Workflow files from before 1.1.0 do
not start on replies; run `gh sheriff update`, or comment `/sheriff replan <your answer>`.

**Prerequisites.** At planning time Sheriff checks the first ten direct GitHub blockers. For issues in the same
repository it shows the planner the number, state, title and first 600 characters of the description. It flags
omissions. The plan and tests should account for changes that have yet to land on the default branch.

**Pictures.** Images attached to the issue or to a trusted comment (GitHub attachments only, at most 10, 5 MB each,
PNG, JPEG, GIF or WebP) are downloaded for the planner, which looks at them; the plan says when one could not be read.

**Which issues.** Only task issues, whose title starts with a task ID (`<ID>: ...` or `<ID> #n: ...`; task tracking
reads only the first form); never Decision issues or pull requests. An issue a person opens without an ID is renamed first, when it would be planned:
`<WORDS>-<number>: <title>`: three title words (short words such as "a", "the" or "on" dropped, each word cut to 12
characters) plus the issue number, so `Login page broken on mobile` (#57) becomes
`LOGIN-PAGE-BROKEN-57: Login page broken on mobile`. Sheriff posts a progress comment when planning starts.
Issues opened by bots are not renamed.

**Title-only issues.** After posting the first plan, Sheriff fills an empty description with
the opening paragraph of the plan's Problem section and a link to the original plan. It uses
the issue title if the paragraph is missing, too long or contains unsafe markup. Sheriff
checks the description again before writing and leaves existing text alone. Replans stay
in the comments. The latest plan and its open questions still govern the work.

**Who triggers planning.** Sheriff starts planning on issues opened by a bot, an admin, a maintainer or a login
in `SHERIFF_ACK_AUTHORS`. For other authors, one of those trusted users comments `/sheriff plan`. Only trusted
authors' comments reach the planner. Sheriff skips already planned issues and never plans open issues in bulk.

With personal accounts, the author must also opt in. If the first plan pauses for account setup or consent,
the task keeps its ID and appears in **Needs human** with instructions. Resolve the account issue or arrange
[sponsorship](COLLABORATION.md#how-ownership-changes), then have a maintainer comment `/sheriff plan` on
the same issue. The first successful plan clears the hold unless it asks a decision question.

**The plan binds the pull request.** `Merge gate` stays pending ("needs a Sheriff plan on #N") until the task issue has
a current plan, and the review checks the pull request against it: a different approach, files outside the plan or
missing planned tests, without a replan, block. Only a plan comment by Sheriff's App counts, so nobody can paste one in.
A pull request's task issue is the one it closes, else the open issue whose title starts with the ID in the pull
request title (`(LOGIN-FIX)`). Pull requests with neither are not gated.

**Changing a plan.** Comment `/sheriff replan <reason>`. The planner checks the reason against the code instead of
obeying it, and writes the next version. The gate and the review use the latest version, and a new version allows one
more review of an unchanged pull request head.

**Budget.** An issue gets at most `SHERIFF_PLAN_ROUNDS` plans (default 3). Then Sheriff posts a budget notice, and an
admin, a maintainer or a login in `SHERIFF_UNLOCK_AUTHORS` comments `/sheriff plan` to allow one more; whoever asked
for the replan can't unlock it. Two planner failures in a row (a crash, a timeout or a plan that fails the format check)
also post the notice, and a maintainer's `/sheriff plan` allows another try.

**Web access** is set by `SHERIFF_PLAN_WEB`, for a `claude:` planner; an `opencode:` planner gets no web access:

| Value | Planner can | Risk |
|---|---|---|
| `search` (default) | Search the web | Low: it never fetches a URL |
| `allowlist` | Search, and fetch pages on the domains in `SHERIFF_PLAN_FETCH_DOMAINS` | Text in an issue can make it fetch from those domains only |
| `any` | Search, and fetch any URL | Text in an issue could make it send what it has read to an outside URL |

Use `any` only if you trust everyone who can open issues: the planner is read-only with no shell, but a fetch is an
outbound request.

**Exemptions.** Pull requests opened before `SHERIFF_PLAN_SINCE` are not gated; `install` sets it when planning is
switched on, and switching on again after off restarts it. In an emergency an admin labels a pull request
`sheriff:no-plan`, and the gate says so in its description.

**App permission.** Posting plans and naming issues need the App's repository permission Issues: Read and write; Apps
created by an earlier Sheriff only have read. Set it in the App's settings (Permissions > Repository permissions >
Issues), save, then accept the permission request on the installation (an organization owner has to). Until then a new
install leaves planning off and `--plan on` stops with these steps. `gh sheriff doctor` checks it, and
`gh sheriff stats` lists plans next to reviews, outside the smart-model share.

## Merges

`SHERIFF_MERGE_MODE` sets how many pull requests merge per deploy; a new install sets `serial`.
`gh sheriff install --merges bundle` (or `--merges serial`) switches it, and `install` without `--merges` keeps it.
Bundles need the `sheriff.yml` from this Sheriff version; an older one stays serial.

**Serial (the default).** One pull request per deploy: only the lowest-numbered auto-merge pull request that would pass
gets a green `Merge gate`, and with production checks configured only once the last merge is deployed. The others wait
with "one merge per deploy: waiting for #N".

**Bundle.** Up to `SHERIFF_BUNDLE_MAX` (default 5) merged pull requests wait for one deploy. Sheriff counts the commits
merged since the commit production serves: the `sha` from `SHERIFF_VERSION_URL`, else the newest successful run of
`SHERIFF_DEPLOY_WORKFLOW` on the default branch. Prefer `SHERIFF_VERSION_URL`: if your deploy workflow lets a replaced
run conclude success, that run can name a newer commit than production serves, so Sheriff counts too few merges and a
bundle can pass the cap. Free slots go to the lowest-numbered auto-merge pull requests that would pass; the others wait
with "waiting for a bundle slot behind #N", or "bundle full: K merged pull requests wait for the deploy".

A deploy in progress doesn't hold a bundle back (production may serve an older commit while a run is still going). A
failed deploy does: if the newest finished run of `SHERIFF_DEPLOY_WORKFLOW` on the default branch (skipped and
cancelled runs aside) did not succeed, every pull request waits until a deploy succeeds, and a failed deploy of the
default branch's head fails them all. A version or health endpoint that doesn't return 200, or a count Sheriff can't
read, also blocks every pull request. `SHERIFF_OVERRIDE` lets one pull request, such as a revert, merge past a full
bundle or a failed deploy.

Nothing caps a bundle when Sheriff has nothing to count from: neither `SHERIFF_VERSION_URL` nor
`SHERIFF_DEPLOY_WORKFLOW` is set (`gh sheriff doctor` warns about it), or only the deploy workflow is set and has no
successful run on the default branch yet. With squash merges one pull request is one commit; merge commits or rebase
merges fill a bundle sooner.

**The trade-off.** Each pull request in a bundle is still planned, reviewed and tested on its own, and the rest of the
gate is unchanged. The combination is tested only after it merges, by the default branch's CI and the deploy's health
check; if that fails, you bisect or revert up to `SHERIFF_BUNDLE_MAX` pull requests instead of one.

Set `cancel-in-progress: true` in the `concurrency` of the workflow that builds what you deploy, so a bundle builds and
ships once, at its newest commit, instead of once per merge.

## What your agents need

Sheriff reports through check runs, commit statuses and pull request reviews. To work that loop on their own, the
identity your agents push with (a GitHub App, a bot account or a fine-grained token) needs these repository
permissions:

| Permission | Why |
|---|---|
| Contents: read and write | Push branches |
| Pull requests: read and write | Open pull requests, turn on auto-merge, read Sheriff's review |
| Issues: read and write | Comment on task issues, reply to people and claim tasks |
| Checks: read | Read the `Review` check run and why it failed; without it an agent can't see Sheriff's verdict |
| Commit statuses: read | Read `Merge gate` and why it is pending |
| Actions: read and write | Read CI logs, and re-run a flaky job instead of pushing an empty commit |
| Workflows: read and write | Push changes under `.github/workflows/`, which GitHub refuses without it |
| Projects: read and write | Only if your agents move items on an organisation's work board themselves |

None of these lets an agent merge on its own: the `Sheriff` ruleset still requires `Review` and `Merge gate`, which
only Sheriff's App can post.

## Recommended setup with T3 Code

### Quiet personal workers

For a repository with personal accounts, planning and task fields, use one local workflow per GitHub
account and repository. Open the trusted checkout in T3 Code, enable **Settings → Labs → Workflows**,
and configure your own GitHub CLI login and coding provider. Use the same host and T3 home for installation
and execution. The installer checks repository access and the configured provider instance. Actual model access
and quota can still fail when an agent starts.

Run these commands in the repository on the host running T3. You need Git, Python 3, GitHub CLI,
the T3 CLI and Sheriff v1.14.0 or later. Run `gh auth login` first if this host has no personal GitHub login.
Use `gh extension upgrade sheriff` instead of the install command if the extension is already present.

```sh
gh extension install nick-the-dev/gh-sheriff
gh api user --jq '[.login, .id]'
t3 workflow list
gh sheriff task status --mine --json
gh sheriff workers install --login alex --dry-run
gh sheriff workers install --login alex --observe
# Pause any old workers and reconcile claims and open PRs before allowing writes.
gh sheriff workers install --login alex --check 'make check' --only 42
```

Replace `alex` with the login you verified, `make check` with your test command and `42` with one task
you have already accepted. A maintainer enrolls your numeric ID for planning and review separately.
Run again without `--only` after the pilot. If you select a different provider, include `--model instance:model`
even for observation and dry runs. Keep T3 running on the selected host.
Supply every desired option each time. The check is an executable with arguments, run in the task worktree
without a shell. Use a trusted wrapper if it needs multiple commands. Checks must work in a fresh checkout.
To use Vaultwarden, include `--refs /absolute/path/to/worker.refs` on every installation. That file contains
one `GH_TOKEN=vw://item-name` reference. Keep it outside the checkout. The workflow passes the writer
credential to its GitHub operations only. Use separate accounts and a trusted machine. A worktree
isolates changes but cannot sandbox an agent with access to your host.

- The default is accepted tasks only. Adding `--accept-own --login alex` lets your first successful personal
  claim accept your own unaccepted issues and their future AI costs. See [handoffs](COLLABORATION.md#whose-worker-picks-up-a-ready-task).
- Each five-minute scan uses Sheriff's ready order and checks the owner, current plan, dependencies, labels,
  claims and open PRs. Empty scans skip without an agent. The board mirrors task state.
- The default coding route is `opencode:opencode-go/deepseek-v4.1-flash`. Override it with `--model instance:model`.
  Tasks labeled `model:smart` wait unless you add `--smart` (Claude Opus 5.5) or `--smart instance:model`.
  Start with one slot. `--slots` permits up to four total, three ordinary and one smart. Keep the default
  permission mode unless you have explicitly approved a different T3 runtime for this checkout.
- The workflow uses `.worktrees/<ID>` and `ai/<ID>`. It verifies ownership before paid work and publishing,
  checks the tested tree, includes the agent’s task-specific verification in the new PR description,
  and waits for feedback without a coding slot. Reports can quote a local test origin such as
  `http://localhost:4173`. Sheriff displays it as `http[:]//localhost:4173`. It only posts replies to
  comments it supplied to the agent and checked again before posting.
  A person merges by default. It never authorizes someone else's
  PR, unlocks review rounds or supplies release evidence. Reconcile an uncertain claim before retrying.
- Click outside the terminal and press **Cmd+K** on macOS or **Ctrl+K** on Windows or Linux.
  Choose **Open workflows** in the command palette. **All runs** shows steps and **Needs you** lists questions.
  Use `t3 workflow list --status skipped` to see idle scans and `t3 workflow show RUN_ID` to inspect one.
  If a task waits, check the selected GitHub login, acceptance, plan, dependencies, labels, existing claim,
  branch and PR. A model approval can also wait in the agent step. Resolve the cause before resuming.
  A closed PR ends the run. A reopened issue or handoff requires inspection before starting again.
- Reinstall with `--observe` to stop new writes and starts. Cancel or drain active runs, keep edits, and check
  claims, branches and PRs before restoring a prior schedule. An in-flight operation may finish. Archive an
  older definition outside the workflow directory only after draining it. Reinstalling the same definition
  preserves the worker ID and existing runs.

#### Resuming a paused publication

If a v1.20.0 run passed its checks and paused at `publish` because its saved report cited an earlier
issue, v1.20.1 can render one incidental number in ordinary prose. For example, “the existing #314
checks” becomes “the existing No. 314 checks”. Only Sheriff adds the closing link. Authors should
still omit references. Ambiguous numbers, closing instructions and links require supervision.

1. Use `t3 workflow show RUN_ID` to confirm the paused step and successful test. Check the claim,
   pending decisions, tested worktree, branch and any existing PR. Keep the edits and the original run.
2. Run `gh extension upgrade sheriff` and repeat the original `gh sheriff workers install` command
   from the same checkout with **all** the same options. Preview with `--dry-run` first. The v1.20.1
   helper refresh uses the same workflow definition as v1.20.0. Stop if the definition differs.
3. Use `t3 workflow resume RUN_ID` once. T3 retries the failed step with the saved result and tree.
   Confirm one PR with the expected head, verification evidence and one closing link. If publication
   still pauses, inspect the reason privately. Leave the journal intact and avoid a second coding run.

#### Optional branch updates

Starting with v1.17.0, a contributor can let their personal T3 worker bring a stale PR up to date.
Install Git 2.38 or newer. The repository needs the strict checks described below. Each contributor
chooses independently. Repeat your other options and remove `--dry-run` to enable it.

```sh
gh sheriff workers install --login alex --check 'make check' --auto-update --dry-run
```

Only new tasks started with this option qualify. Sheriff checks your login, active claim, acceptance,
plan, PR author, branch and clean worktree again before asking GitHub to merge the current default
branch into that exact PR head. A handoff, fork, draft, pending auto-merge request or outside edit
requires supervision. It never updates an existing PR just because you installed the worker.

Sheriff verifies the resulting parents and tree before advancing the local branch. CI and Sheriff review
run again on the new commit under the existing account and review limits. An unchanged patch still has
a different base, so an earlier verdict cannot authorize it. After two automatic updates or a conflict,
check **Needs you** in T3. Inspect both branches and any pending writes before retrying or taking over.
Reinstall without `--auto-update` to turn it off. This option grants no merge authority.

When upgrading an older workflow, drain runs and move its generated `.ts` file out of `~/.t3/workflows`
(or your configured workflow directory) before reinstalling. Keep the matching Sheriff data directory
so the worker retains its identity.

#### Optional automatic documentation merges

Sheriff v1.15.0 or later offers two separate choices. First, the maintainer enables strict freshness
for every PR to the default branch. This can require another build and review after a teammate merges.
Use the name of a real GitHub Actions job that runs on every PR, as displayed in the checks list.
If that job is already required and pinned to GitHub Actions, omit its name after `--strict-checks`.

```sh
# New repository with personal planning, review and task tracking
gh sheriff install --personal --strict-checks "Tests"
# Or an existing installation
gh sheriff update --strict-checks "Tests" --dry-run
gh sheriff update --strict-checks "Tests"
```

Complete personal account onboarding before the final install. An update that needs workflow file changes
also needs the [accepted update task](#updates). Future updates retain strict checks. The option never
enables a worker on another person's machine.

Second, after a supervised pilot, each contributor can choose GitHub native auto-merge for new documentation
tasks. Repeat your other worker options. Preview first, then repeat without `--dry-run`.

```sh
gh sheriff workers install --login alex --check 'make check' --auto-merge-docs --dry-run
```

The worker checks the effective rules at install and merge time. It requires strict freshness, resolved
conversations, at least one pinned GitHub Actions job, both pinned Sheriff checks, squash merging,
auto-merge and no writer bypass. All required CI jobs must pass. The plan, claim, accepted owner,
PR author, reviewed head and base are checked again before the merge.

Only the worker owner's own P2 or P3 issues marked **Release only** qualify, on the ordinary model route.
The entire diff must add or edit ordinary non-executable Markdown files in `docs/` or the root `README.md`.
Use letters, numbers, underscores and hyphens for names. Agent instructions, deletions, renames, code,
live checks and handoffs stay manual. Without `--auto-update`, a stale branch needs a supervised update.
Before requesting a merge, the worker can yield to code PRs on the same base for up to three five-minute
waits per documentation PR. It considers the first 30 open PRs, looking for a clean PR, a successful
review or an auto-merge request. This courtesy delay gives code a chance to land first. It never blocks
another writer and all normal checks still apply after the wait.
The worker requests `gh pr merge --auto --squash --match-head-commit` only once GitHub reports the reviewed
PR clean. If GitHub queues it instead, the worker tries to cancel its own pending request and stops for
inspection. Check GitHub after interrupted writes. Reinstall without `--auto-merge-docs` to revoke future
requests. Inspect any in-flight merge before changing ownership. Production verification is a
[separate step](#following-up-on-live-checks).

#### Optional automatic code merges

Starting with v1.20.0, a personal worker can merge code inside paths you choose. Use an exact
file name or a directory with a trailing slash. Repeat your other installation options.

```sh
gh sheriff workers install --login alex --check 'make check' --auto-update \
  --auto-merge-code src/ --auto-merge-code tests/ --dry-run
```

Check the writer, paths and required checks, then repeat without `--dry-run`. By default this
applies to new tasks only. To include existing PRs from this worker, add their numbers in preferred
order, for example `--include-open-code 12 17`. All ownership, review and path checks still apply.
Listing a PR cannot adopt a branch or transfer a claim. Reinstall without both code options to revoke
permission. Keep any documentation and branch update options you still want.

The worker requires serial mode, strict branch protection, no writer bypass, resolved conversations
and pinned CI and Sheriff checks. The issue must be your own accepted P1, P2 or P3 task on the
ordinary route, marked **Release only** or **Live check**. The complete diff must stay in scope and
include code. Hidden paths, agent instructions, CODEOWNERS, deletions, renames, executable files
and symlinks require supervision. Documentation-only changes follow the separate rule above.

Before writing, Sheriff rechecks the task, plan, claim, PR, clean worktree, final review for this
head and base, every required check and the merge gate. An overridden gate cannot qualify. The
worker asks GitHub to squash the exact commit once. It leaves no pending auto-merge request.
If a write is interrupted, inspect the PR before retrying. A live check still needs separate evidence.

Earlier PRs in an existing batch get up to three five-minute waits to go first. With one coding slot,
a successful automatic branch update gives its checks up to 30 minutes before another branch updates
against the same base. A new base ends that wait immediately. The two-update limit still applies.

### Scheduled prompt for shared workers

Start with one scheduled worker on a machine you keep online. T3 Code starts the coding agent. Sheriff runs planning
and review in GitHub Actions. You can also give the prompt below to a coding agent by hand.

1. [Install Sheriff](#install) with planning and work state on. Run `gh sheriff doctor` to check the setup.
2. Open the repository in [T3 Code](https://t3.codes). Install `gh-sheriff` v1.4.0 or later in the worker's
   environment. Authenticate `gh` as a [worker App or bot](#what-your-agents-need) and check that
   `gh sheriff task status --json` works. Keep Sheriff's App key and reviewer credentials out of the worker.
3. **Tasks without an `agent:*` label go to T3 Code by default.** An explicit `agent:t3` also works. Any other
   agent label, such as `agent:lobehub` or `agent:manual`, keeps T3 Code from picking up the task. This rule
   lives in the worker prompt. You or your automation apply routing labels. [Sheriff's planner](#planning)
   sets priority and flags open decisions, leaving worker selection to you. Preview the matching ready tasks
   before enabling the schedule.

   ```sh
   gh sheriff task status --json | jq '.ready[] | select(.labels | all(.[]; . == "agent:t3" or (startswith("agent:") | not))) | .id'
   ```

4. In [Settings → Scheduled tasks](https://t3.codes/docs/project-settings#scheduled-tasks-and-webhooks), choose
   this project and a coding model. For individual accounts, apply the ownership filters below before enabling the worker. Run every 10 minutes with **One thread (fresh session each run)** and use
   this prompt:

```text
Set SHERIFF_AGENT=t3-1 for every command. Read the repository's agent instructions and run
gh sheriff task status --json. Work on at most one task per run. For both new and resumed work,
accept tasks with no agent:* label or only agent:t3. Skip any task with another agent:* label.

First look in stages for a Candidate or In progress task claimed by t3-1. Resume its worktree
and PR if they exist. If waiting for a person's answer, check the issue and stop if unanswered.
If you hold no such task, take the first eligible item in ready. Read the plan on the issue
before starting or resuming work. Skip tasks without a current Sheriff plan or with an open
plan decision. Stop if there is no eligible work.

Run gh sheriff task claim <ID> before starting and again before pushing. Stop if it fails.
For new work, create a separate worktree on ai/<ID> from the default branch. Follow the plan,
write and run tests, push the branch and open a PR whose title ends in (<ID>). Include exactly
one closing reference to the task in its body, such as Closes #42.
Mark it ready for review. Fix failing checks and Sheriff findings. Answer human PR comments
and end the reply with <!-- sheriff-ack --> on its own line. If you need a person's decision,
run gh sheriff task ask <ID> --question "..." and stop. Once answered, act on the reply and
run gh sheriff task ask <ID> --clear.

If checks are pending, leave the PR for the next run. When Review, Merge gate and the required
checks pass, enable auto-merge for the reviewed head and end the run.
```

Check the first run in T3 Code and the issue's `Claimed by` field on GitHub. Later runs use that claim to find the
same work. Your deploy workflow ships the merge. For tasks requiring a live check, a person or a separate agent
still needs to [verify the result in production](#tracking-work-with-issues-and-projects).

**Who pays?** Each scheduled run uses the AI account configured in T3 Code, even when it only checks for work.
With shared billing, Sheriff's plans and reviews use the [repository's credentials](#reviewers).
The example above lets workers pick up any matching issue. For [multiple collaborators](COLLABORATION.md),
use `task status --mine --json` and `task claim <ID> --mine` with a personal GitHub login to pick up your
own or explicitly accepted tasks. Shared Apps must use `--owner-id` with that worker’s authenticated owner on both commands and wait for acceptance. Enabling [personal accounts](COLLABORATION.md#runner-setup) separately
lets the author fund planning and the accepted owner fund subsequent replans and reviews.

**Scaling up.** Replace `t3-1` in the prompt with a unique name for each worker. To reserve harder tasks for a
stronger model, have its worker require `model:smart` and the others skip that label. A task with just
`model:smart` still goes to T3 Code. See [Picking work](#picking-work) for how claims and competing workers interact.

## Reviewers

Sheriff uses two kinds of model. An optional cheap model does the first review of every push; a smart model writes the
plans and does the final review, by default Claude Opus (`claude:claude-opus-5-5`). Both are settings you can swap.
Claude models run on a Claude subscription, not an Anthropic API key:

| Subscription | Use it for | Model setting | Key |
|---|---|---|---|
| Claude (any plan that includes Claude Code) | The smart review and the plan, or a cheap review with a small model | `claude:claude-opus-5-5`, `claude:claude-haiku-5-5` | `CLAUDE_CODE_OAUTH_TOKEN`, from `claude setup-token` |
| [OpenCode](https://opencode.ai) Go or Zen | The cheap review | `opencode:opencode-go/deepseek-v4.1-flash`, or another `opencode:` model | `OPENCODE_API_KEY` |
| [ChatGPT through OpenCode](COLLABORATION.md#temporary-first-reviews-and-chatgpt) | Personal first reviews only | `chatgpt:gpt-6-luna` in the runner account map | Separate short-lived access credential from the person's vault |

On shared accounts, set `SHERIFF_PLAN_MODEL` or `SHERIFF_REVIEW_MODEL` to `claude:claude-opus-5-5+fable`
to let Opus consult [Fable 5.2](https://code.claude.com/docs/en/advisor) when needed. Use plain
`claude:claude-opus-5-5` to turn it off. First passes always run without this advisor.
[Individual accounts](COLLABORATION.md#runner-setup) must opt in separately for each stage.
Consultations use the same Claude account and can consume usage credits depending on its plan.
Sheriff includes both models in the stage totals. The usage record includes `fable_input` when
Claude Code reports Fable usage. If Claude Code refuses to start because the advisor needs usage
credits, Sheriff starts the same Opus model without the advisor and says so in the plan or review.
This only happens before a model response. No other error triggers this fallback. The next job
checks advisor availability again. Changing a token alone does not grant access to usage credits.

Sheriff does not accept Anthropic or OpenAI API keys for these subscription routes.

`gh sheriff models` changes reviewers. `gh sheriff stats` shows the smart model's share of the review work and its
cost, and exits with an error when the share of tokens without cache reads is above `SHERIFF_SMART_SHARE_LIMIT` (or
`--limit`, default 10%), judged from 10 reviews on.

## Commands

| Command | Description |
|---|---|
| `gh sheriff install` | Set up a repository. Flags: `--repo`, `--strict-checks [CI_JOB]`, `--issue NUMBER`, `--personal` or `--shared`, `--first-pass`, `--review-model`, `--plan on\|off`, `--merges serial\|bundle`, `--no-work-state`, `--project-name`, `--no-files`, `--no-browser`, `--dry-run`, `--new-key` (store a fresh App key), `--rotate-secrets` (replace reviewer keys), `--updates auto\|pinned`, `--yes` |
| `gh sheriff avatar` | Set the installed App's icon across its repositories. Use `--repo owner/name` to select the App or `--no-browser` to print the setup links. |
| `gh sheriff update` | Bring an existing install to this release, keeping every setting you chose. Flags: `--repo`, `--strict-checks [CI_JOB]`, `--issue NUMBER`, `--dry-run`, `--work-state on\|off`, `--project-name` |
| `gh sheriff doctor` | Check the setup and print what to fix. Flags: `--repo`, `--no-work-state`, `--project-name` |
| `gh sheriff models` | Choose the cheap and the smart reviewer. Flags: `--repo`, `--first-pass`, `--review-model`, `--rotate-secrets` |
| `gh sheriff account add` | [Register a collaborator](COLLABORATION.md#runner-setup) in the trusted runner's repository map using numeric IDs and vault item references |
| `gh sheriff account list --repo-id ID` | Show local enrollment, automatic planning, providers and model choices without reading credentials |
| `gh sheriff stats` | Show review and plan usage and cost. Flags: `--repo`, `--prs` (default 50), `--limit` (default 10) |
| `gh sheriff task new "<title>"` | Create a task issue at Stage Candidate and add it to the board. Flags: `--id`, `--type`, `--verify` (default Live check), `--body-file`, `--project`, `--blocked-by <ID>` and `--blocks <ID>` (repeatable) |
| `gh sheriff task show <ID>` | Print one task as JSON, with the same fields as `status --json` |
| `gh sheriff task set <ID>` | Set fields Sheriff can't infer: `--stage Parked`, `--next "..."`, `--verify` |
| `gh sheriff task verify <ID> --evidence-file F` | Record production evidence for a release or a completed manual check with no pull request. Accepts an issue number even without a task ID |
| `gh sheriff task ask <ID> --question "..."` | Ask a person: labels the issue `sheriff:needs-person`, @mentions and assigns them; the task leaves `ready` until `--clear`. Flags: `--to <login>` (repeatable; default `SHERIFF_DECIDERS`), `--clear` |
| `gh sheriff task drop <ID> --reason "..."` | Close a task as not planned with the reason as a comment, and release its claim |
| `gh sheriff task claim <ID>` | Record who works on a task before the work starts; exits 1 if someone else holds it. Flags: `--by` (default `SHERIFF_AGENT`, else your gh login) |
| `gh sheriff task release <ID>` | Clear a task's claim. Flags: `--by`, `--force` (someone else's claim) |
| `gh sheriff task status` | List open tasks, closed tasks awaiting deployment or verification, ready and blocked tasks, and comments waiting for a reply (`--json` for agents) |
| `gh sheriff task sync [--apply]` | Move each task's `Stage` from pull request and release facts, which CI runs (a dry run without `--apply`; `--task`, `--pages`) |
| `gh sheriff task board-status [--apply]` | Mirror this repository’s issue stages. Preview by default. Use `--project` to select the board, `--enroll-since <UTC timestamp>` to add missing issues and repeat `--issue <number>` to limit the scan. |
| `gh sheriff task reply <ID> --body-file F` | Reply to a person's comment on an issue |

## Configuration

All settings are optional repository variables.

| Variable | Default | Description |
|---|---|---|
| `SHERIFF_PERSONAL` | Chosen at install | `off` or unset uses shared keys. `on` selects individual accounts. Missing authorization or credentials pause work. The model settings below become defaults for each payer. |
| `SHERIFF_FIRST_PASS` | none | Cheap reviewer, e.g. `opencode:opencode-go/deepseek-v4.1-flash` |
| `SHERIFF_REVIEW_MODEL` | `claude:claude-opus-5-5` | Smart model for the final review |
| `SHERIFF_FIRST_PASS_ROUNDS`, `SHERIFF_REVIEW_ROUNDS` | `3`, `3` | Reviews allowed per pull request |
| `SHERIFF_PLAN` | `on` for a new install whose App can post plans, else off | `on` turns planning on; anything else is off |
| `SHERIFF_PLAN_SINCE` | set by `install` | Pull requests opened before this time (UTC, `2026-11-22T00:00:00Z`) need no plan |
| `SHERIFF_PLAN_MODEL` | `claude:claude-opus-5-5` | Smart model for plans |
| `SHERIFF_PLAN_ROUNDS` | `3` | Plans allowed per issue |
| `SHERIFF_PLAN_TURNS` | `40` | Turns the planner may take per plan |
| `SHERIFF_PLAN_WEB` | `search` | `search`, `allowlist` or `any` ([Planning](#planning)) |
| `SHERIFF_PLAN_FETCH_DOMAINS` | none | Comma-separated domains the planner may fetch, with `allowlist` |
| `SHERIFF_VERSION_URL` | none | A URL returning JSON with the deployed commit as `sha`, used for `Merge gate` and Released |
| `SHERIFF_HEALTH_URL` | none | `Merge gate` fails, and no task becomes Released, unless this URL returns 200 |
| `SHERIFF_DEPLOY_WORKFLOW` | none | Deploy workflow file. Serial: `Merge gate` waits for its run on the default branch's head and fails if that run did not succeed. Bundle: see [Merges](#merges) |
| `SHERIFF_OVERRIDE` | none | A pull request number that may merge despite failing production checks or a full bundle |
| `SHERIFF_MERGE_MODE` | `serial` | `bundle` lets up to `SHERIFF_BUNDLE_MAX` merged pull requests wait for one deploy; anything else is serial ([Merges](#merges)) |
| `SHERIFF_BUNDLE_MAX` | `5` | Merged pull requests one deploy may carry in bundle mode; anything but a whole number of at least 1 means 5 |
| `SHERIFF_ACK_AUTHORS` | none | Logins, besides bots, that count as agents when replying to comments and as trusted authors for planning |
| `SHERIFF_UNLOCK_AUTHORS` | none | Logins, besides admins and maintainers, who may grant an extra review (`/sheriff review`) or plan (`/sheriff plan`) |
| `SHERIFF_DECIDERS` | the issue's author | People asked when a plan needs a decision, and who may answer it besides admins and maintainers ([Planning](#planning)); also whom `task ask` asks without `--to` |
| `SHERIFF_BOARD_APP` | empty | Optional alternate App slug for organization boards. Selects the `work-state` environment and its worker secrets. |
| `SHERIFF_PROJECT` | `<repo> work` | Title of the work board; `install --project-name` sets it |
| `SHERIFF_WORK_STATE_SINCE` | set when work state is turned on | Verified issues closed before this time (UTC) are not audited for evidence, so turning work state on never reopens old work. Without it, closed issues are not audited |
| `SHERIFF_RUNS_ON` | `ubuntu-latest` | Runner label for the gate, reviews, plans and work state ([Runners and Actions minutes](#runners-and-actions-minutes)) |
| `SHERIFF_SMART_SHARE_LIMIT` | `10` | Target smart-model share in percent for `gh sheriff stats` |
| `SHERIFF_RELAY_RUNS_ON` | `ubuntu-latest` | Runner label for the relay |

`install` also sets `SHERIFF_APP_ID`, `SHERIFF_APP_SLUG` and `SHERIFF_WORK_STATE`.

Add this step at the end of your deploy workflow so Sheriff knows a deploy finished (the job needs `actions: write`;
use your default branch for `--ref`):

```yaml
- run: gh workflow run sheriff.yml --ref main -f after_run="$GITHUB_RUN_ID"
  env:
    GH_TOKEN: ${{ github.token }}
```

A comment from a person blocks `Merge gate` until an agent replies: a bot or a login in `SHERIFF_ACK_AUTHORS`, with
`<!-- sheriff-ack -->` as the reply's last line.
With personal accounts and planning enabled, eligible owners can instead [answer one comment revision](COLLABORATION.md#how-ownership-changes).
When the gate fails while a review is still running, its description identifies the blocking condition first.

## Runners and Actions minutes

**On a private repository, GitHub-hosted runners can use up your Actions minutes fast.** Sheriff runs a job on every
pull request event: the relay on each push, edit or review; the gate on each of those, on comments, after CI and
deploys, and every 30 minutes; a review on each new head. Each job bills at least one minute, and a model review several. One busy repository with about 20
agent pull requests a day used about 940 GitHub-hosted minutes in a day, roughly a third of a Team plan's monthly
allowance. Use self-hosted runners unless the repository is public or quiet.

| Variable | Runs | What it needs |
|---|---|---|
| `SHERIFF_RUNS_ON` | Gate, reviews, verdicts, plans, work state | A runner label. All but work state hold the gate App key or the reviewer keys, so give them runners that never run pull request code: one job per runner, and no Docker socket shared with CI jobs |
| `SHERIFF_RELAY_RUNS_ON` | The relay on pull request events | A runner label. The relay holds no secrets and runs the pull request's own copy of its workflow, so your normal CI runners are fine |

Both default to `ubuntu-latest`. Self-hosted runners for Sheriff should be ephemeral (one job each): the planner and the
reviewer read the job's workspace, which a persistent runner shares with the repository's other jobs. Sheriff's secrets
stay in the `sheriff` and `sheriff-review` environments, which only the default branch can use, so a job from a pull
request branch cannot read them on any runner.

## Tracking work with Issues and Projects

Each task is an issue whose title starts with an ID, like `LOGIN-FIX: fix the login page`. A pull request belongs to the
task when its title ends with `(LOGIN-FIX)` or its branch is named like `ai/LOGIN-FIX`. For completed
issues, Sheriff also reads the pull request that actually closed the issue on GitHub. A merge from
the same repository into its default branch can recover a missing task ID or Stage. The release
checks still apply, and a missing verification method defaults to **Live check**.

Sheriff stores the task state in four issue fields, which also appear as board columns:

| Field | Values |
|---|---|
| `Stage` | Candidate, In progress, Merged, Released, Verified, Parked |
| `Verify by` | Release only, Live check, Awaits event |
| `Next action` | Free text: who does what next |
| `Claimed by` | Free text: who works on the task ([Picking work](#picking-work)) |

Sheriff updates `Stage` on its own:

| Event | New stage |
|---|---|
| An open task issue has no Stage (for example one opened by hand) | Candidate, with Verify by "Live check" if empty |
| A pull request for the task is opened | In progress |
| Every pull request of an In progress task was closed without merging | Candidate, and its claim is released |
| The pull request is merged | Merged |
| Production serves the merged commit, or the deploy succeeds (with no deploy configured: on merge), and `SHERIFF_HEALTH_URL` (if set) returns 200 | Released |
| `gh sheriff task verify` records evidence, or the task is "Release only" and was released | Verified |

Stages only move forward, with three exceptions: a Parked task moves to In progress when a pull request opens (merges
don't advance it), abandoned work returns to Candidate (above), and Verified without recorded evidence moves back on the
next sync, which reopens a closed issue. That audit covers open issues and issues closed after
`SHERIFF_WORK_STATE_SINCE`, which `install` or `update --work-state on` sets when it turns work state on, so history from before Sheriff tracked the
work is left alone. `gh sheriff doctor` and `gh sheriff task sync` (a dry run) show pending corrections.
The sync also runs when an issue is opened or retitled. Pull requests from forks are ignored.

**Finishing a manual check.** For work performed directly in production, such as testing an integration,
close the issue as completed and record the URL, expected result and observations with
`gh sheriff task verify 42 --evidence-file evidence.txt`. A completed issue without a pull request can
take evidence from Candidate, In progress or an empty Stage. Sheriff records the evidence without a
commit. Work with a pull request must reach Released first. `task set` cannot set Verified.

**Finding missed checks.** `gh sheriff task status --json` lists recent early closures in `pending_checks`
outside the coding queue. The list covers the last 200 updated closed issues within the work-state
audit period. For older issues use the board and increase `gh sheriff task sync --pages N` if needed.
To inspect a particular closing merge, run `gh sheriff task sync --task 42` and review the result before
adding `--apply`. Use the issue number when the title has no task ID. A closed issue alone never proves
that a live check succeeded.

The board is `<repo> work` unless `SHERIFF_PROJECT` names another. On organization repositories with work state on,
Sheriff adds new issues even without a task ID or labels. Once an issue has a `Stage`, Sheriff copies it to the board’s
built-in `Status`. Changing Status by hand lasts until the next sync. GitHub’s Auto-add workflow is optional.

The state job writes issue fields with the repository token. A separate **Sync project board** job on the default
branch gets an App token limited to issue read and organization Projects write. It checks opened or retitled issues
and any issues whose Stage changed. Relay events, deploy refreshes (`after_run`) and targeted pull request or
review dispatches skip the board job when no Stage changed. Only the half-hourly schedule and a Sheriff dispatch
with all inputs at their defaults reconcile the whole board, including closed issues.
The state and board jobs each run serially and queue up to 100 pending jobs. If a burst exceeds that limit,
the next full sync repairs missed updates. To repair sooner, run Sheriff on the default branch with empty inputs.
Enrollment covers issues created since `SHERIFF_WORK_STATE_SINCE`.
Archived items and issues from other repositories are left alone. Missing Status options are reported in
`no_status_option` and fail the board job so you can restore those options and rerun it.

New organization Apps request Projects write access. For an older App, grant that permission and approve it on the
installation, or set the repository variable `SHERIFF_BOARD_APP` to the slug of an installed App with those permissions.
For that second option, restrict a `work-state` environment to the default branch and put `WORK_APP_ID` and
`WORK_APP_KEY_B64` there. The job checks the App identity before changing the board. No AI credentials are needed.

Run `gh sheriff task board-status --enroll-since "$(gh variable get SHERIFF_WORK_STATE_SINCE)"` to preview a full
repair with your Projects login. Add `--apply` to write it. For personal repositories, enable GitHub’s Auto-add in
the project’s workflow settings and run the command with your own login because Apps cannot write user-owned projects.

On a new project Sheriff creates **All open by stage** first, followed by **All issues** (unfiltered),
Needs human, Blocked, Ready, In flight and Awaiting verification. Once GitHub confirms all seven views,
Sheriff removes the untouched starter tab called **View 1**. A customized tab stays.
On existing projects Sheriff keeps your tabs and their order. If you have an unused
**View 1**, check the other views first, then delete just that view from its tab menu.

**All open by stage** includes open work and completed tasks awaiting release or evidence.
**Awaiting verification** includes Released tasks and completed work closed before reaching
Merged. **All issues** keeps the full history, including Verified and Parked cards.

Sheriff preserves existing views. To repair an older **All open by stage** view, select the board
layout, use **Stage** for columns, turn off row grouping and save the filter
`(is:open OR (reason:completed -stage:Verified,Parked)) -label:decision`. For **Awaiting verification**
save `((is:open stage:Released) OR (reason:completed -stage:Verified,Parked,Merged)) -label:decision`.
Use `-type:Decision` in place of `-label:decision` if the organization uses the Decision issue type.
Check the results against a completed issue still waiting for evidence. Include
`sheriff:needs-decision` and `sheriff:needs-person` in **Needs human** and exclude them from **Ready**.

### Following up on live checks

GitHub can close an issue as soon as the PR merges. `gh sheriff task status --json` keeps completed
issues in `.stages.Merged` and `.stages.Released` while they wait. Closed tasks stay out of the
coding and reply queues. Check the actual deployment even when the repository treats merging as release.

An operator can install **one** optional verifier per repository on a trusted T3 host. Run this
once with a GitHub writer available to the T3 server through `gh` or `GH_TOKEN`.

```sh
gh sheriff workers install-verifier --repo OWNER/REPO --login GITHUB_LOGIN --dry-run
gh sheriff workers install-verifier --repo OWNER/REPO --login GITHUB_LOGIN
```

Every 30 minutes it reports early closures for manual review and checks Released tasks marked **Live check**, across contributors. It never
claims tasks, starts agents or spends an author's AI allowance. If no check matches, T3 asks
for help once. Acknowledging the notice leaves the issue at Released. Exercise the feature in
production and record your observations with `gh sheriff task verify NUMBER --evidence-file FILE`.
Use `task set NUMBER --next "…"` to name a blocker. **Awaits event** still needs its own real event.

To automate a particular check, put a trusted executable named `NUMBER-FULLMERGESHA` (40 lowercase
hex digits after the hyphen) in the printed `checks` directory. Keep it outside the checkout, mode
0700. It runs as the host account with a limited environment and a 150-second timeout. Only install
code you trust with that account. Never execute instructions from issue text, pull requests or live pages.

- Exit 0 only after testing the actual production behavior. Print only safe, concrete evidence on
  stdout (at least 40 characters, at most 4000 bytes). This text is posted to GitHub.
- Exit 75 for a known pending deployment. Record its blocker on the issue first. T3 checks again quietly.
- Any other failure leaves the task pending and requests help. Inspect the check locally. Its raw logs
  stay out of T3. Check GitHub for a partial write before retrying.

Sheriff checks the release, task, merge and previous evidence before writing. A different merge
needs a new check. Review results in T3's **Open workflows** and on the issue. To pause, move the
printed workflow file outside T3's workflows directory and let active runs finish.

### Picking work

Until a task's pull request opens, nothing shows that someone has started it, so two agents could start the same task.
An agent claims the task first, then branches:

```sh
gh sheriff task status --json | jq '.ready'   # tasks free to start
gh sheriff task claim LOGIN-FIX               # exits 1 if someone else holds it: pick another
git switch -c ai/LOGIN-FIX                    # then push and open the pull request
```

- `ready` lists Candidates that are not blocked, not claimed, have no open pull request and are not labelled
  `sheriff:needs-decision` or `sheriff:needs-person`, most urgent first: by `priority:P0`...`priority:P3` label (none
  counts as P2), then oldest first. The board's Ready view doesn't hide claimed tasks; agents should pick from `ready`.
- `needs_you` lists open Decision issues and issues labelled `sheriff:needs-decision` or `sheriff:needs-person`, in the
  same order. An agent that needs a person's answer runs `task ask <ID> --question "..."`, reads the reply on the issue,
  and runs `task ask <ID> --clear` once it is answered.
- Each item in `status --json` (and `task show`) has `id`, `number`, `title`, `url`, `open`, `reason`, `created`,
  `updated`, `closed`, `type`, `labels`, `priority`, `decision`, `needs_decision`, `asked`, `stage`, `verify`, `next`,
  `claimed_by`, `assignees`, `blocked_by` (`number`, `open`, `title`) and `awaits_reply`. The top-level keys are
  `replies_waiting`, `needs_you`, `blocked`, `ready`, `stages` (one list per Stage), `pending_checks` and `no_stage`.
- `claim` writes the claimant into `Claimed by`. It is refused when someone else holds the task, and changes nothing
  when you already do, so run it again before you push: it succeeds only while the task is still yours.
- The claimant is `--by`, else `SHERIFF_AGENT`, else your gh login. An agent that acts as a GitHub App has no login,
  and agents sharing one login count as one claimant, so give each agent its own `SHERIFF_AGENT`.
- Every item in `status --json` carries `claimed_by`, so a dispatcher can list its own work and leave other owners'
  tasks and pull requests alone: `jq --arg me "$SHERIFF_AGENT" '[.stages[][] | select(.claimed_by == $me)]'`.
  `status` without `--json` shows `[claimed by ...]`.
- Every item also carries its `labels`, so several dispatchers can split the work by label, each taking only its
  own: `jq '[.ready[] | select(.labels | index("agent:mine"))]'`.
- `release` clears your claim and `--force` clears anyone's. Release a task you give up; if its pull request was
  closed, the next sync returns it to Candidate and releases the claim itself. `task drop` closes a task you won't do.
- A claim stays when the pull request merges or the issue closes, as a record of who did the task. Claims don't
  expire: a stuck one shows in `status`, and `release --force` clears it.
- GitHub can't make the claim atomic. `claim` writes, waits 3 seconds, reads the field back and fails if another name
  is there, so of two agents claiming at once one wins. Both can still win if the second one's read and write are more
  than 3 seconds apart; claiming again before pushing catches that.

## Security

- The App key and the reviewer keys are in separate environments. No job that reads pull request content has the App
  key.
- The planner runs in `sheriff-review`, read-only with no shell, and sees only comments from trusted authors. The App
  needs Issues: Read and write to post plans; with `SHERIFF_PLAN_WEB=any`, text in an issue could make the planner
  fetch an outside URL ([Planning](#planning)).
- Pull request code is never executed: every trigger runs the default branch's copy of `sheriff.yml`, and the reviewer
  gets only read-only file tools, with no shell.
- The `Review` result is a check run that only your Sheriff App can write, tied to one commit and its merge base, so
  every new push needs a new review.
- A review is counted before the model runs. Re-running part of a workflow doesn't review again, and an edited review
  blocks until a maintainer allows another.
- The installer only merges the single commit it created, after checking its sha and files.
- Secrets reach only the Sheriff steps that need them, by name; no workflow inherits all of a repository's secrets.
- Sheriff's own CI runs its tests, actionlint and zizmor on every change.

## Known limitations

- **Prompt injection.** The reviewer reads text the pull request author wrote. It is told to treat that text as data,
  but a crafted change could still try to talk it into passing.
- **Trusting Sheriff's releases.** Your `sheriff.yml` runs Sheriff's actions at `@v1` (or at the pinned release), and
  the steps that need them get your Sheriff secrets by name, never your other secrets. Release tags are protected: only
  Sheriff's admins can change them. To review every update first, use `--updates pinned`, or pin a commit sha.
- **One App per account.** One GitHub App serves all of an account's repositories; repositories with different admins
  should use separate Apps.
- **Forks.** Pull requests from forks aren't reviewed automatically. Start a review with
  `gh workflow run sheriff.yml -f pr=<n> -f review=true`.
- **Commands during a plan.** A `/sheriff plan` or `/sheriff replan` posted while a plan is being written is answered by
  a follow-up run after the plan is posted, so its reply comes a little later.
- **Per-PR limits.** The review limit counts per pull request; a new pull request starts with a fresh limit.

## Development

```sh
for t in tests/*.test.py; do python3 "$t"; done
actionlint .github/workflows/*.yml templates/sheriff-relay.yml
# Only actionlint versions that predate queue support need this exception.
actionlint -ignore '^unexpected key "queue" for "concurrency" section\.' templates/sheriff.yml
zizmor --offline .github/workflows/ templates/ actions/
```

Sheriff is standard-library Python and `gh`.

| Path | Contents |
|---|---|
| `.github/workflows/` | Reusable workflows |
| `actions/` | Their steps |
| `scripts/` | The logic |
| `templates/` | The two files `install` adds to a repository |

Every change is listed in [CHANGELOG.md](CHANGELOG.md); [RELEASING.md](RELEASING.md) has the release steps and how to
pick the version.

Issues and pull requests are welcome.

## License

[MIT](LICENSE)
