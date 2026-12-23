# Changelog

All notable changes to Sheriff are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and Sheriff uses [Semantic Versioning](https://semver.org/). While Sheriff is in beta, a breaking change can still ship
within `v1`; its entry says so under **Breaking** with the steps to take. [RELEASING.md](RELEASING.md) describes how a
release is made.

## [Unreleased]

## [1.21.0] - 2026-12-23

### Added

- Personal first reviews can use a ChatGPT subscription through OpenCode with a dedicated
  short-lived access credential. The runner receives no refresh token.
- An optional per-account `temporary_first` setting restores the usual first reviewer at a UTC
  deadline. Existing installations and workflows need no changes.

## [1.20.4] - 2026-12-22

### Fixed

- An empty first answer now goes to the authorized final reviewer within the existing budget. Sheriff
  reports safe finish diagnostics and preserves reported usage and personal receipts.
- Sheriff posts failed review attempts on the PR and blocks merging without issuing a verdict.
  A personal retry stopped before a provider call no longer consumes another round.

## [1.20.3] - 2026-12-18

### Fixed

- Sheriff asks reviewers to verify file lines against the correct commit. A position in the combined
  patch can point to unrelated code. When the exact line is uncertain, reviewers should keep the
  finding and quote the available evidence.

## [1.20.2] - 2026-12-18

### Fixed

- Sheriff tells reviewers which commits the PR patch compares, which commit supplied the project rules
  and whether the patch was truncated. Reviewers must cite patch evidence for a deletion and explain
  separately how a change would break code added later on the default branch.

## [1.20.1] - 2026-12-18

### Fixed

- Personal workers can publish a saved verification report with one incidental issue number in
  ordinary prose. The number appears as plain text. Rejections explain the problem without quoting the report.
- A new decision request between pushing the branch and opening the PR now pauses publication.

### Upgrading

- Upgrade the CLI and repeat the original worker installation with the same options. For a paused
  v1.20.0 publication, [resume the failed step](https://github.com/nick-the-dev/gh-sheriff#resuming-a-paused-publication)
  to reuse the saved report and tested tree. No workflow definition or permission changes.

## [1.20.0] - 2026-12-18

### Added

- Personal workers can now squash their own reviewed code changes inside explicitly allowed paths.
  The worker rechecks the claim, current plan, final review, protected branch and all required checks.
  Each request names the reviewed commit and cannot arm a later push. Live verification stays separate.
- Workers with this option give a newly updated branch time to finish its checks before spending
  further updates against the same base.

### Upgrading

- Upgrade the CLI and reinstall the personal worker with its other options and
  `--auto-merge-code PATH` for each allowed directory or file. Existing runs remain manual unless
  their PR numbers are passed to `--include-open-code`. No workflow template or permission changes.

## [1.19.8] - 2026-12-18

### Fixed

- Personal workers now use the GitHub issue type when naming commits and new pull requests.
  Bugs get `fix:` and features get `feat:`. All other issues keep `chore:`.

### Upgrading

- Reinstall the personal worker with its existing options to refresh the local scripts.

## [1.19.7] - 2026-12-17

### Fixed

- A repair can list files the same pull request already added or modified, even when the
  current edit touches only some of them. The worker still requires every edit to be listed
  and runs checks on the exact tree it publishes.

### Upgrading

- Reinstall the personal worker with the same options to refresh its local scripts.

## [1.19.6] - 2026-12-17

### Fixed

- When only required GitHub Actions checks fail on an outdated branch, a worker with automatic
  updates enabled now brings the branch current before asking for a repair. This lets the worker
  reproduce failures caused by changes on the base branch. All checks run again on the new commit.

### Upgrading

- Reinstall the personal worker with the same options to refresh its local scripts.

## [1.19.5] - 2026-12-17

### Fixed

- The planner now sees short summaries of direct prerequisites in the same repository.
  Previously it could write a test that required the very behaviour a prerequisite was about to remove.

## [1.19.4] - 2026-12-17

### Fixed

- Overlapping automatic and manual review requests for the same commit, merge base, plan
  and owner acceptance now share one active review. A duplicate could cancel the first
  job and consume a round before the model started. Existing round limits still apply
  to interrupted reviews.

## [1.19.3] - 2026-12-17

### Fixed

- A pending review no longer hides the reason a merge gate failed, such as an unanswered comment.
- Personal replies work on a shared writer's pull request when the accepted owner has Maintain or
  Admin access and explicitly authorized that PR and commit. Each reply still covers one revision.
  Required reviews, change requests and conversation resolution remain in force.

## [1.19.2] - 2026-12-17

### Fixed

- When an author who enabled automatic planning accepts their own task while the planner starts,
  Sheriff records the acceptance and continues. A change of payer, sponsorship or model still stops the call.
- Sheriff asks for more concise plans on broad tasks and accepts complete plans up to 30,000 characters
  so a small overrun no longer wastes a model call. It never truncates the plan or retries a paid call on its own.

## [1.19.1] - 2026-12-17

### Fixed

- A first plan waiting for a personal account or consent now keeps its task ID and appears
  in Needs human with recovery instructions. A successful plan clears the hold when there
  is no open decision. The existing account permissions and sponsorship rules still apply.

## [1.19.0] - 2026-12-17

### Added

- The stage sync recognizes the GitHub pull request that closed a completed issue, including
  tasks with a missing ID or Stage. The release checks still apply.
- A completed manual task without a pull request can take production evidence by issue number.
  The status command and T3 verifier flag recent early closures for follow-up.
- New boards include an unfiltered All issues view. Pending work stays visible until verified,
  and questions for people appear in Needs human and leave Ready.

### Upgrading

- Upgrade the CLI and repeat `gh sheriff workers install-verifier` with the original login
  to refresh an existing verifier. The shared stage action updates via `@v1`. Existing project
  filters are preserved. See the README for updated filters and the manual verification steps.

## [1.18.0] - 2026-12-17

### Added

- An optional T3 verifier checks Released tasks every 30 minutes. It can run a trusted check
  for one issue and merge, record production evidence or request help without starting an agent.

### Fixed

- `task status` includes completed issues still waiting at Merged or Released. They stay out of
  the ready and reply queues.

### Upgrading

- Upgrade the CLI for the status fix. To opt in to live checks, run `gh sheriff workers install-verifier`
  once per repository with `--repo OWNER/REPO --login GITHUB_LOGIN`. Existing coding workflows,
  permissions and repository settings stay unchanged.

## [1.17.0] - 2026-12-16

### Added

- Personal T3 workers can opt into `--auto-update` for up to two conditional branch updates on
  their own new PRs. Each update still requires fresh checks and review.
- Automatic documentation merges give active code PRs up to three five-minute waits to land first.

### Upgrading

- Upgrade the CLI and drain earlier T3 runs. Archive the old generated workflow outside the workflow
  directory, then repeat your worker install with every option you want. Branch updates require Git
  2.38 or newer, `--login` and strict checks. No change to repository workflows or permissions is needed.

## [1.16.1] - 2026-12-16

### Fixed

- On a new project create **All open by stage** first and remove GitHub's untouched
  **View 1** only after all six Sheriff views exist. Keep existing projects' views intact.
- Keep the first plan's summary when it mentions a file such as `docs/sheriff.md`.
  The command filter used to mistake the file path for a Sheriff command.

## [1.16.0] - 2026-12-16

### Added

- After a successful first plan, fill a title-only issue's empty description with a short
  summary and a link to the plan. Check again for edits before writing. Leave descriptions
  intact on failures and replans.

### Fixed

- Create **All open by stage** as a board with Stage columns. Keep merged issues visible
  while they await release or verification, even if GitHub already closed them. Existing
  views stay intact. The README explains how to adjust an older view.

## [1.15.4] - 2026-12-16

### Fixed

- When Claude Code rejects the optional Fable advisor at startup for missing usage credits,
  run the same Opus model alone and show the reason in the plan or review. Check again on
  the next job. Keep the same account, tools and receipt.
- Fail the posting job when planning fails or pauses without a replacement plan. Explain the
  outcome in the original progress comment. A blocked duplicate no longer counts as another
  failed model call.

## [1.15.3] - 2026-12-16

### Fixed

- Keep a quiet worker running when a verification report quotes a local test origin with a port.
  Display it as plain text. Keep rejecting external links, commands and mentions.
- Ignore replies without a matching review comment, including draft notes before a PR exists.
  Reinstall the local worker with the same options to pick up these fixes.

## [1.15.2] - 2026-12-16

### Fixed

- Report recognized HTTP, provider and npm error codes when planning or review fails. Identify the
  failed review pass and retain the workflow link on failed plans. Keep raw diagnostics private.
- Tell individual account users to check the usage receipt before retrying a failed plan. This
  leaves the existing duplicate charge protection, permissions and review policy intact.

## [1.15.1] - 2026-12-16

### Fixed

- Keep usernames and teams quoted in worker questions and PR replies from triggering extra mentions.
  The worker still addresses its question to the accepted owner once. Repeat the local worker install
  with the same options to refresh the helper. No workflow definition or permission change is needed.

## [1.15.0] - 2026-12-16

### Added

- Maintainers can opt into strict branch freshness with `install --strict-checks` or `update --strict-checks`.
  An optional job name pins that required check to GitHub Actions. Later updates preserve strict freshness.
- Each personal T3 worker can opt into protected GitHub auto-merge for ordinary release-only Markdown tasks
  with `--auto-merge-docs`. A person merges by default. The worker checks the review against the base, head and
  current plan and stops for a supervised branch update if the PR is behind or conflicting.

### Upgrading

Drain active runs and archive the previous local workflow definition outside the workflows folder before
reinstalling. Keep your existing options. See [the two opt-ins](README.md#optional-automatic-documentation-merges).
No repository workflow or credential changes are needed.

## [1.14.2] - 2026-12-16

### Fixed

- Include task-specific verification and results in new worker PR descriptions. The publisher checks
  the report before pushing and adds the single closing reference itself. Existing PR descriptions stay intact.
  To use the updated output format, drain active runs, archive the previous local workflow definition
  outside the workflows folder and repeat the install with your current options.

## [1.14.1] - 2026-12-16

### Fixed

- A published worker branch can take a few seconds to appear on its PR. Retry only the read for
  the new head and closing link. Pause if the result still differs. Reinstall the local worker with
  the same options to refresh its scripts. The workflow definition and repository permissions are unchanged.

## [1.14.0] - 2026-12-16

### Added

- Install a personal T3 Workflow with `gh sheriff workers install`. Five-minute scans use no model.
  The workflow follows one claimed task through local checks, publication and feedback. A person merges.
- With personal accounts and planning enabled, the accepted PR author can answer a specific comment revision
  with a marked reply. Ordinary comments still count, including those from the owner.

### Fixed

- Apply personal task filters to questions, replies and every stage. Keep the existing shared view intact.
- Retry a timed-out runner credential handoff once from a fresh sync before reserving any provider call.

### Upgrading

Update the CLI to use the optional local installer. Existing repository workflows on `@v1` need no new
permissions or files. See [Quiet personal workers](README.md#quiet-personal-workers) before enabling writes.

## [1.13.0] - 2026-12-16

### Added

- Use `--issue NUMBER` on install or update to link the workflow pull request to a task.
  An existing individual-account setup requires the caller's accepted task when the files change.
- Stage and board jobs queue up to 100 pending runs per group so bursts of issues can sync in order of arrival at the queue.

### Fixed

- Recheck authorization after reading credentials, remove temporary OpenCode data, and stop legacy review
  workflows from passing shared credentials when individual accounts are selected.
- Count both stages of a two-pass review. Require standalone unlock commands after edits.
  Ignore edited decision replies and reject plans with an empty decision section.
- Preserve older verification evidence, check for claim and next-action changes before writing,
  and use the exact project ID for direct Status updates. Reject ambiguous project names.
- Check environment policy types and the optional board environment. Follow the installer dispatch,
  use the selected template for pins and recognize task titles with an issue number.

### Upgrading

Run `gh extension upgrade sheriff`, then `gh sheriff update --dry-run`. Merge the workflow change
to enable queuing. On individual accounts, accept the upgrade task first and use
`gh sheriff update --issue NUMBER`. A new installation still needs no provider credential in this mode.

## [1.12.0] - 2026-12-16

### Fixed

- Deploy refreshes and targeted pull request or review dispatches now check only issues whose Stage changed.
  When nothing changed, Sheriff skips the board job. Scheduled runs and dispatches with default inputs
  still reconcile the full board.

### Upgrading

Run `gh extension upgrade sheriff` and `gh sheriff update`, then merge the workflow update.
The change is in the caller workflow. Moving the `v1` tag alone cannot update its dispatch rules.

## [1.11.0] - 2026-12-16

### Added

- Organization boards now enroll new issues and mirror Stage into Status in a separate Sheriff job.
  Issue and pull request events check individual issues. Scheduled and manual runs repair missed events.
- `task board-status` accepts `--issue` and `--enroll-since`. The latter reports missing and added issue counts.

### Changed

- Board repairs leave other repositories’ issues and archived items alone. Organization installations
  no longer require a browser step for GitHub’s Auto-add workflow.

### Upgrading

Run `gh extension upgrade sheriff` and `gh sheriff update` to install the new workflow template.
For organization work state, grant the Sheriff App Projects write access or set `SHERIFF_BOARD_APP`
to an alternate App slug with `WORK_APP_ID` and `WORK_APP_KEY_B64` in a default-branch-only `work-state`
environment. Dispatch Sheriff on the default branch and check **Sync project board** before retiring any separate sync.

## [1.10.1] - 2026-12-16

### Fixed

- The installer and `gh sheriff avatar` use GitHub's App logo file input directly, so the ellipsis
  in the upload label no longer prevents selection. Both wait for GitHub to confirm the avatar update.

## [1.10.0] - 2026-12-15

### Added

- Published plans and reviews display the Sheriff icon automatically.
- New GitHub App registrations can upload the bundled avatar through a signed-in Playwright browser.
  When automation is unavailable, the installer prints the image and App settings links.

### Upgrading

Repositories following `@v1` get the new headings without workflow changes. To replace the avatar of an
existing App, upgrade the CLI and run `gh sheriff avatar --repo owner/name` once for that App.

## [1.9.1] - 2026-12-15

### Fixed

- Planning and review progress messages show the payer's GitHub username in inline code
  to avoid sending a mention. Authorization and usage records still use numeric GitHub IDs.

## [1.9.0] - 2026-12-15

### Fixed

- The relay workflow lists pull request events one per line so installing Sheriff passes
  Prettier checks at common line widths. All eight events still trigger the relay.

### Upgrading

- Existing workflows keep working. Run `gh sheriff update` to apply the formatting change.

## [1.8.1] - 2026-12-15

### Fixed

- Individual installations leave merge rules unchanged when `SHERIFF_RUNS_ON` is missing,
  even with `--yes`. Previously, every pull request could require an unavailable reviewer.
  Configure the isolated runner, verify an account and run `gh sheriff install` again to enable checks.

## [1.8.0] - 2026-12-15

### Added

- Opus 5.5 can consult Fable 5.2 during planning and final review. Each collaborator chooses
  which stages may use their allowance. Preliminary reviews stay on their original model.

### Upgrading

- Existing configurations keep their behavior. Set `claude:claude-opus-5-5+fable` for the
  desired stages after upgrading. No workflow update or additional credential is required.

## [1.7.0] - 2026-12-15

### Changed

- The installer asks who pays for AI planning and reviews before changing repository settings.
  Choose individual accounts (`--personal`) or repository keys (`--shared`). Enter has no default.

### Upgrading

- For first-time installs without a terminal or with `--yes`, add `--personal` or `--shared` to your
  command, including dry runs. Without a choice Sheriff stops before making changes.
- Existing installs keep their billing settings. No workflow update is needed.

## [1.6.0] - 2026-12-15

### Added

- `gh sheriff install --personal` installs without repository AI credentials. Reinstalls and model changes
  preserve individual billing.
- `gh sheriff account add` and `account list` register and inspect collaborators on trusted runners.
  Each payer can use their own planner, preliminary reviewer and final reviewer.

### Upgrading

- Upgrade the CLI for the new commands. Existing repository billing stays unchanged. On the v1.5 workflow,
  update pinned actions to v1.6.0 before using model overrides. Runners using `@v1` pick them up on release.
- Check individual account maps for vault item UUIDs shared between different users of one repository.
  Sheriff now pauses these configurations until each person has a separate item.

## [1.5.1] - 2026-12-15

### Fixed

- Sheriff now discards plans and review verdicts if Claude Code or OpenCode exits with an error,
  even when the process printed a complete result before failing.

## [1.5.0] - 2026-12-15

### Added

- The README follows a task from issue to production and shows how to schedule a T3 Code worker to pick up
  planned tasks by default while respecting explicit agent assignments.
- `gh sheriff task status --mine` and `task claim --mine` route work by issue author and accepted owner.
  `task accept` records a handoff. Shared workers use `--owner-id` for explicitly accepted tasks.
- [Personal accounts](COLLABORATION.md) let a trusted runner select Vaultwarden credentials per repository,
  payer and provider. Sheriff checks authorization before each call and records the payer with usage.

### Upgrading

Run `gh extension upgrade sheriff` and `gh sheriff update` to install the new commands and workflow.
Existing installations keep their repository accounts. Leave `SHERIFF_PERSONAL` unset until the runner,
vault permissions, account map and durable usage directory are ready. See [setup](COLLABORATION.md#runner-setup).

## [1.4.0] - 2026-11-25

### Added

- Every item in `gh sheriff task status --json` and `task show` carries its `labels`, so dispatchers can split ready
  work by label without extra API calls.

## [1.3.0] - 2026-11-25

### Added

- **`gh sheriff update`** brings an existing install to the current release: it opens the trigger-files pull request only
  when the templates changed, rewrites the `Sheriff` ruleset only when it differs, and, while work state is on, adds
  missing issue fields, board columns, views and open task issues and fills in variables a release needs. It never
  touches secrets, reviewer models, the plan, merge or updates modes, the board's own Status options or views, and
  never turns a feature on or off. `--work-state on [--project-name "<board>"]` turns work state on with a fresh
  `SHERIFF_WORK_STATE_SINCE`; `--work-state off` turns it off and keeps its data.
- **`--dry-run`** on `install` and `update` writes nothing (any write is refused) and prints every change: variables
  with old and new values, secret names, environments, the ruleset, the trigger-files pull request, issue fields, the
  board (created or reused, columns, views, Status options, items), and, when work state would be on, a preview of the
  first sync: how many tasks it would move, reopen and close.
- **Adopting work state is safe for existing history.** `install` and `update --work-state on` set `SHERIFF_WORK_STATE_SINCE`
  when they turn work state on, and the evidence audit (Verified without recorded evidence moves back and the issue reopens) covers only open
  issues and issues closed after it. `gh sheriff doctor` and a dry-run `gh sheriff task sync` say how many tasks the
  next sync would set back.
- `SHERIFF_PROJECT` names the work board. `install --project-name` saves it, and `task new`, `task board-status`,
  `doctor` and the Status mirror use it instead of `<repo> work`.
- `gh sheriff task ask <ID> --question "..." [--to <login>]` asks a person: it labels the issue `sheriff:needs-person`,
  @mentions and assigns them (default `SHERIFF_DECIDERS`), and the task leaves `ready` until `task ask <ID> --clear`.
- `gh sheriff task show <ID>`, `gh sheriff task drop <ID> --reason "..."` (closes as not planned and releases the claim),
  and `task new --blocked-by <ID> --blocks <ID>`.
- Items in `status --json` carry `priority` (from `priority:P*` labels), `updated`, `closed`, `asked`, `assignees` and
  each blocker's `title`. `ready` and `needs_you` are ordered by priority, then age; `ready` also leaves out tasks with an
  open pull request or an open question, and `needs_you` also lists issues labelled `sheriff:needs-decision` or
  `sheriff:needs-person`.
- The sync makes an open task issue without a Stage a Candidate (Verify by "Live check" if empty), and returns In
  progress work whose pull requests were all closed without merging to Candidate, releasing its claim. The state job
  also runs when an issue is opened or retitled.
- `task verify` finds the task's merge by searching for its ID, not only among the 200 most recent merged pull requests,
  and verifies work that no pull request names (its evidence comment carries `sha=none`).
- `SHERIFF_HEALTH_URL` also gates Released: no task becomes Released while it does not return 200. Outside CI, `task`
  commands, `doctor` and dry runs read `SHERIFF_VERSION_URL`, `SHERIFF_DEPLOY_WORKFLOW` and `SHERIFF_HEALTH_URL` from the
  repository variables.

### Changed

- Without `SHERIFF_WORK_STATE_SINCE`, closed issues are no longer audited for Verified evidence; open issues still are.
- Re-running `install` on an existing install no longer turns work state on; `gh sheriff update --work-state on` does.
- `install` rewrites the `Sheriff` ruleset only when it differs from the current rules.
- `gh sheriff doctor` and the work-state messages recommend `gh sheriff update` for what an existing install lacks.

### Upgrading

- Run `gh extension upgrade sheriff`, then `gh sheriff update` (add `--dry-run` first to see every change). It opens a
  pull request with the new `sheriff.yml`, whose state job runs when an issue is opened or retitled and passes
  `SHERIFF_HEALTH_URL`, `SHERIFF_PROJECT` and `SHERIFF_WORK_STATE_SINCE` to the sync, and on a repository whose work
  state is already on it sets `SHERIFF_WORK_STATE_SINCE`, so closed issues are audited again from then on. Until then
  the old file keeps working without those.

## [1.2.0] - 2026-11-25

### Added

- **Claims.** `gh sheriff task claim <ID>` records who works on a task in a new `Claimed by` issue field before any
  branch or pull request exists, so two agents no longer start the same task. It is refused when someone else holds
  the task and changes nothing for the holder; `gh sheriff task release <ID>` clears it (`--force` clears someone
  else's). The claimant is `--by`, else `SHERIFF_AGENT`, else the gh login. Claims don't expire and stay after the
  merge as a record of who did the work ([Picking work](README.md#picking-work)).
- `gh sheriff task status` lists **Ready** tasks: Candidates that are not blocked, not claimed and not labelled
  `sheriff:needs-decision`. With `--json` they are `ready`, and every item carries `claimed_by`, so a dispatcher can
  tell its own work from someone else's.

### Upgrading

- Run `gh sheriff install` to add the `Claimed by` issue field and its board column; `gh sheriff doctor` reports it
  missing until then. Without it `task claim` and `task release` stop and say so; everything else works as before.
- No new permission: a claim is an issue field, written with Issues: Read and write.

## [1.1.0] - 2026-11-25

### Added

- **Plans ask before work starts.** Every plan has a new second section, **Decision needed**: `None.`, or the question a
  person must answer before anyone builds, with one line per option and the planner's recommendation. The planner asks
  when the issue wants approval or a choice first, or when only someone responsible for the project can decide.
- When a plan asks, Sheriff labels the issue `sheriff:needs-decision` and posts a comment that @mentions the issue's
  author, or the logins in the new `SHERIFF_DECIDERS` variable, with the question and how to answer. Your agents can
  skip issues with that label.
- **A reply is the answer.** A reply from an admin, a maintainer or a login in `SHERIFF_DECIDERS` on a labelled issue
  writes the next plan from that answer; once no question is left, Sheriff removes the label. This needs the 1.1.0
  workflow file (see Upgrading); until then, comment `/sheriff replan <your answer>`.
- Once a newer plan settles a question, the earlier question comment is marked **Answered** (with who answered) or
  **Replaced**, and the superseded plan says its question is closed, so no old comment still reads as an open decision.
- **The planner sees pictures.** Images attached to the issue or to a trusted comment (GitHub attachments only, at most
  10, 5 MB each, PNG, JPEG, GIF or WebP) are downloaded for the planner, which looks at them. Pictures it could not
  read are reported in the plan.
- The review blocks a pull request that implements a plan whose question is still open.

### Changed

- Plans have eight sections. A plan without **Decision needed** fails the format check; the planner writes it.
- Plans and reviews never guess a person's gender, and plans @mention no one.

### Upgrading

- `@v1` repositories get everything at once except reply-triggered plans: run `gh sheriff install` to update
  `.github/workflows/sheriff.yml`. Pinned repositories get a Dependabot pull request; merge it, then run `install`.
- No new App permission: labels and comments use Issues: Read and write, which planning already needs.

## [1.0.2] - 2026-11-23

### Fixed

- After a pull request used its review budget, a maintainer's `/sheriff review` could not take effect on the same
  commit: the budget notice counted as a review of that commit, so the next run said "already reviewed". The notice no
  longer counts; the allowed review runs on the next push, or at once with
  `gh workflow run sheriff.yml -f pr=<n> -f review=true`. A commit already stopped by the budget gets no duplicate
  notices.

## [1.0.1] - 2026-11-23

### Fixed

- `gh sheriff install` on a personal account no longer stops at "You must authenticate with an access token
  authorized to a GitHub App": a gh login cannot list a personal account's App installations, so the first Sheriff run
  checks that the App can reach the repository.
- `--no-files` with `--updates pinned` stops when `.github/dependabot.yml` is missing instead of opening a pull
  request, and `install` says when it moves a pin.

## [1.0.0] - 2026-11-23

First versioned release. Sheriff is in beta: behaviour, settings and messages can still change.

### Added

- Versions: each release is an immutable `vX.Y.Z` tag with release notes; `v1` follows the latest `v1.x`.
- `gh sheriff install --updates auto|pinned`. `pinned` runs one exact release and adds `.github/dependabot.yml` for
  GitHub Actions, so newer releases arrive as pull requests. `auto` (the default) keeps following `v1`.
- `gh sheriff doctor` reports your CLI version, the update mode, the release your workflow runs and the latest release.
- Planning: a plain issue a trusted person opens is named (`WORDS-<number>: title`) and planned within a minute.
- Priorities: every plan starts with a Priority section (P0 to P3) and Sheriff labels the issue `priority:Pn`; a label
  a person set is never changed.
- Plans and reviews are written in plain language.

[Unreleased]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.21.0...HEAD
[1.21.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.20.4...v1.21.0
[1.20.4]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.20.3...v1.20.4
[1.20.3]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.20.2...v1.20.3
[1.20.2]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.20.1...v1.20.2
[1.20.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.20.0...v1.20.1
[1.20.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.8...v1.20.0
[1.19.8]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.7...v1.19.8
[1.19.7]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.6...v1.19.7
[1.19.6]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.5...v1.19.6
[1.19.5]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.4...v1.19.5
[1.19.4]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.3...v1.19.4
[1.19.3]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.2...v1.19.3
[1.19.2]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.1...v1.19.2
[1.19.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.19.0...v1.19.1
[1.19.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.18.0...v1.19.0
[1.18.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.17.0...v1.18.0
[1.17.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.16.1...v1.17.0
[1.16.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.16.0...v1.16.1
[1.16.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.15.4...v1.16.0
[1.15.4]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.15.3...v1.15.4
[1.15.3]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.15.2...v1.15.3
[1.15.2]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.15.1...v1.15.2
[1.15.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.15.0...v1.15.1
[1.15.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.14.2...v1.15.0
[1.14.2]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.14.1...v1.14.2
[1.14.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.14.0...v1.14.1
[1.14.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.13.0...v1.14.0
[1.13.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.12.0...v1.13.0
[1.12.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.11.0...v1.12.0
[1.11.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.10.1...v1.11.0
[1.10.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.10.0...v1.10.1
[1.10.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.9.1...v1.10.0
[1.9.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.9.0...v1.9.1
[1.9.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.8.1...v1.9.0
[1.8.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.8.0...v1.8.1
[1.8.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.7.0...v1.8.0
[1.7.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.6.0...v1.7.0
[1.6.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.5.1...v1.6.0
[1.5.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.5.0...v1.5.1
[1.5.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.4.0...v1.5.0
[1.4.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.0.2...v1.1.0
[1.0.2]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/nick-the-dev/gh-sheriff/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/nick-the-dev/gh-sheriff/releases/tag/v1.0.0
