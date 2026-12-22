# Sign in, and add or remove teammates

You sign in to EDH once from your computer. The CLI then keeps a scoped API token and renews it while you use it,
so later commands ask for no password. The sections from [Add a teammate](#add-a-teammate) on are
for the administrator who adds and removes engineers.

You need:

- The `pai` CLI on your computer, installed as in the [Quickstart](../README.md#quickstart).
- The PAI Toolchain connected to your EDH cluster by the [one-time setup](one-time-setup.md).
- An EDH user in the group `pai-users`. The one-time setup creates the group and adds you.

## Get your sign-in values

The first sign-in needs three values. If someone else runs EDH, ask them for these.

- `<portal URL>` is the address of the EDH portal, `https://<portal host>`, as your browser shows it.
- `<cluster id>` is the name of your EDH cluster, as given to EDH's installer. It starts with `edh-`, for example
  `edh-team1`.
- `<sha256>` is the certificate pin, the SHA-256 fingerprint of the portal's certificate, so that the CLI trusts
  that portal. You need it only while the portal uses EDH's self-signed certificate.

If you ran the one-time setup yourself, print the values from the PAI Toolchain's Terraform. This output has not run
live.

```bash
terraform -chdir=edh-on-aws/infra output cli_settings
```

It shows `PAI_EDH_ENDPOINT`, `PAI_EDH_CLUSTER`, the Region, the portal certificate's ARN and a ready
`tls_pin_command`. Run that command with your AWS credentials, and it prints the pin:

```bash
pai edh admin tls-pin --from-acm <certificate ARN>
```

## Sign in for the first time

1. If your account came with an initial password, change it in the portal first, under My Account > Change my
   password.

2. If your computer has AWS credentials, set EDH's Region, and keep this line in your shell profile. The CLI then
   keeps your token in Secrets Manager in that Region, and later commands look for it there.

   ```bash
   export AWS_DEFAULT_REGION=<region>
   ```

3. Sign in. The CLI asks for your EDH password. Leave out `--tls-pin` when your computer already trusts the portal's
   certificate.

   ```bash
   pai edh login --user <user> --endpoint <portal URL> --cluster-id <cluster id> --tls-pin <sha256>
   ```

   It prints `Logged in to <cluster id> as <user> (user role).`, then the token's expiry and where the CLI keeps it.

4. Check that the CLI knows you. This prints your user, cluster and portal, and the token's hint and expiry. The
   token itself never appears.

   ```bash
   pai edh whoami
   ```

5. If your EDH desktop project is not named `pai`, give the CLI its name:

   ```bash
   pai config set edh.project <project>
   ```

6. Check your whole setup:

   ```bash
   pai edh doctor
   ```

   It ends with `Summary: <n> pass, <n> warn, <n> fail, <n> skip` and exits 0 when no check fails. A failing check
   prints its fix, and [Start with `pai edh doctor`](troubleshooting.md#start-with-pai-edh-doctor) has more.

Later sign-ins are `pai edh login` without flags, because the CLI remembers your user, portal, cluster and pin. Your
password is never stored or logged. The CLI sends it only over a verified connection and gets back a token that can
call only what the CLI needs. The token lasts 30 days.
[Tokens: scope, lifetime and renewal](reference/security.md#tokens-scope-lifetime-and-renewal) has the details.

With the checks passing, [run your first job](training-jobs.md#run-your-first-job) or
[set up a GPU desktop](gpu-desktop.md).

## Sign in with a token instead of a password

Use a token on a cluster with single sign-on or a second factor, where you may have no password that the CLI can
use. Scripts use a token too. The first two steps have not run live.

1. Print the scope document that the token needs. It is the document at the end of this section.

   ```bash
   pai edh token scope
   ```

2. In the portal, open My API Tokens and create a token with a custom scope. Paste the document, choose a lifetime
   of 30 days or less, and keep the token renewable.

3. Sign in with the token. The CLI asks you to paste it and hides what you type. In a script, pipe the token in
   instead.

   ```bash
   pai edh login --user <user> --endpoint <portal URL> --cluster-id <cluster id> \
     --tls-pin <sha256> --token-stdin
   ```

   The CLI checks the token with EDH, keeps it as it keeps a password sign-in, and prints the same `Logged in to`
   line. It warns when the token's scope differs from the document.

For CI and other automation, set `PAI_EDH_USER` and `PAI_EDH_TOKEN` instead. The CLI never stores or renews such a
token. Quote the token in shells, because it contains characters such as `$` and `&`.

<details>
<summary>The user scope document (<code>pai/edh/scopes/user.json</code>)</summary>

The token may call exactly these endpoints, the ones the CLI uses. A trailing `*` matches the rest of a path, such as
a token id. [Tokens: scope, lifetime and renewal](reference/security.md#tokens-scope-lifetime-and-renewal) explains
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

On a desktop with the PAI Toolchain's software, `pai edh login` asks only for your EDH user name and password. The
portal, cluster and pin come from `/etc/pai/config.json`, which the desktop install writes.

On a second computer, run the same login command as on the first. With access to the same Secrets Manager secret,
the CLI reuses your token and asks for no password. Without it, the CLI asks for your password and makes a new token
for that computer. This second-computer path has not run live.

## Where the token is kept

The CLI looks for a token in this order, and uses the first one that it finds:

1. `PAI_EDH_TOKEN` with `PAI_EDH_USER`, when both variables are set. The CLI never writes or renews this token.
2. AWS Secrets Manager, in the secret `physical-ai/edh/<cluster id>/<user>`, when your own AWS credentials work. A
   shared machine role does not count. Your computers share this secret.
3. The OS keychain: macOS Keychain, or the Secret Service on Linux (`secret-tool`). The token never appears in a
   process list.
4. An owner-only file, `~/.config/pai/edh/<cluster id>.json` with mode 0600, when no other store works.
   `PAI_EDH_STATE_DIR` moves it.

With AWS credentials, the CLI looks for the secret in the Region set in `edh.region`, else in `AWS_DEFAULT_REGION`,
else in `us-east-2` from the repository's `config.json`. That is why you set EDH's Region before you sign in.

To choose a store yourself, add `--store secretsmanager`, `--store keychain` or `--store file` to `pai edh login`.
Of these, only `--store file` has run live. Wherever the token is, the file also remembers your user, portal,
cluster and pin.

The EDH admin sign-in, the 8-hour token for `pai edh admin` commands, never goes to Secrets Manager. The CLI refuses
`--role operator` with `--store secretsmanager`.

<details>
<summary>AWS permissions for a token in Secrets Manager</summary>

Your own AWS identity needs this grant on your token secret. Secrets Manager appends six random characters to every
secret ARN, and `-??????` matches exactly those.

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "KeepOwnEdhToken",
    "Effect": "Allow",
    "Action": ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:CreateSecret",
               "secretsmanager:TagResource"],
    "Resource": "arn:aws:secretsmanager:<region>:<account id>:secret:physical-ai/edh/<cluster id>/<user>-??????"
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
    "Resource": "arn:aws:secretsmanager:<region>:<account id>:secret:physical-ai/edh/<cluster id>/*"
  }]
}
```

A new token secret uses the AWS managed key of Secrets Manager. If your policy requires a customer managed key, set
it before your first sign-in:

```bash
pai config set edh.tokenSecretKmsKeyId alias/<key alias>
```

Existing secrets keep their key. Each user then also needs this grant on the key, and the key policy must allow it:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Sid": "UseTokenSecretKey",
    "Effect": "Allow",
    "Action": ["kms:GenerateDataKey", "kms:Decrypt"],
    "Resource": "arn:aws:kms:<region>:<account id>:key/<key id>",
    "Condition": {"StringEquals": {"kms:ViaService": "secretsmanager.<region>.amazonaws.com"}}
  }]
}
```

</details>

## Add a teammate

This creates an EDH account for an engineer and puts it into `pai-users`. Skip it while you work alone. On a cluster
with an existing Active Directory or OpenLDAP, the directory's owner creates the accounts instead. This procedure has
not run live.

The group `pai-users` must exist, and
[step 6 of the one-time setup](one-time-setup.md#6-create-the-user-group-and-the-desktop-project-in-edh) creates it.
Without the group, the command creates the account alone and warns `could not add <user> to group pai-users`.

1. Sign in with your EDH admin sign-in. It lasts 8 hours and is not renewable.

   ```bash
   pai edh login --user <admin user> --role operator
   ```

2. Create the account:

   ```bash
   pai edh admin user add <user> --email <email>
   ```

   It creates the account with a random 20-character password, adds it to `pai-users` and shows the password once.
   It also prints next steps, which contain no secret.

3. Give the password to your teammate over a channel that you trust for credentials, apart from the next steps.
   Point them to [Sign in for the first time](#sign-in-for-the-first-time) and [Get a GPU desktop](gpu-desktop.md).
   The printed next steps suggest `pai edh desktop create --name isaac01 --wait` and
   `pai edh desktop connect isaac01`, which have not run live.

4. Sign out of the admin sign-in when you are done:

   ```bash
   pai edh logout --role operator
   ```

## Add many teammates at once

With the EDH admin sign-in from the previous section, you can create many accounts from one CSV file. This has not
run live.

1. Write the list into a file, for example `team.csv`:

   ```text
   user,email,first_name,last_name,sudo,groups
   alice,alice@example.com,Alice,Example,no,pai-users
   bob,bob@example.com,Bob,Example,no,pai-users;pai-viewers
   ```

   Only `user` and `email` are required. `sudo` is `yes` or `no`, for EDH admin rights. An empty `groups` means
   `pai-users`.

2. Create the accounts. The CLI checks the whole file first. If any line has a problem, it lists every problem and
   creates nothing.

   ```bash
   pai edh admin user add --from-csv team.csv --password-file ~/team-passwords.csv
   ```

   Users that already exist are skipped, so you can run the same file again after a fix.

3. Hand each line of `~/team-passwords.csv` to its user, then delete the file. `--password-file` writes the new
   passwords into this new owner-only file, outside the repository. Scripts and `--json` need it, because the CLI
   shows passwords only on a terminal.

## Renew tokens and reset passwords

The CLI renews your token by itself while you use it. For everything else there are four commands, none of which
has run live:

- `pai edh token renew` renews your token now.
- `pai edh token list` shows your active tokens. A `*` marks the one this computer uses.
- `pai edh login --force` replaces your token and revokes the old one.
- `pai edh admin user reset-password <user>` gives a teammate a new random password.

A password reset does not revoke tokens, so add `--revoke-tokens` after a suspected compromise. `--password-file`
works here as in `add`.

EDH allows five active tokens per user by default. At that limit, revoke unused ones on the My API Tokens page.

## Remove a teammate

This removes an engineer's EDH account, desktops and access. It has not run live.

1. With your EDH admin sign-in, remove the account. The command shows its plan and asks you to confirm. In scripts,
   add `--yes`.

   ```bash
   pai edh admin user remove <user>
   ```

   In this order, it revokes all of the user's EDH API tokens, deletes the directory account, and deletes the
   user's token secret in Secrets Manager unless you add `--keep-secrets`. EDH moves the home directory to a backup
   folder.

   On an existing Active Directory or OpenLDAP, EDH refuses to delete the account. The command still revokes the
   tokens, and you delete the account in the directory.

2. Delete the user's desktops in the portal, under Admin > Virtual Desktops, because their disks cost money.

3. If you use a Batch user list, remove the user from `batch_allowed_users` in `edh-on-aws/infra`, because a later
   account with the same name would inherit the access. Section OP-C5 of the setup runbook covers this list. The
   runbook is the file that step 4 of the one-time setup writes to `edh-on-aws/infra/build/`.

4. Remove the user's AWS access, if they had any.

## Sign out of a computer

On a computer that you stop using, sign out. This revokes the token and deletes it. It has not run live.

```bash
pai edh logout
```

When EDH is unreachable, `--local-only` deletes the token without revoking it, so the token stays valid until it
expires. For a lost laptop, revoke its token on the My API Tokens page.

## If sign-in fails

- `does not match edh.tlsPinSha256` (exit 7): get the current pin with your AWS credentials and
  `pai edh admin tls-pin --from-acm <certificate ARN>`, then sign in again with `--tls-pin <sha256>`.
- `connection to ... failed`, or a timeout (exit 7): connect your VPN, and check that your network is on EDH's
  client allow-list, the prefix list `<cluster id>-Clients-IP_V4`.
- `EDH did not accept the user name or password` (exit 3): try the same password in the portal, and check that your
  user is in `pai-users`.
- `the portal did not answer the password exchange` (exit 5): use the portal's base URL, `https://<portal host>`,
  or sign in with `--token-stdin`.
- `the password prompt needs a terminal` (exit 2): run `pai edh login` in a terminal, or sign in with
  `--token-stdin`.

More in [Sign-in, certificate and network problems](troubleshooting.md#sign-in-certificate-and-network-problems).
