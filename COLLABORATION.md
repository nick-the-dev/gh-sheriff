# Personal AI subscriptions across shared repositories

For a new repository, choose individual billing from the start with Sheriff v1.6 or later.

```sh
gh sheriff install --personal --repo OWNER/REPO --dry-run
gh sheriff install --personal --repo OWNER/REPO
```

This still sets up the GitHub App that posts plans and verdicts. It never prompts for or stores a repository
AI key. You can install before anyone enrolls. From v1.8.1, if `SHERIFF_RUNS_ON` is unset, installation
leaves merge rules unchanged. Configure the isolated runner and verify a payer before rerunning
`gh sheriff install` to require reviews. A runner label alone cannot prove that an account works.
Reinstalling without the billing flag preserves the setting. The `models` command
changes defaults without asking for keys. Rotate individual credentials in the vault.

Starting in v1.7, `gh sheriff install` asks who pays on first setup. Choose **Individual accounts** or
pass `--personal` as shown above. Choose **Shared repository account** or pass `--shared` to use
[repository credentials](README.md#reviewers). Scripts must specify the choice. Each coding worker
still needs its own provider login. You can try [queue filtering](#whose-worker-picks-up-a-ready-task) independently.

## Who pays

The issue creator funds planning. Once a collaborator accepts responsibility for implementation, that person
funds the rest of the task. Here, paying means using the selected provider account's allowance or credits.
Sheriff does not move money between collaborators.

Suppose Alex opens a task, answers a planning question and then hands the work to Sam.

| Event | AI account | Why |
|---|---|---|
| Sheriff writes the first plan | Alex | Alex opted into automatic planning for this repository. |
| Alex answers the question and Sheriff revises the plan | Alex | Nobody has accepted implementation yet. |
| Sam accepts the task and a worker claims it | None | Recording ownership and claiming work require no model call. |
| The worker writes code, tests it and fixes findings | Sam's coding agent | Sam's worker runs under Sam's provider account. |
| The approach needs to change during implementation | Sam | Sam now owns the task, including replans. |
| Sheriff runs the optional first review and the final review | Sam | Both reviews belong to the same task, even if a bot opened the pull request. |
| A maintainer unlocks another round | Sam, within Sam's authorization | Unlocking a round changes Sheriff's review limit only. |
| An agent checks the release in production | Sam's verification agent | Recording the evidence with Sheriff uses no model. |

Until Sam accepts, Sheriff leaves Sam's account alone. If Alex opens an issue without opting into automatic planning, the issue
can still be discussed. Planning waits for explicit authorization from an eligible participant. The same rule
applies to outside contributors and bots whose owner Sheriff cannot verify.

## One account, separate permissions for each project

People can share a vault organization across several projects. A collaborator can register a provider credential
once and authorize its use separately for each repository. For example, Sam can enable planning and reviews in
one repository and keep a second repository entirely out of that subscription. Joining the vault organization,
getting repository access or accepting work in the first repository grants no spending rights in the second.

The repository sets default models and round limits. Each collaborator agrees with the runner operator on
their models, providers and whether to allow automatic planning. Model choices follow the payer and never
change round limits. If a required credential is missing, Sheriff stops. It never
substitutes someone else's account or a weaker reviewer.

With Vaultwarden, keep shared project secrets separate from each collaborator's AI credentials. Give a dedicated
Sheriff service account read access only to the AI credentials it needs. Each person can rotate or revoke their
own credential. This arrangement requires trust in the vault administrators and the service operator. Sheriff
should work without knowing anyone's vault organization name, collection names or project list.

### Sharing only Vaultwarden over Tailscale

For a private vault, use [Tailscale machine sharing](https://tailscale.com/docs/features/sharing) to give
each collaborator access to a dedicated Vaultwarden node from their own Tailscale account. They can run
their workers independently without joining the host's tailnet or signing in to the host's T3 Code instance.

Before sharing, limit the recipient to TCP port 443 and check for broader grants, including wildcard rules.
Verify that Vaultwarden is the only service reachable on that port. If the host also serves other apps
over HTTPS, give Vaultwarden its own node first. Test that the recipient can sign in to Vaultwarden and
cannot reach SSH or other services.

Each collaborator signs in with their own Vaultwarden account. Give them access to their own AI credential
collection and the project collections they need. Sheriff still requires separate consent for each repository.

## Runner setup

1. For a new installation use `--personal` as shown above. To migrate an existing installation, upgrade the
   extension and run `gh sheriff update`. Merge the workflow update before changing billing. Check that both
   environments are restricted to the default branch. Shared billing uses `SHERIFF_PERSONAL=off` or an unset variable.
2. Use `SHERIFF_RUNS_ON` to select isolated Linux runners restricted to this trusted workflow on the protected
   default branch. Never let a PR, a general coding session or another workflow run arbitrary code on them.
   Use clean workspaces and restrict access to the runner host. The vault service account needs the Bitwarden
   CLI (`bw`) signed in to Vaultwarden and unlocked for model jobs. Supply its session through the runner's
   secret manager. Keep sessions, provider tokens and App keys out of Git, workflow variables and logs.
3. Get the repository ID with `gh api repos/OWNER/REPO --jq .id`. Each person confirms their GitHub user ID
   with `gh api user --jq .id`. After consent, the operator maps each **individual** ID to the UUIDs of that
   person's Vaultwarden login items in `/etc/gh-sheriff/<repository-id>.json` on the runners. Reserve and model
   jobs need the same read-only map. Each item's password holds one provider credential. Only use
   provider-approved automation credentials. Keep them out of shared project collections. A trusted runner
   needs access to the credential while making a call, even when collaborators cannot read each other's items.

   On the Linux host, create `/etc/gh-sheriff` for the operator and use the following commands with the
   actual numeric IDs and vault item UUIDs. The operator writes the map, and jobs only need read access.
   The first map is created with mode 0600. Grant the runner read access before starting jobs.

   ```sh
   gh sheriff account add --repo-id 42 --user-id 11 --auto-plan \
     --claude-item "$ALEX_CLAUDE_ITEM_ID" --opencode-item "$ALEX_OPENCODE_ITEM_ID" \
     --first-pass opencode:opencode-go/deepseek-v4.1-flash
   gh sheriff account add --repo-id 42 --user-id 22 \
     --claude-item "$SAM_CLAUDE_ITEM_ID" --first-pass claude:claude-sonnet-5-5 \
     --plan-model claude:claude-opus-5-5+fable --review-model claude:claude-opus-5-5+fable
   gh sheriff account list --repo-id 42
   ```

   Alex opted into automatic planning. Sam must explicitly sponsor planning or accept work. Sam's reviews
   use Sonnet for the first pass. Sam opted into Fable 5.2 advice for Opus planning and final review.
   Only add `+fable` with that person's consent. Remove it from either model to disable advice for that
   stage. Omitted models inherit the repository's main model without its advisor. An explicit `--first-pass ''`
   skips the preliminary review. If the selected model requires a missing credential, the job pauses.

   `account list` shows GitHub IDs, provider names, automatic planning and model choices. It does not check
   vault access or remaining quota. `account add` refuses to overwrite a registration or assign one item
   to two people in the same repository. To edit an existing entry, use the same JSON format as v1.5 with
   an optional `models` object as shown below.

   ```json
   {
     "22": {
       "auto_plan": false,
       "claude": "<item UUID>",
       "models": {"first": "claude:claude-sonnet-5-5", "final": "claude:claude-opus-5-5+fable", "plan": "claude:claude-opus-5-5+fable"}
     }
   }
   ```

   Deploy the same map to every runner before enabling jobs. A model change after reservation pauses the
   next call. To revoke access, remove the entry on every runner and revoke access to the item. Existing
   calls can finish.
4. Provision a private writable `/var/lib/gh-sheriff/<repository-id>/` for model jobs. All runners for this
   repository must share durable storage supporting exclusive file creation and file locks. Back it up.
   Sheriff records the latest paid ownership change and creates one receipt per plan version or review
   pass, head, merge base and plan. After an interrupted call, reconcile the receipt with the provider before
   clearing that specific operation for a retry. Keep the ownership history.
5. Check the [planning rules](README.md#planning), including trusted authors. For a migration, set
   `SHERIFF_PERSONAL=on` only after verifying the setup. New personal installations already have this setting.
   Use `gh sheriff doctor` for workflow checks. It cannot inspect the runner's local files or vault. Remove repository provider secrets from the review
   environment after cutover to prevent accidental reuse if the switch is later removed.

### Temporary first reviews and ChatGPT

From v1.21, you can temporarily change one person's first reviewer. Keep their usual
`models.first` and add a sibling field to their account in the runner map. For example,
the following fields select GPT-6 Luna until 1 January 2027 at 00:00 UTC.

```json
{
  "chatgpt": "<item UUID>",
  "temporary_first": {"model": "chatgpt:gpt-6-luna", "until": 1798761600}
}
```

`until` is an exclusive Unix timestamp in seconds. At that instant new reviews use the usual
first reviewer again, even if the runner has stayed online. Plans and final models stay the same.
If the change occurs between reservation and a call, the authorization check pauses the review.
Confirm the current account and receipts before dispatching it again.

For ongoing use, enroll with `--chatgpt-item "$ITEM_ID" --first-pass chatgpt:gpt-6-luna`.
ChatGPT is available only for a personal first pass. The [OpenCode ChatGPT provider](https://opencode.ai/docs/providers/#chatgpt)
uses the person's ChatGPT allowance. Keep its vault item separate from the OpenCode Go key.
The item's password is compact JSON containing only `access` (the access token), `accountId`
(the ChatGPT account ID) and `expires` (Unix milliseconds). The login host must renew it before
it has 30 minutes remaining. Keep refresh credentials off runners. A missing, malformed or
near-expiry item stops the call before Sheriff writes a receipt.

## How ownership changes

Post commands as standalone, unedited **issue comments** under a personal GitHub login. The latest valid
acceptance determines the owner. Never edit or delete the history to transfer ownership.

An eligible contributor can open a task with just a title. When Sheriff cannot find an authorized account for
the first plan, it flags the issue in **Needs human** before calling a model. After enrollment and consent, a
maintainer requests `/sheriff plan` on that issue. For sponsorship, the volunteer posts `/sheriff sponsor` first
and a maintainer posts `/sheriff plan` as a separate comment. An existing acceptance takes precedence.

| Action | Effect |
|---|---|
| Open an issue | Sheriff's usual planning rules still apply. The author's account also needs `auto_plan: true`. |
| Comment `/sheriff sponsor` | Fund planning on this issue until acceptance. A trusted person can then request `/sheriff plan`. |
| Run `gh sheriff task accept <ID>` or comment `/sheriff accept` | Take responsibility for future implementation, replans and reviews. A new acceptance transfers responsibility. Coordinate release of the previous worker's claim separately. |
| Open a PR | Include exactly one closing reference such as `Closes #7` to the accepted task in this repository. End the PR title with the matching task ID in parentheses, for example `(EXPORT-7)`, so work state also tracks the merge. |
| Have a shared App or another identity open the PR | The accepted owner comments `/sheriff authorize 9 <full-head-sha>` on the task for PR #9. Repeat for each new head. If the automatic review paused for authorization, start it with `gh workflow run sheriff.yml -f pr=9 -f review=true`. If it already started, follow its linked run. |

A PR opened under the accepted owner's own GitHub identity needs no extra comment. A review unlock changes
only the round budget. Earlier usage stays attributed to the account that paid for it.

### Whose worker picks up a ready task?

Select the person first, then apply the [T3 Code routing rules](README.md#recommended-setup-with-t3-code)
within that person's workers. For example, if Alex opens an issue without an `agent:*` label, only Alex's
authorized T3 Code workers can pick it up automatically. Sam's workers skip it even if they check first.
If Alex has no eligible worker online, the task waits. Once Sam explicitly accepts, only Sam's workers
can resume it automatically, even after a claim is released. An `agent:manual` label still prevents automatic pickup.

For [quiet personal workers](README.md#quiet-personal-workers), each collaborator installs the workflow on
their own T3 instance with their own login, provider profile and credential references. Run only one installation
per account and repository. The claim field is advisory. Stop if it changes. Pause the old worker, preserve any
unpublished work and have the claim holder release it before the recipient accepts and claims the task.
The claim holder can find the exact `claimed_by` value in `gh sheriff task status --mine --json` before
the transfer. Use that value as `--by` when releasing, for example:

```sh
gh sheriff task release EXAMPLE --by t3-123-0123456789-42
```

Replace both arguments with the actual task ID and your own worker's name. Changing acceptance leaves
the old claim in place. If acceptance already changed, the former holder can inspect the unfiltered
`gh sheriff task status --json`. Supervise a handoff with an open PR on the existing branch. Avoid
`--force` and never copy another person's credential references, machine configuration or provider account.

With personal accounts and planning enabled, the accepted owner who also authored the PR can answer a
specific comment. If another account opened the PR, the accepted owner can do this only with current
Maintain or Admin access and an unedited authorization for this PR and commit after their latest acceptance.
A new commit needs fresh authorization. The shared writer cannot answer on the owner's behalf.

The owner posts a substantive reply ending with `<!-- sheriff-answer HASH -->` on a line of its own.
The worker computes HASH from the target
comment's GitHub node ID, activity timestamp and body. A new revision needs a new answer. A personal reply
cannot dismiss a requested change or resolve a conversation. Keep both people out of the global acknowledgment list.

For a worker using the person's own GitHub login, change the [scheduled prompt](README.md#recommended-setup-with-t3-code)
to run `gh sheriff task status --mine --json` and `gh sheriff task claim <ID> --mine` before work and before
pushing. The first successful personal claim on your own unowned issue posts your acceptance. Enable this
only if you authorize automatic pickup. Use a unique worker name for each session that can run concurrently.

For a shared App, have the person accept first. Use `--owner-id <numeric-user-id>` in place of `--mine`
on both commands. This filters for tasks already accepted by that person. The flag only routes work.
The shared App, `--by`, `SHERIFF_AGENT`, labels, assignees and the editable claim cannot authorize spending.
The unfiltered commands retain the original shared queue.

## Where the model runs

Sheriff reserves a round as its GitHub App and runs the model in the separate read-only job. Before each
paid pass, it checks that the current payer and task still match the reservation. A mismatch stops the job.
If the author enabled automatic planning and accepts their own task while that plan starts, Sheriff
records the acceptance and continues with the same account and model. This exception applies only to
the first acceptance without an intervening handoff or sponsorship. Review reservations stay unchanged.
A duplicate invocation cannot reuse a receipt to spend again.

The worker checks consent again before each model call and supplies only the selected provider credential to
that process. Keep vault access out of coding sessions, pull request code and model prompts. Record the payer,
repository, task, stage, model and usage for each run without logging credentials. Only Sheriff's App posts the
verdict. The collaborator funding the review cannot supply their own verdict.

If a credential expires, access is revoked or quota runs out, check the reservation and the linked Actions
run. Resolve the cause and reconcile any receipt before retrying. A provider's own paid overage settings
still apply. Sheriff cannot infer a hard spending cap from its review counts.

An empty first answer keeps its receipt. Sheriff checks authorization again before calling the configured
final reviewer under a separate receipt. Both calls count against their respective budgets. A duplicate
stopped at the receipt makes no call and uses no additional round once the App posts the pause.

If the first pass finished cleanly or empty and the final pass could not start, fix the reason shown on
the PR and dispatch the review again. The App's failure notice lets Sheriff resume at the final pass
only for the same PR, commit, merge base, plan and owner acceptance. An existing final receipt still
prevents duplicate spending. A stale reservation alone cannot prove what a previous reviewer returned.

When Claude Code refuses the optional Fable advisor at startup because usage credits are unavailable,
Sheriff runs Opus alone under the same reservation, account and read-only permissions. The plan
or review says when that happened and the usage record contains `advisor_credits_unavailable: 1`.
Sheriff stores no decision to skip future advice. A new job reads the current Vaultwarden item and
tries the configured advisor again. No billing settings change.

A failed plan names its receipt as `plan-ISSUE-VERSION` in the repository's usage directory.
The operator can compare the receipt's payer, model and run ID with the payer's provider history.
An existing receipt blocks a second call for that version even after a new command. A blocked
duplicate leaves the original receipt intact and does not count as another planner failure.
Look at the updated progress comment for the reason. If the job
failed before the call was reserved, there may be no receipt. Keep the ownership history and
leave an uncertain receipt in place. Once the operator confirms a retry is safe and the payer
agrees, follow the runner recovery steps above and request the plan again. Never share raw logs
or credentials in an issue. [Failure codes](README.md#when-a-model-call-fails) can help identify the cause.

T3 Code and other coding harnesses select their own provider accounts. Sheriff can control its planning and
review calls. The scheduler must separately select the owner's worker for implementation and verification.

### Review reservations for credential controllers

The opening words of a review notice can change. Controllers that deliver personal credentials
can rely on the workflow link and payer notice together on the first line, as in this example.

```text
([workflow run](https://github.com/o/r/actions/runs/99)). AI usage goes to `@sam-dev`.
```

The last two lines of the raw review body identify the reservation in this order.

```text
<!-- sheriff-run id=99 attempt=2 plan=1.101 acceptance=17 -->
<!-- sheriff-start sha=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa base=cccccccccccccccccccccccccccccccccccccccc plan=first -->
```

Match the run ID and attempt to the live review job on the requesting runner. Require an unedited
review from the expected App on an open PR in the same repository, created since the run started.
Check the full current head SHA and resolve the named payer to the enrolled GitHub user ID.
Recheck before delivery. Refuse missing or mismatched evidence, including a generic payer notice
or a stopped review. A reservation alone never authorizes a model call.

The first marker records the plan version, plan comment ID and acceptance comment ID. The second
records the head, merge base and starting pass. Both passes can share a `plan=first` reservation.
A direct or resumed final review starts with `plan=final`.

## Rollout and acceptance checks

1. **Verify attribution without spending.** Run `python3 tests/accounts.test.py` with synthetic identities.
   Check two repositories sharing one vault, a shared App, a forged claim, an outside author and a pull request linked to multiple tasks. Ambiguous cases must produce no provider call.
2. **Test with isolated credentials.** Use two test accounts in one opt-in repository. Confirm that a handoff
   moves only subsequent charges, that retries cannot double-charge, and that revocation or exhaustion between
   review passes stops the second pass. Check that the ordinary repository-funded workflow still works.
3. **Enable one repository at a time.** Compare recorded usage with the selected provider accounts. Verify
   that a worker authorized for one project cannot start a paid job in another. Keep personal mode off elsewhere
   until the collaborators opt in there.
