# Onboarding and offboarding EDH users

Every engineer who uses the `pai edh` commands has their own account in the EDH cluster's directory. They sign in
once with `pai edh login`; from then on the CLI keeps a narrowly scoped EDH API token for them and renews it while
they use it. Passwords are never stored. This guide is for the EDH administrator who adds and removes people (for
example whoever did the one-time setup), and for the engineers, who sign in.

Contents: [Onboard a user in two commands](#onboard-a-user-in-two-commands) ·
[Before the first user (once per team)](#before-the-first-user-once-per-team) ·
[Initial passwords in a file](#initial-passwords-in-a-file-scripts-and-many-users) ·
[Many users from a CSV file](#many-users-from-a-csv-file) ·
[SSO and MFA clusters](#sso-and-mfa-clusters-no-directory-password) · [Where the token is kept](#where-the-token-is-kept) ·
[Rotation](#rotation) · [Offboarding](#offboarding) · [Command reference](#command-reference) ·
[Troubleshooting](#troubleshooting) · [Security notes](#security-notes)

## Onboard a user in two commands

**1. An EDH administrator creates the account:**

```bash
pai edh admin user add alice --email alice@example.com --first Alice --last Example
```

The command creates the directory account with a random initial password, adds it to the `pai-users` group (the
group of the PAI project in EDH), shows the password **once** on the administrator's terminal, and prints the next
steps for the new user:

```text
Initial password of alice (shown once, not stored): Xk7%Qm2-...

USER   RESULT   GROUPS     INITIAL PASSWORD
alice  created  pai-users  shown above

Next steps for alice (send them; they contain no secret):
  1. Sign in to https://edh.example.com with the initial password from your EDH administrator and change it: My Account, Change my password.
  2. In a clone of this repository (pip install -e .), sign in once; pai remembers the rest:
       pai edh login --user alice --endpoint https://edh.example.com --cluster-id edh-team1 --tls-pin 3f5a...
  3. Create a GPU desktop and open it (no settings needed):
       pai edh desktop create --name isaac01 --wait
       pai edh desktop connect isaac01
```

Give the password to the user over a channel your organisation trusts for credentials, separately from the next
steps. In scripts, with `--json` and for many users, `--password-file` writes it into a new owner-only file
instead ([below](#initial-passwords-in-a-file-scripts-and-many-users)). The CLI keeps no copy anywhere.

**2. The new user signs in:** first in the portal, to replace the initial password (My Account, Change my
password), then once with the command from the next steps:

```bash
pai edh login --user alice --endpoint https://edh.example.com --cluster-id edh-team1 --tls-pin 3f5a...
```

```text
EDH portal https://edh.example.com (cluster edh-team1; TLS: certificate pin)
EDH password for alice:
Logged in to edh-team1 as alice (user role).
Token edh_AbCd...xyz is valid until 2027-01-19T09:00:00Z; it is stored in the OS keychain.
pai renews it automatically while you use it.
```

That is all. `pai edh login` remembers the user name, the portal, the cluster and the certificate pin, so every
later command (`pai edh doctor`, `pai edh desktop create`, ...) needs no configuration, and a later sign-in is just
`pai edh login`. `--tls-pin` appears only while the portal uses EDH's default self-signed certificate; with a
certificate that your computer already trusts, it is left out. When the team's settings are in the team's fork
(`pai edh init`), `pai edh login --user alice` is enough.

- **No desktop settings either.** `pai edh desktop create` uses the one software stack your EDH projects allow for
  the instance type; else the one PAI GPU stack; else EDH's default Ubuntu 24.04 x86_64 stack, on which users serve
  themselves. With several PAI GPU stacks it lists them and stops; pass `--stack`, or set `edh.softwareStackId`
  once with `pai config set`.
- **The PAI software on the desktop.** With your own AWS identity (an IAM Identity Center profile that carries the
  PAI desktop user policy), `pai edh desktop create isaac01 --install` creates the desktop and installs Isaac Sim,
  Isaac Lab, rootless containers and the pai CLI on it; `pai edh desktop install isaac01` does the same for an
  existing desktop ([user guide](user-guide.md#5-software-on-your-desktop)).
- **Training jobs** need only the EDH sign-in: `pai edh catalog`, then `pai edh run gpu-check --watch`
  ([Run PAI training through EDH](training-jobs.md)).
- **A second computer** runs the same `pai edh login` line. With access to the same Secrets Manager secret it
  reuses the token (no password prompt, no new token) and remembers the login on that computer too; without it,
  it asks for the password and creates a token of its own.

### What `pai edh login` does

1. It shows the portal and cluster it is about to use. With AWS credentials that can read the cluster's SSM
   parameters, it checks that the portal URL is one that EDH itself records for the cluster
   (`/edh/<cluster_id>/configuration/LoadBalancerDNSName` or `ControllerWebUIUrl`), and stops before anything is
   sent if it is not (exit 2); without AWS access this check is skipped. An anonymous `GET /ping` proves that the
   portal is reachable over a verified TLS connection.
2. It asks for the password with a hidden prompt. The password is not accepted as a flag or an environment
   variable, is never echoed, logged or written anywhere, and is sent only on a TLS connection that was verified
   before the first byte left your computer.
3. One call exchanges it for a scoped API token: `POST /api/user/tokens/authenticate` (EDH 26.11.0 or later), with
   the user name and the password in EDH's user and password request headers and the token request as JSON: the
   scope document of the role and an explicit lifetime, 30 days and renewable for users, 8 hours and not renewable
   for the `operator` role. There is no portal session and no cookie. For the `operator` role, the new token then
   asks EDH whether its user is an administrator, and is revoked at once if not.
4. It stores the token in the [token store](#where-the-token-is-kept) and revokes the user's previous CLI token.
   Only the token's hint (`edh_AbCd...xyz`) and its expiry are printed, never the token.

If a valid token with the same scope is already stored, `login` says so, remembers the login on this computer,
and changes nothing else (`--force` replaces the token). Three wrong passwords end the attempt.

## Before the first user (once per team)

| Item | Who | How |
|---|---|---|
| EDH 26.11.0 or later, scoped API tokens on ("My API Tokens", on by default) | EDH administrator | `pai edh doctor` reports the version |
| The team's EDH settings | PAI administrator or the team's first engineer | `pai edh init --cluster-id <cluster_id> [--tls-pin-from-acm <certificate ARN>] --project <desktop_project>`, then commit the `edh` block of `config.json` to the team's own fork. It reads EDH's own record read-only (portal, Region, release, VPC, desktop subnets) and writes no token, password, user name or AWS profile. Then `pai edh doctor --aws` |
| The directory groups `pai-users` (engineers) and `pai-viewers` (reviewers), linked to the PAI projects | EDH administrator | One-time setup step `OP-C6`; on an existing Active Directory or OpenLDAP, the directory's owner creates them |
| How computers trust the portal certificate | EDH administrator | A certificate from a CA your computers trust needs nothing. While the portal uses EDH's default self-signed certificate, `pai edh init --tls-pin-from-acm <certificate ARN>` puts its pin into the team's settings (`pai edh admin tls-pin --from-acm <certificate ARN>` prints it). For a private CA, users set `edh.caBundle` or `PAI_EDH_CA_BUNDLE` to the CA's PEM file |
| `pai` on the administrator's computer | EDH administrator | `pip install -e .` in a clone of this repository |
| The administrator's own token | EDH administrator | `pai edh login --user <admin> --role operator --endpoint ... --cluster-id ...` |
| Token renewal length (recommended) | EDH administrator | A user token lasts 30 days. After that, EDH renews it to "now plus the token policy's default lifetime", 24 hours unless changed, so a user who does not use the CLI for most of a day (over a weekend, for example) signs in again. With a default lifetime of 168 hours a renewal covers a week, weekends included. Set it once as an EDH administrator through EDH's admin API, `PUT /api/admin/tokens/policy` with the JSON body `{"default_lifetime_hours": 168}` (the maximum lifetime, 720 hours by default, stays). The `operator` role's token cannot change the token policy on purpose |

The administrator signs in with an EDH **administrator** account and the `operator` role. That token can manage
users, groups, passwords and API tokens and create or register the PAI desktop stacks and VDI profiles
(`pai edh admin stack`), nothing else; it lasts 8 hours, is not renewable, and stays on the administrator's computer
(OS keychain, else an owner-only file) unless `--store secretsmanager` says otherwise. Every `pai edh admin user` command first checks with EDH that the token's user is an administrator and
refuses to run otherwise, before anything is created or changed.

## Initial passwords in a file (scripts and many users)

```bash
pai edh admin user add alice --email alice@example.com --password-file ~/edh-initial-passwords.csv
```

- The password goes into a **new** file with mode 0600: one `user,password` line per created user, after a header
  that names the cluster and the portal. The CLI creates the file itself and refuses an existing file, a symbolic
  link, a missing directory and any path inside this repository, so the file cannot end up in a commit. A file
  that receives no password (every user already existed, or EDH refused them) is removed again.
- The password is never shown, never part of `--json` output and never stored anywhere else: not in AWS, not in
  the CLI's state, not in a log.
- Give each line to its user over a channel your organisation trusts for credentials, then delete the file.
- `--password-file` is the choice for scripts and `--json`. Without it, `add` and `reset-password` show the
  password once on an interactive terminal and refuse otherwise.

## Many users from a CSV file

```bash
pai edh admin user add --from-csv team.csv --password-file ~/team-passwords.csv
```

```text
# team.csv: one user per line, header first; lines starting with # are ignored
user,email,first_name,last_name,sudo,groups
alice,alice@example.com,Alice,Example,no,pai-users
bob,bob@example.com,"Mary Ann",Example,no,pai-users;pai-viewers
carol,carol@example.com,,,no,
```

- Only `user` and `email` are required. `sudo` is `yes` or `no` (EDH administrator rights); `groups` lists groups
  separated by `;` or spaces, and an empty value means `pai-users` (or the `--group` options, or none with
  `--no-group`). User names are lowercased.
- The whole file is checked first. If any line has a problem (an unknown column, a user name EDH refuses, a bad
  email address, a name with a character the directory cannot store, a user listed twice), every problem is listed
  with its line number and **nothing is created**.
- The command asks for confirmation (`--yes` in scripts) and lists administrator rights in the question.
- Users that already exist are skipped, so the same file can be run again after fixing a failure. The summary shows
  each user's result; without `--password-file` each password is shown once on the terminal as it is created.

## SSO and MFA clusters (no directory password)

Users who sign in to the portal through single sign-on or with a second factor may have no directory password that
the CLI can use. They create the token in the portal and paste it:

1. Print the scope document: `pai edh token scope` (EDH administrators: `pai edh token scope --role operator`).
2. In the portal, open My API Tokens, create a token with a **custom** scope, paste the document, choose a lifetime
   of 30 days or less, and keep it renewable.
3. Paste the token into the CLI (it is read from stdin, or with a hidden prompt on a terminal):

   ```bash
   pai edh login --user alice --token-stdin --endpoint https://edh.example.com --cluster-id edh-team1
   ```

The CLI checks the token with EDH, stores it like a password login would, and warns if its scope lacks endpoints
the CLI uses or allows more than it needs. Pipelines and other automation use a token of a dedicated directory user
in the environment instead: `PAI_EDH_USER` and `PAI_EDH_TOKEN` (quote the token in shells; it contains characters
such as `$` and `&`). The CLI never stores or renews environment tokens.

<details>
<summary>The user scope document (<code>pai/edh/scopes/user.json</code>)</summary>

The token can call exactly these endpoints and methods, the ones the CLI calls; a trailing `*` matches the rest of
the path (a token id). It cannot reach EDH's admin API, cannot create further tokens, and cannot read legacy API
keys or run commands. Sharing changes are not in it on purpose: EDH 26.11.0 accepts them only from a portal
sign-in, so `pai edh share grant`, `revoke` and `link` ask for the password once and make the change on a one-time
portal session that ends right after it.

```json
{
  "allow": {
    "/api/user/tokens": ["GET"],
    "/api/user/tokens/*": ["POST", "DELETE"],
    "/api/user/tokens/policy": ["GET"],
    "/api/user/resources_permissions": ["GET"],
    "/api/ldap/user": ["GET"],
    "/api/cost_management/budget": ["GET"],
    "/api/cost_management/pricing": ["GET"],
    "/api/dcv/virtual_desktops/list": ["GET"],
    "/api/dcv/virtual_desktops/session_state": ["GET"],
    "/api/dcv/virtual_desktops/instance_type_specs": ["GET"],
    "/api/dcv/virtual_desktops/connection_file": ["GET"],
    "/api/dcv/virtual_desktops/create": ["POST"],
    "/api/dcv/virtual_desktops/start": ["PUT"],
    "/api/dcv/virtual_desktops/stop": ["PUT"],
    "/api/dcv/virtual_desktops/schedule": ["PUT"],
    "/api/dcv/virtual_desktops/resize": ["PUT"],
    "/api/dcv/virtual_desktops/delete": ["DELETE"],
    "/api/dcv/session_sharing/grants": ["GET"],
    "/api/dcv/session_sharing/profiles": ["GET"],
    "/api/dcv/session_sharing/users/search": ["GET"],
    "/api/containers/batch/job_queue": ["GET"],
    "/api/containers/batch/job_definition": ["GET"],
    "/api/containers/batch/jobs": ["GET"],
    "/api/containers/batch/job": ["POST", "DELETE"],
    "/api/containers/eks/list_clusters": ["GET"],
    "/api/containers/eks/jobs": ["GET"],
    "/api/containers/eks/job": ["POST", "DELETE"],
    "/api/containers/ecr/repository": ["GET"]
  },
  "deny": {
    "/api/admin/*": ["*"],
    "/api/user/tokens": ["POST"],
    "/api/user/api_key": ["*"],
    "/api/user/run_command": ["*"]
  }
}
```

`GET /api/ldap/user` is in the list because EDH's own lookup of the desktop stacks a user may launch calls it with
the user's token. The `/api/containers/eks/...` and `/api/containers/ecr/repository` paths serve `pai edh eks` and the
EKS backend of `pai edh run`; `GET /api/containers/eks/job` stays out on purpose. A token from before these paths
were added is replaced by the next plain `pai edh login` (`pai edh doctor` warns until then).

</details>

## Where the token is kept

`pai edh` commands look for a token in this order and use the first one they find:

| Layer | Used when | Notes |
|---|---|---|
| `PAI_EDH_TOKEN` with `PAI_EDH_USER` | The variables are set (pipelines, automation) | Never written or renewed by the CLI |
| AWS Secrets Manager, `physical-ai/edh/<cluster_id>/<user>` | Your own AWS credentials are available (not a shared machine role) | Shared by your computers; read and written with your AWS credentials |
| OS keychain | macOS Keychain, or the Secret Service on Linux (`secret-tool`) | The token never appears in a process argument list |
| Owner-only file, `~/.config/pai/edh/<cluster_id>.json` | Otherwise | Mode 0600 in a 0700 directory; the CLI refuses wider permissions. `PAI_EDH_STATE_DIR` moves it |

`pai edh login --store secretsmanager|keychain|file` picks a layer explicitly; a layer that cannot be used is an
error, and the new token is then revoked again rather than left behind. The file also remembers the user name, the
portal, the cluster and the certificate pin, even when the token itself is in Secrets Manager or the keychain, and
`pai edh login` writes it on every computer it runs on, also when it reuses a token from Secrets Manager. When the
file says that the token lives in the keychain or the file, a Secrets Manager secret that your AWS credentials
cannot read is skipped without a warning.

AWS permissions for the token secret (replace the account id, Region, cluster id and user):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "AliceKeepsHerEdhToken",
    "Effect": "Allow",
    "Action": ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:CreateSecret",
               "secretsmanager:TagResource"],
    "Resource": "arn:aws:secretsmanager:<region>:111122223333:secret:physical-ai/edh/edh-team1/alice-??????"
  }]
}
```

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "AdministratorOffboardsPaiEdhTokenSecrets",
    "Effect": "Allow",
    "Action": ["secretsmanager:DescribeSecret", "secretsmanager:DeleteSecret"],
    "Resource": "arn:aws:secretsmanager:<region>:111122223333:secret:physical-ai/edh/edh-team1/*"
  }]
}
```

Secrets Manager appends six random characters to every secret ARN; the `-??????` pattern matches exactly alice's
token secret and no other user's. Users without AWS access keep their token in the OS keychain.

A new token secret is encrypted with the AWS managed key of Secrets Manager. When your policy requires a customer
managed key, set `edh.tokenSecretKmsKeyId` to the key's id, alias or ARN (`pai config set edh.tokenSecretKmsKeyId
alias/<key-alias>`) before the first `pai edh login`; secrets that already exist keep their key. Each user then also
needs this grant on that key, and the key policy must allow it (Secrets Manager encrypts with `GenerateDataKey` and
decrypts with `Decrypt`, on the user's behalf):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "AliceUsesTheTokenSecretKey",
    "Effect": "Allow",
    "Action": ["kms:GenerateDataKey", "kms:Decrypt"],
    "Resource": "arn:aws:kms:<region>:111122223333:key/<key-id>",
    "Condition": {"StringEquals": {"kms:ViaService": "secretsmanager.<region>.amazonaws.com"}}
  }]
}
```

## Rotation

| What | How |
|---|---|
| The user's API token | Renewed automatically while it is used, once less than 72 hours, or three quarters of EDH's renewal length, remain. EDH extends a token to its policy's default lifetime from now (24 hours unless an EDH administrator changed it), so with that default pai renews when less than 18 hours remain: every renewal gains at least 6 hours, which keeps EDH's renewal budget for months, and the last command of a workday keeps the token valid the next morning. `pai edh token renew` does the same on demand; `pai edh token list` shows every active token of the user, with the one this computer uses marked. `pai edh login --force` replaces the token (the old one is revoked). EDH allows five active tokens per user by default; when the limit is reached, `login` frees the slot of this computer's previous token, or names the existing tokens to revoke on the My API Tokens page |
| The scope, after an upgrade of `pai` | `pai edh doctor` reports a token whose scope lacks endpoints the commands need; `pai edh login` then creates one with the current scope |
| A user's password | The user changes it in the portal (My Account, Change my password). An EDH administrator sets a new random one with `pai edh admin user reset-password alice [--password-file FILE]`. A password reset does not revoke API tokens; add `--revoke-tokens` after a suspected compromise |
| An EDH administrator's token | Lasts 8 hours and is not renewed: sign in again with `--role operator`. It is kept next to the administrator's regular token, never instead of it: the administrator commands use it, every other command the regular one (`pai edh whoami --role operator`, `pai edh logout --role operator`) |
| The portal certificate | After an EDH administrator replaces it, the team runs `pai edh init` again and users sign in again with the new pin (`pai edh login --tls-pin <new pin>`), or with none once the certificate is from a CA their computers trust |

## Offboarding

When someone leaves the team, an EDH administrator runs:

```bash
pai edh admin user remove alice
```

The command shows what it will do and asks for confirmation (`--yes` in scripts):

1. **Revoke all of the user's EDH API tokens.** This always happens first.
2. **Delete the directory account.** EDH moves the home directory to a backup folder (`<home>_<timestamp>`); archive
   anything the team needs before that.
3. **Delete the user's token secret** in AWS Secrets Manager (`physical-ai/edh/<cluster_id>/alice`), with the
   administrator's AWS credentials. `--keep-secrets` keeps it.

Then, in the portal or with the administrator's tools:

- delete the user's desktops (Admin, Virtual Desktops), because root volumes cost money while they exist;
- remove the user from Batch allow-lists if you use them (the `AllowedUsers` feature-flag overlay and the
  `batch_allowed_users` variable of `edh-on-aws/infra`), because the lists match user names and a later account
  with the same name would inherit the access;
- remove the user's AWS access, if they had any.

On a cluster connected to an existing Active Directory or OpenLDAP, EDH refuses to delete the account: the command
still revokes the tokens and tells you to delete the user in the directory itself. Engineers who stop using the CLI
on a computer run `pai edh logout`, which revokes the token and deletes it from the store (`--local-only` when EDH
is unreachable: the token then stays valid until it expires or is revoked in the portal). For a lost laptop, revoke
its token on the My API Tokens page, or have an EDH administrator run
`pai edh admin user reset-password alice --revoke-tokens`.

## Command reference

| Command | Who | What |
|---|---|---|
| `pai edh login [--user U] [--endpoint URL] [--cluster-id ID] [--tls-pin SHA256] [--role user\|operator] [--store auto\|secretsmanager\|keychain\|file] [--token-stdin] [--force]` | Everyone | Sign in once; the token is stored and renewed |
| `pai edh whoami` | Everyone | User, cluster, portal, token hint, expiry, renewals, store |
| `pai edh logout [--local-only] [--yes]` | Everyone | Revoke the stored token and delete it |
| `pai edh token list` · `token renew` · `token scope [--role R]` | Everyone | Active tokens (hints only), renewal now, the scope document |
| `pai edh init --cluster-id ID [--tls-pin-from-acm ARN \| --tls-pin-sha256 SHA256 \| --ca-bundle FILE] [--project P] [--dry-run]` | Once per team | Write the team's non-secret EDH settings into `config.json` |
| `pai edh admin user add NAME --email E [--first F] [--last L] [--sudo] [--group G]... [--no-group] [--password-file FILE]` | EDH administrator | Create a user and deliver the initial password once |
| `pai edh admin user add --from-csv FILE [--password-file FILE] [--yes]` | EDH administrator | Create many users; existing ones are skipped |
| `pai edh admin user list [--query TEXT]` | EDH administrator | Directory user names |
| `pai edh admin user remove NAME [--keep-secrets] [--yes]` | EDH administrator | Offboard: tokens, account, token secret |
| `pai edh admin user reset-password NAME [--password-file FILE] [--revoke-tokens] [--yes]` | EDH administrator | New random password, delivered once |

Every command accepts `--json` (one `pai.edh/v1` document on stdout; confirmations then need `--yes`). Exit codes:
0 success, 1 declined, 2 usage or confirmation needed, 3 not signed in, refused or not an administrator, 4 not
found, 5 EDH or AWS error, 7 network or TLS failure.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `TLS verification failed` or `does not match edh.tlsPinSha256` (exit 7) | The portal certificate is not trusted, or it changed | Use the current pin from your team's settings (`--tls-pin`), or set `edh.caBundle` for a private CA; ask an EDH administrator whether the certificate was replaced |
| `cannot reach EDH` or a timeout (exit 7) | Your network is not on EDH's client allow-list, or a VPN is missing | Ask an EDH administrator; `pai edh doctor` shows the network check |
| `EDH did not accept the user name or password` (exit 3) | Wrong password, or the account is outside the directory groups allowed to sign in | Try the portal sign-in; ask an EDH administrator about group membership |
| `the portal did not answer the password exchange` (exit 5) | EDH older than 26.11.0, or the endpoint is not the portal itself | Use the portal's base URL (`https://host`); upgrade EDH, or use `--token-stdin` |
| `Token limit reached` (exit 3) | Five active tokens already exist | Revoke unused ones on the My API Tokens page; `pai edh token list` shows them |
| `the password prompt needs a terminal` (exit 2) | `login` ran in a script | Run it in a terminal, or use `--token-stdin` |
| `the stored token cannot run operator commands` (exit 3) | The stored token is a user token, not an administrator's `operator`-role token | `pai edh login --user <admin> --role operator` |
| `... is not an EDH administrator` (exit 3) | The account has no administrator rights | Use an administrator account; rights change through the directory or the portal |
| `the initial password is shown on this terminal only` (exit 2) | `add` or `reset-password` ran without a terminal or with `--json` | Add `--password-file` with a new file outside the repository |
| `the portal URL differs from the EDH cluster's own entry` (exit 2) | The URL is not the one EDH records for the cluster (a typo, an old DNS name, or a look-alike host); nothing was sent | Use the URL that `pai edh init` wrote; if an EDH administrator gave the portal a new DNS name, EDH's DNS-change procedure also updates `/edh/<cluster_id>/configuration/LoadBalancerDNSName` |
| `EDH did not delete ...: ... existing directory` | The cluster uses an existing Active Directory or OpenLDAP | Delete the account in the directory; the tokens are already revoked |
| `could not add ... to group pai-users` | The group does not exist yet | Create the PAI groups (one-time setup step `OP-C6`), then add the membership in the portal |

## Security notes

- The CLI verifies TLS on every connection (system trust store, CA bundle or certificate pin); there is no switch
  that turns verification off. With a pin, the certificate is checked before any byte of a request is sent.
- Passwords are typed only into a hidden prompt or the portal. Initial passwords are random (20 characters from
  four character classes, without the user's names) and are delivered once: shown on the administrator's terminal, or
  written into the new owner-only file that `--password-file` names. Apart from that one delivery, the CLI never
  stores, logs or prints a password, and it keeps no copy in AWS or anywhere else.
- Tokens are printed only as hints (`edh_AbCd...xyz`), and every line the CLI prints passes a redaction filter.
- The CLI's token can call only the endpoints the CLI uses (the scope document above), and it cannot create
  further tokens. Sharing changes use a one-time portal session instead, because EDH accepts them only from one.
- With AWS access, `pai edh login` refuses a portal URL that EDH does not record for the cluster, before a
  password or a token is sent.
- The CLI requests an explicit token lifetime and renews the token only while it is used. Protect the EDH portal
  with your organisation's standard controls, and when someone leaves, revoke their API tokens before removing the
  account: `pai edh admin user remove` does both, in that order.
