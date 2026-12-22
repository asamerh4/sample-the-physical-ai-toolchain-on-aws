# Sign in, and add or remove teammates

Status (2026-12-21): [partly tested live](../README.md#validation-status). Signing in with a password or with a token
is tested live. Adding, renewing and removing accounts is not tested live.

## What you get

You sign in once from your computer to EDH (Engineering Development Hub), the portal in your AWS account that runs
your desktops and jobs. pai keeps and renews your sign-in token, and the sign-in took 1 second in the newcomer test.

## Before you start

- The `pai` CLI is on your computer: `pip install -e .` in a clone of this repository
  ([Start here](../README.md#start-here)).
- PAI, the Physical AI Toolchain in this repository, is connected to your EDH cluster
  ([one-time setup](one-time-setup.md)).
- Your EDH user is in the group `pai-users`. The one-time setup creates the group and adds you.
- You have your three sign-in values. The table says where to find them.

| Value | What it is | Where to find it |
|---|---|---|
| Portal URL | The address of the EDH portal, `https://<host>` | Your browser's address bar on the portal, or the `cli_settings` output below |
| Cluster id | The name of your EDH cluster; it starts with `edh-`, for example `edh-team1` | The name given to EDH's installer, or the `cli_settings` output below |
| Certificate pin | The fingerprint of EDH's self-signed portal certificate, so that pai trusts that portal | The `tls_pin_command` of the `cli_settings` output; if someone else runs EDH, ask them |

If you did the one-time setup yourself, print the values from PAI's Terraform:

```bash
terraform -chdir=edh-on-aws/infra output cli_settings   # not tested live
```

It shows `PAI_EDH_ENDPOINT`, `PAI_EDH_CLUSTER`, the Region, the portal certificate's ARN and a ready
`tls_pin_command`. That command is `pai edh admin tls-pin --from-acm <certificate ARN>`: run it with your AWS
credentials, and it prints the pin. You need the pin only while the portal uses EDH's self-signed certificate.

## Sign in for the first time

1. If your account came with an initial password, change it in the portal first: My Account > Change my password.

2. Sign in from your computer. If your computer has AWS credentials, read
   [Where the token is kept](#where-the-token-is-kept) first.

   ```bash
   pai edh login --user <you> --endpoint <portal URL> --cluster-id <cluster id> --tls-pin <sha256>   # tested live
   ```

   pai asks for your EDH password. It prints `Logged in to <cluster id> as <you> (user role).`, then the token's
   expiry and where pai keeps it. Leave out `--tls-pin` when your computer already trusts the portal's certificate.

3. Check that pai knows you:

   ```bash
   pai edh whoami   # tested live
   ```

   It prints your user, cluster and portal, and the token's hint and expiry. The token itself never appears.

4. Check your whole setup. If your EDH desktop project is not named `pai`, first run
   `pai config set edh.project <project>` (tested live).

   ```bash
   pai edh doctor   # tested live
   ```

   It ends with `Summary: <n> pass, <n> warn, <n> fail, <n> skip` and exits 0 when no check fails. A failing check
   prints its fix ([Start with `pai edh doctor`](troubleshooting.md#start-with-pai-edh-doctor)).

pai remembers your user, portal, cluster and pin, so a later sign-in is `pai edh login` with no flags. Your password
is never stored or logged. pai sends it only over a verified connection, and gets back a scoped API token: a token
that can call only what pai needs. It lasts 30 days, and pai renews it while you use it
([Tokens: scope, lifetime and renewal](reference/security.md#tokens-scope-lifetime-and-renewal)).

## Sign in with a token instead of a password

Use a token on a cluster with single sign-on or a second factor, where you may have no password that pai can use.
Scripts use a token too.

1. Print the scope document that the token needs:

   ```bash
   pai edh token scope   # not tested live
   ```

   It prints the JSON document that you find at the end of this section.

2. In the portal, open My API Tokens and create a token with a custom scope. Paste the document, choose a lifetime of
   30 days or less, and keep the token renewable. This portal step is not tested live.

3. Sign in with the token. pai asks you to paste it, and hides what you type:

   ```bash
   pai edh login --user <you> --endpoint <portal URL> --cluster-id <cluster id> --tls-pin <sha256> --token-stdin   # tested live
   ```

   pai checks the token with EDH, keeps it like a password sign-in and prints the same `Logged in to ...` line. It
   warns when the token's scope differs from the document. In a script, pipe the token in instead.

For CI and other automation, set `PAI_EDH_USER` and `PAI_EDH_TOKEN` instead (tested live). pai never stores or renews
such a token. Quote the token in shells, because it contains characters such as `$` and `&`.

<details>
<summary>The user scope document (<code>pai/edh/scopes/user.json</code>)</summary>

The token may call exactly these endpoints, the ones pai uses. A trailing `*` matches the rest of a path, such as a
token id. [Tokens: scope, lifetime and renewal](reference/security.md#tokens-scope-lifetime-and-renewal) explains
what the token can and cannot do.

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

A token from before a path was added is replaced by the next `pai edh login`. `pai edh doctor` warns until then.

</details>

## Sign in on your desktop or a second computer

- On a PAI desktop, run `pai edh login` (tested live). It asks for your EDH user name and password. The portal,
  cluster and pin come from `/etc/pai/config.json`, which the desktop install writes.
- On a second computer, run the same login line as on the first (not tested live). With access to the same Secrets
  Manager secret, pai reuses your token and asks for no password. Without it, pai asks for your password and makes a
  new token for that computer.

## Where the token is kept

pai looks for a token in this order, and uses the first one that it finds:

| Store | Used when | Notes |
|---|---|---|
| `PAI_EDH_TOKEN` with `PAI_EDH_USER` | Both variables are set | pai never writes or renews this token |
| AWS Secrets Manager, `physical-ai/edh/<cluster_id>/<user>` | Your own AWS credentials work; a shared machine role does not count | Your computers share it |
| The OS keychain | macOS Keychain, or the Secret Service on Linux (`secret-tool`) | The token never appears in a process list |
| An owner-only file, `~/.config/pai/edh/<cluster_id>.json` | No other store works | Mode 0600; `PAI_EDH_STATE_DIR` moves it |

With AWS credentials, the secret's Region is `edh.region`, else `AWS_DEFAULT_REGION`, else `us-east-2` from the
repository's `config.json`. Set EDH's Region before you sign in, and keep it in your shell profile:
`export AWS_DEFAULT_REGION=<region>` (not tested live). Otherwise a later command may look for the token in another
Region.

To choose a store yourself, add `--store secretsmanager`, `--store keychain` or `--store file` to `pai edh login`.
Only `--store file` is tested live. The file also remembers your user, portal, cluster and pin, wherever the token
itself is.

The EDH admin sign-in, the 8-hour token for `pai edh admin` commands, never goes to Secrets Manager. pai refuses
`--role operator` with `--store secretsmanager`.

<details>
<summary>AWS permissions for a token in Secrets Manager</summary>

Your own AWS identity needs this grant on your token secret. Replace the Region, account id, cluster id and user.
Secrets Manager appends six random characters to every secret ARN, and `-??????` matches exactly those.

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

Whoever removes teammates needs this grant on every token secret of the cluster:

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

A new token secret uses the AWS managed key of Secrets Manager. If your policy requires a customer managed key, set
it before your first sign-in: `pai config set edh.tokenSecretKmsKeyId alias/<key-alias>`.

Existing secrets keep their key. Each user then also needs this grant on the key, and the key policy must allow it:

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

</details>

<a id="add-a-teammate"></a>

## Add a teammate (not tested live)

Skip this section while you work alone. Before you add the first teammate:

- Sign in with your EDH admin sign-in: `pai edh login --user <admin> --role operator`. It lasts 8 hours and is
  not renewable.
- Make sure that the group `pai-users` exists (runbook step OP-C6). Otherwise `add` creates the account without
  the group and warns `could not add <user> to group pai-users`.
- On a cluster with an existing Active Directory or OpenLDAP, the directory's owner creates the accounts.

Then create the account:

```bash
pai edh admin user add alice --email alice@example.com   # not tested live
```

- It creates the account with a random 20-character password, adds it to `pai-users`, and shows the password once.
- Give the password to your teammate over a channel that you trust for credentials, apart from the next steps.
- It also prints next steps, which contain no secret. Their two desktop lines are not tested live:
  `pai edh desktop create --name isaac01 --wait` and `pai edh desktop connect isaac01`. Send your teammate to
  [Sign in for the first time](#sign-in-for-the-first-time) and [Get a GPU desktop](gpu-desktop.md) instead.
- Sign out of the admin sign-in when you are done: `pai edh logout --role operator`.

## Add many teammates at once (not tested live)

Sign in with your EDH admin sign-in, as above. Then list your teammates in a CSV file:

```bash
pai edh admin user add --from-csv team.csv --password-file ~/team-passwords.csv   # not tested live
```

```text
user,email,first_name,last_name,sudo,groups
alice,alice@example.com,Alice,Example,no,pai-users
bob,bob@example.com,Bob,Example,no,pai-users;pai-viewers
```

- Only `user` and `email` are required. `sudo` is `yes` or `no` (EDH admin rights). An empty `groups` means
  `pai-users`.
- pai checks the whole file first. If any line has a problem, it lists every problem and creates nothing.
- Users that already exist are skipped, so you can run the same file again after a fix.
- `--password-file` writes each new password into a new owner-only file outside this repository. Hand each line to
  its user, then delete the file. Scripts and `--json` need it, because pai shows passwords only on a terminal.

## Renew tokens and reset passwords (not tested live)

| To do this | Run |
|---|---|
| Renew your token now; pai also renews it by itself | `pai edh token renew` |
| See your active tokens; `*` marks the one this computer uses | `pai edh token list` |
| Replace your token, and revoke the old one | `pai edh login --force` |
| Give a teammate a new random password | `pai edh admin user reset-password alice` |

A password reset does not revoke tokens. After a suspected compromise, add `--revoke-tokens`. `--password-file` works
here as in `add`.

EDH allows five active tokens per user by default. At that limit, revoke unused ones on the My API Tokens page.

<a id="remove-a-teammate"></a>

## Remove a teammate (not tested live)

```bash
pai edh admin user remove alice   # not tested live
```

It shows its plan and asks you to confirm (`--yes` in scripts). Then, in this order, it:

1. Revokes all of the user's EDH API tokens.
2. Deletes the directory account. EDH moves the home directory to a backup folder.
3. Deletes the user's token secret in Secrets Manager, unless you add `--keep-secrets`.

Then finish by hand:

- Delete the user's desktops in the portal (Admin > Virtual Desktops), because their disks cost money.
- Remove the user from the Batch user list (`batch_allowed_users` in `edh-on-aws/infra`, runbook step OP-C5), if you
  use one. A later account with the same name would inherit the access.
- Remove the user's AWS access, if they had any.

On an existing Active Directory or OpenLDAP, EDH refuses to delete the account. The command still revokes the
tokens, and you delete the account in the directory.

On a computer that you stop using, run `pai edh logout`: it revokes the token and deletes it. When EDH is
unreachable, `--local-only` deletes the token without revoking it, so the token stays valid until it expires. For a
lost laptop, revoke its token on the My API Tokens page.

## If sign-in fails

| You see | Do this |
|---|---|
| `does not match edh.tlsPinSha256` (exit 7) | Get the current pin with your AWS credentials: `pai edh admin tls-pin --from-acm <certificate ARN>`. Sign in again with `--tls-pin <sha256>` |
| `connection to ... failed`, or a timeout (exit 7) | Connect your VPN. Check that your network is on EDH's client allow-list |
| `EDH did not accept the user name or password` (exit 3) | Try the same password in the portal. Check that your user is in `pai-users` |
| `the portal did not answer the password exchange` (exit 5) | Use the portal's base URL, `https://<host>`, or sign in with `--token-stdin` |
| `the password prompt needs a terminal` (exit 2) | Run `pai edh login` in a terminal, or sign in with `--token-stdin` |

More: [Sign-in, certificate and network problems](troubleshooting.md#sign-in-certificate-and-network-problems).

## Next

- [Get a GPU desktop with Isaac Sim and Isaac Lab](gpu-desktop.md)
- [Your first job](training-jobs.md#your-first-job)
- [Fix a problem](troubleshooting.md)
