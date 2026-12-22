# workspace

A small, stateful Google Workspace CLI for macOS and Linux. Review a directory change as a diff, approve it, and check whether administrators changed managed fields outside Git. GAM 7 handles Google API access. CISA's ScubaGoggles handles security assessments.

Write resources in YAML, in a single file or split across teams. The CLI manages organizational units, users, groups, selected group settings and direct memberships. Existing JSON configurations still work. State, saved plans and machine output stay in JSON.

~~~yaml
version: 1
customer_id: C01fixture

groups:
  security@example.org:
    name: Security engineering
    settings:
      allowExternalMembers: false
      whoCanJoin: INVITED_CAN_JOIN
    # Keep access limited to the reviewed roster.
    membership: authoritative
    members:
      alice@example.org: OWNER
      lee@example.org: MEMBER
~~~

[Single-file example](examples/workspace.yaml) · [Team files](examples/teams/workspace.yaml) · [Convert a JSON config](#convert-a-json-config)

## Install and try it offline

Use Python 3.10 or newer. From a checkout, install into a virtual environment.

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install .
workspace --version
python3 scripts/demo.py
~~~

The demo uses a temporary directory and a local executable that emulates GAM. It imports a directory, applies eight changes, injects an out-of-band policy change, detects and repairs drift, and gates a synthetic audit. The demo makes no network requests.

For a portable executable, run `python3 scripts/build.py` after installation. The resulting zipapp contains the Python implementation of PyYAML and its license. The target machine needs Python but no installed Python packages.

~~~sh
mkdir -p "$HOME/.local/bin"
install -m 755 dist/workspace.pyz "$HOME/.local/bin/workspace"
export PATH="$HOME/.local/bin:$PATH"
workspace --version
~~~

## First import

[Install and authorize GAM 7](https://github.com/GAM-team/GAM/wiki) for a test customer. The executable must be available as `gam` or selected with `GAM` or `--gam`. Use a profile with access to the necessary Admin SDK Directory resources and, for group settings, the Groups Settings API. Use standard UTF-8, comma-separated CSV output and an unfiltered GAM profile. Check the customer first.

~~~sh
gam info customerid
mkdir workspace-config
cd workspace-config
printf '.workspace/\n*.wsplan\n*.bak\n' >> .gitignore
workspace export
workspace validate
workspace plan
~~~

The first plan should be empty. Review the exported data and decide which fields should be controlled in Git. Store configuration only in a private repository appropriate for identity and group data. State, plans and audit reports may contain personal or sensitive information.

| Command | Behavior |
| --- | --- |
| `workspace export` | Read live objects into `workspace.yaml` by default and establish a baseline in `.workspace/state.json`. Existing files require `--force`, which backs them up and resets the baseline. |
| `workspace validate` | Check the desired file offline, including duplicate keys, field names, value types, nested group cycles and references to retiring objects. |
| `workspace convert -o new.yaml` | Translate the local desired resources offline. Writes a new file and leaves state unchanged. |
| `workspace plan -o review.wsplan` | Refresh live data and show proposed writes, changes in management scope and blockers. The saved plan is optional. |
| `workspace apply review.wsplan` | Refresh the plan, check it against the reviewed file, request confirmation, perform the writes, then verify convergence. Plain `workspace apply` reviews a fresh plan interactively. |
| `workspace drift` | Compare Google with the last committed baseline even if the working config is edited or invalid. Add `--include-unmanaged` to flag new top-level objects in tracked resource classes. |
| `workspace audit` | Run the official ScubaGoggles assessment. `--from-report PATH` evaluates an existing final report offline. |

Use `--config PATH`, `--state PATH`, `--gam PATH` and `--json` before or after a subcommand. By default the state path is relative to the config's parent. Give each customer a separate directory.

For a narrower first import use `workspace export --resources groups --skip-members --skip-settings`. Valid resources are `org_units`, `users` and `groups`. If you lack Groups Settings API access, omit settings. Membership import requires named USER or GROUP principals, complete direct counts and one role per address. For groups containing a CUSTOMER principal, use `--skip-members` and add member management only to supported groups. GAM warnings, inconsistent counts and malformed rows stop the import.

## Convert a JSON config

The CLI automatically discovers `workspace.yaml`, `workspace.yml` or `workspace.json`. In a fresh directory the first export creates `workspace.yaml`. To request JSON explicitly, use `workspace export --config workspace.json`. If several default files exist, specify `--config` to identify the intended one. Drift still reads the committed baseline independently of the working configuration.

Convert a local JSON file without fetching live data or changing your baseline. Use a fresh output name.

~~~sh
workspace convert --config workspace.json -o workspace.yaml
workspace validate --config workspace.yaml
workspace plan --config workspace.yaml
~~~

After review, keep a single default config filename or continue specifying `--config`. Conversion uses the same parsed values as the planner. Formatting, comments and file boundaries do not change a reviewed plan. A change to any managed value invalidates it. Use `workspace convert --config workspace.yaml -o combined.json` for a flattened JSON copy.

## Split resources by team

A root YAML file can list additional YAML files relative to its directory. For example, this is a shortened version of [the team example](examples/teams/workspace.yaml).

~~~yaml
version: 1
customer_id: C01fixture
include:
  - users/engineering.yaml
  - groups/security.yaml

org_units:
  /Engineering: {}
  /Engineering/Security:
    description: Security engineering
~~~

The [group file](examples/teams/groups/security.yaml) contains ordinary resource maps.

~~~yaml
groups:
  security@example.org:
    name: Security engineering
    settings:
      allowExternalMembers: false
    members:
      alice@example.org: OWNER
      lee@example.org: MEMBER
~~~

Only the root declares `version`, `customer_id` and `include`. Included files may contain `org_units`, `users` and `groups`. Each resource is declared once. The CLI checks references and nested group cycles across the combined configuration. Duplicate definitions fail with the conflicting filenames. Paths must stay under the root directory, with no symlinks, parent traversal, glob expansion or nested includes.

Use `true` and `false` for boolean values. Names such as `On` and `No` stay strings. Quote strings that resemble numbers or contain a colon followed by a space. The YAML reader rejects duplicate keys, tags, anchors, aliases, merge keys and multiple documents. Export writes one deterministic file. A forced export keeps the previous file byte for byte in its `.bak` copy, including comments. For a split configuration, export into a separate directory and review the changes there.

## Declare what you own

Use the customer ID printed by `gam info customerid`. See the [complete YAML example](examples/workspace.yaml) for a directory with all three resource types.

Use lowercase email keys and absolute OU paths. A declared object is created if missing on first adoption. Existing objects are compared only on specified fields. Omitting an object releases it from management on the next successful apply. The plan also reports fields being released. A missing previously tracked object or a different Google ID at an existing address blocks application until you reconcile the identity.

| Object | Supported configuration |
| --- | --- |
| [Organizational unit](https://github.com/GAM-team/GAM/wiki/Organizational-Units) | `description`. Parent OUs are created first. The root is reserved. Move occupants and remove children in an earlier apply before retiring an OU. |
| [User](https://github.com/GAM-team/GAM/wiki/Users) | `given_name`, `family_name`, `org_unit`, `suspended`. Creation requires both names, uses a GAM-generated random password and requests a password change. Handle account activation or password reset separately. The CLI discards GAM's write output. |
| [Group](https://github.com/GAM-team/GAM/wiki/Groups) | `name`, `description`, `settings`, `membership`, `members`. The settings allowlist is `allowExternalMembers` (boolean), `whoCanJoin`, `whoCanPostMessage`, `whoCanViewGroup` and `whoCanViewMembership` (GAM enum names in uppercase). |
| [Direct membership](https://github.com/GAM-team/GAM/wiki/Groups-Membership) | A map of email to `OWNER`, `MANAGER` or `MEMBER`. Nested groups use the `MEMBER` role. Inherited members are outside the direct roster. |

**Review membership mode before your first apply.** An export sets `membership` to `authoritative`. The declared roster is exact, so a manual grant produces drift and a proposed removal. A hand-written `members` map defaults to `additive`, which reconciles the listed roles and leaves other principals alone. Omit both keys to leave membership unmanaged.

**Deletion is explicit.** Replace a previously tracked group or OU's entire spec with `state: absent`. Review the plan and use `--allow-destructive` for deletions, suspensions, member removals or demotions. Deleting a group affects its entire roster. The CLI never deletes users. Use suspension for offboarding. It blocks removal or demotion of the last existing group owner during membership reconciliation and verifies earlier grants before proceeding with revocations.

## Review and apply

~~~sh
workspace validate
workspace plan --out .workspace/review.wsplan
workspace apply .workspace/review.wsplan
workspace drift --json
~~~

A saved plan binds the desired config, previous state, observed inventory and proposed operations. Apply regenerates the plan and compares it with the file. Even unrelated changes in a collection read by GAM can invalidate a saved plan. Re-plan when inputs change. The plan hashes detect changed inputs. They provide no signature or access control. Protect the config, plan, executable and state against untrusted writes. Apply derives GAM arguments from validated input and invokes the executable directly.

In CI, retain state on protected persistent storage, serialize jobs per tenant, and restrict credentials to trusted runners. Validate pull requests offline. On a trusted revision, retain the reviewed plan as a private artifact and use `workspace apply .workspace/review.wsplan --yes` after approval. Add `--allow-destructive` only for a reviewed destructive plan. Avoid exposing credentials or tenant data to untrusted pull requests.

| Exit | Meaning |
| --- | --- |
| 0 | Success. A regular plan can have proposed changes. |
| 1 | Operational failure, invalid configuration, blocked plan, stale approval or assessment error. |
| 2 | Drift detected, audit threshold reached, or changes with `plan --detailed-exitcode`. Invalid CLI syntax also uses argparse's exit 2. |

### State and recovery

State contains managed fields, Google IDs, a serial and a corruption checksum. The tool takes an exclusive local file lock and writes each state file through an atomic rename. A previous baseline is retained as `state.json.bak`. A successful no-op leaves the serial unchanged. Local file locking does not coordinate runners on separate disks.

Google may accept a change before a timeout. During apply, `state.json.journal` records progress, with the current call potentially in doubt. The last verified baseline is retained until all writes converge. Check the journal, run `workspace plan` against fresh data, then approve the remaining work. Verification retries reads with bounded backoff. The default is four retries and `--verify-retries 0` disables them. The tool never automatically retries a failed write or reverses a completed call. Restoring a state backup cannot undo Google changes.

GAM and Google provide separate operations. Directory-wide transactions, a distributed lock and protection against simultaneous edits by other administrators are outside this release. Test with a non-production tenant first. Renames, aliases, custom schemas, licenses, administrator assignments and policy remediation are also outside the current resource set.

## Audit with ScubaGoggles

Live assessments use the [official CISA tool](https://github.com/cisagov/ScubaGoggles), its native baseline policies and OPA. Follow the upstream [installation](https://github.com/cisagov/ScubaGoggles/blob/main/docs/installation/DownloadAndInstall.md), [OPA setup](https://github.com/cisagov/ScubaGoggles/blob/main/docs/installation/OPA.md) and [authentication](https://github.com/cisagov/ScubaGoggles/blob/main/docs/authentication/AuthenticationMethods.md) instructions. ScubaGoggles uses its own credentials. Its Python runtime can be installed separately from this CLI.

~~~sh
workspace audit
workspace audit --scuba-config /secure/scuba.yaml --baselines groups gmail
workspace audit --credentials /secure/sa.json --subject-email admin@example.org --json
workspace audit --from-report /secure/ScubaResults_abc.json --fail-on warning --json
~~~

The live command runs `scubagoggles gws --quiet` in a fresh output directory under `.workspace/audits/`. Use `--scuba`, `--opa-path` or `--output-dir` to customize locations. Native HTML and JSON files remain intact. When local configuration or state exists, the CLI checks the report's tenant ID against it. A live run also passes the customer ID to ScubaGoggles.

Offline mode consumes the final `ScubaResults*.json` report, including `MetaData` and `Results`. It ignores raw evidence when printing the summary. The intermediate `TestResults.json` lacks the final policy dispositions. Use `--baselines` with offline mode to require specified products to be present. The gate evaluates all products in the supplied report.

The default `--fail-on fail` returns 2 for failed controls. `warning` includes warnings, `review` also includes manual, omitted and disputed outcomes, and `never` is informational. Malformed reports, unknown statuses, tenant mismatches, missing requested products and assessment errors always return 1. The demo report is synthetic.

## Development

~~~sh
make check
~~~

After installing the project, the check builds the executable, runs the unit and subprocess integration tests against it and exercises the demo. The suite enumerates 8,192 three-person membership transitions and simulates stale approvals, silent writes, lost replies, lock contention and atomic file replacement failure. It uses synthetic providers. Confirm real GAM conventions and ScubaGoggles permissions in a test tenant before production rollout.
