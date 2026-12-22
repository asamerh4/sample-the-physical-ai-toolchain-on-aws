# Security and identities

This page explains which identities the integration uses, what each of them may do, and how pai protects your
password, your tokens and its trust in the portal certificate.

## The identities you need

You work with four identities, and one person may hold all four:

- **Your EDH user**, for desktops, jobs and runs: an EDH account in the group `pai-users` (runbook step OP-C6).
- **Your EDH admin sign-in**, for `pai edh admin user` and `pai edh admin stack`: an EDH admin account, signed in
  with `pai edh login --user <admin user> --role operator`.
- **Your AWS admin identity**, for the Terraform folders, the image builds and the image lock: your usual AWS sign-in
  with admin rights.
- **Your install identity**, for `pai edh desktop install`: a separate, narrow AWS identity with the install
  permission, the policy `pai-<environment>-edh-<cluster_id>-desktop-user` (runbook step OP-A1).

Keep the install identity apart from your AWS admin identity. The install permission denies every change to the
install scripts, so on the identity that applies `edh-on-aws/infra` it would block the next apply that updates them.
It also cannot take away rights granted elsewhere, so give it to an identity without broad Systems Manager or EC2
rights.

Jobs need only your EDH sign-in. Logs, outputs, result lines and `pai edh doctor --aws` need AWS credentials
([what works with which identity](../training-jobs.md#what-works-with-which-identity)).

### Where your credentials live

- **Your EDH password** is kept nowhere. pai reads it at a hidden prompt and sends it once over verified TLS. Its
  lifetime follows your directory's policy.
- **Your EDH API token** (`edh_...`) goes to Secrets Manager when you have AWS credentials, else to the OS keychain,
  else to a file that only you can read. It lasts 30 days, and pai renews it while you use pai.
- **A CI token** lives in your CI secret store as `PAI_EDH_TOKEN` and `PAI_EDH_USER`, and pai never writes it. You
  set its lifetime when you create it on the portal page My API Tokens, and it is never renewed.
- **The EDH admin token** has its own keychain entry or its own file that only you can read, never Secrets Manager.
  It lasts 8 hours and cannot be renewed.

## What sign-in sends

`pai edh login` sends your password once, and only over verified TLS:

1. With AWS credentials, it first checks that EDH records this portal URL for the cluster. If not, it stops before
   anything is sent (exit 2).
2. It reads your password at a hidden prompt, never from a flag or an environment variable.
3. One call, `POST /api/user/tokens/authenticate`, trades the password for a scoped token with an explicit lifetime.
   There is no portal session and no cookie.
4. It stores the token, revokes your previous CLI token, and prints only a hint (`edh_AbCd...xyz`) and the expiry.

With `--token-stdin`, you pass a token instead, such as one from the portal page My API Tokens. With
`--role operator`, pai revokes the new token at once if its user is not an EDH admin.

Sharing a desktop asks for your password once. EDH 26.11.0 does not accept sharing changes from an API token, so pai
uses a one-time portal session for them. Desktop sharing has not run live.

## Tokens: scope, lifetime and renewal

The token's scope lists the exact API paths that pai uses. The token cannot create tokens, reach EDH's admin API or
run commands. [Sign in with a token](../onboarding.md#sign-in-with-a-token-instead-of-a-password) shows the scope,
and `pai edh doctor` checks it.

pai never prints or logs a token, and never writes it to `config.json`. EDH takes the owner of every desktop and job
from the token.

A user token lasts 30 days. pai renews it while you use it, once less than 72 hours or three quarters of EDH's
renewal length remain, whichever is shorter. Each renewal sets the expiry to now plus EDH's default token lifetime,
24 hours unless an admin changed it. After the first 30 days, a weekend without pai therefore means signing in
again.

The admin token lasts 8 hours and cannot be renewed. It may manage users, groups, passwords, API tokens, stacks and
VDI profiles, and nothing else. pai refuses `--store secretsmanager` for it.

`pai edh admin user remove` revokes a user's tokens before it deletes the account. A password reset revokes nothing,
so add `--revoke-tokens` after a suspected compromise.

Renewal, `pai edh logout` and the `pai edh token` commands have not run live.
[Where the token is kept](../onboarding.md#where-the-token-is-kept) has the store order and the Secrets Manager
policies.

## Certificate trust and pins

pai verifies TLS (1.2 or later) before it sends a single byte, and there is no switch to turn verification off.
Choose one of three trust modes:

- **System trust store**, the recommended mode, when a public CA, or a company CA that your computer already trusts,
  issued the portal certificate. There is nothing to set.
- **CA bundle**, when a private CA that your computer does not trust issued it. Set `edh.caBundle`.
- **Certificate pin**, while the portal still uses EDH's default self-signed certificate. Pass
  `pai edh login --tls-pin <sha256>`, or set `edh.tlsPinSha256`.

A pin matches exactly one certificate. Read it out of band from AWS Certificate Manager (ACM), never from the
connection: on a mismatch, pai sends nothing and shows no fingerprint. The `cli_settings` output of `edh-on-aws/infra`
prints this command for your portal:

```bash
pai edh admin tls-pin --from-acm <certificate ARN>
```

That command has not run live. `pai edh doctor` warns 30 days before the certificate expires, and a new certificate
needs a new pin everywhere ([tokens, passwords and certificates](operations.md#tokens-passwords-and-certificates)). A
trusted certificate (runbook step OP-C1) needs no pin.

The DCV gateway has its own certificate, which the portal pin does not cover. `pai edh desktop connect` uses
`--cert-policy ask-user` by default, so the DCV client asks before it accepts an untrusted certificate. Give the
gateway a trusted certificate and use `--cert-policy strict`. `pai edh desktop connect` has not run live.

## The guardrail

EDH's controller role, the AWS role that EDH uses to start desktops and submit jobs, may stop, terminate and change
instances and cancel capacity reservations across the whole account. The guardrail keeps it off the PAI Toolchain's
resources. It is a deny-only policy keyed on the tag `pai:protected=true`, so it never widens an EDH role.

The guardrail goes on EDH's controller role (runbook step OP-I1, required). It is recommended on EDH's other roles
with account-wide EC2 or capacity rights. Add more roles in `guardrail_extra_role_names`, such as the role of EDH's
Spot interruption capture function.

A role that carries the guardrail cannot stop, terminate, change, delete or re-tag `pai:protected` resources, images
and snapshots included. It cannot launch into the PAI Toolchain's subnets, run commands on `pai:protected` instances
or touch the `pai:protected` tag key. It cannot change the Auto Scaling groups of the PAI Toolchain's EKS node groups
either.

Reserved desktops are the one exception. The role may launch into a `pai:protected` reservation when that also
carries `pai:capacity-use=edh-desktops`, but it can never cancel, change or re-tag one.

`pai edh doctor --aws` simulates the denies, with a control case that must stay allowed. The PAI Toolchain hands its
subnets to the Foundation only after the guardrail is attached.

The PAI Toolchain never edits an attached revision. A change creates a new revision, which you attach next to the old
one (runbook step OP-I1 again). After it verifies, `terraform apply -var detach_superseded=true` in
`edh-on-aws/operator` removes the old one ([policy revision swaps](../../operator/README.md#swap-a-policy-revision)).

## What the desktop software may do

The install scripts run as root, so they never install a GPU driver, change the kernel or reboot. Root runs no
downloaded code: downloads and builds run as a separate account without sudo. The scripts keep nothing in home
folders or `/apps` (the owner's GNOME settings are the one exception), open no listener, take no secret and use only pinned artifacts
([every rule](../../desktop/README.md#what-the-documents-never-do)).

The desktop owner has full control of their desktop, by design. The install hands the current Isaac Sim and Isaac Lab
trees to the owner, because Kit and Isaac Lab keep data and settings in them. Later installs run code from those
trees, so the owner can influence root on that desktop. Treat each desktop owner as the admin of that desktop. Desktop
images keep root-owned trees, because they are made for other people.

pai sends the scripts with your own AWS identity, so AWS CloudTrail shows who sent each command. It refuses EC2
instance-role credentials (exit 3), because every desktop shares that role.

The install permission allows `ssm:SendCommand` with exactly the PAI Toolchain's scripts, on this cluster's desktops
(`edh:ClusterId`, `edh:NodeType=dcv_node`). It denies other scripts, shell sessions on cluster nodes, EDH tag changes
and changes to the scripts themselves. The identity that carries it follows four rules:

- no other `ssm:SendCommand` grant;
- no broad Systems Manager or EC2 rights;
- no role that trusts `sts:TagSession` from other principals;
- never the identity that applies `edh-on-aws/infra`.

The install permission can read the parameters and output of every Run Command in the account and Region. If a
workload passes secrets through Run Command, set `allow_run_command_reads = false` in `desktop_user_policy_options`.

Owner scope limits each user to their own desktops instead of the whole cluster. It needs
`desktop_owner_principal_tag` and an IAM Identity Center attribute (runbook step OP-A4). Map that attribute from an
admin-managed value, never from a profile field that users can edit. Owner scope has not run live.

EDH's desktop role, the machine role that every desktop shares, gets read access only (runbook step OP-I3), never
`ssm:SendCommand`. IAM cannot limit a desktop role to its own instance.

The refusals in this section have not run live.

## What jobs may do

A job runs with the rights of its EDH Catalog job, not with yours. Your EDH sign-in only picks the job.

pai submits each AWS Batch job by an active job-definition revision, with a timeout and no owner field, and refuses
settings that look like secrets. The submit policy (runbook step OP-I2) allows only the PAI Toolchain's tagged queues
and job definitions. It grants no `iam:PassRole` and no changes to queues or job definitions.

Each EDH Catalog job's job role writes only its own outputs (`edh-runs/<entry>/`) and run records, and reads what its
inputs declare. It never passes roles, deletes objects or uses Amazon ECR. The run-records bucket refuses requests
without TLS, and record writes by anything but the job roles.

Code in a job can still reach the compute environment's instance role. The job roles set what correctly written
catalog code uses. They do not limit what other code in the job can reach.

The run recorder (`pai-run`, a small layer in each catalog image whose job uses it) writes only below its own run's
prefixes. It never reads a secret, and it redacts the job's output. Its
[security notes](../../catalog/job-layer/README.md#security) have the details.

Never put secrets in settings, prompts or `catalog_adoption_values`, because your team can read all of them. Map a
secret with `catalog_secrets` instead. The job then gets only its ARN and reads the value at run time with its own
role.

On a cluster shared with users outside the PAI Toolchain, limit who may submit with the Batch user list (runbook step
OP-C5). That list, and the refusal of users outside it, have not run live.

## The EKS connection's limits

`edh-on-aws/eks` adds only objects owned by the PAI Toolchain:

- an access entry for EDH's controller role in the group `pai-edh-submitters`, with no access policy;
- the namespace `edh-jobs`, where EDH may only create, get, list and delete Jobs and list Pods;
- a quota and limits, with the kill switch `quota = { gpus = 0 }`;
- a network policy with no ingress, and egress only to DNS, the Pod Identity agent and TCP 443 (public addresses,
  plus any `egress_allow_cidrs`);
- one job role that reads the configured S3 prefixes, and writes only under `<outputs bucket>/edh-runs/<profile>/`
  and to its own run records;
- admission policies that complete EDH's Job from a job profile and refuse every other Job.

The cluster needs Kubernetes 1.36 or later and its private API endpoint on. When its public endpoint is open to every
address, the `edh-on-aws/eks` plan stops and `pai edh doctor --aws` fails. The egress limits need network-policy
enforcement in the VPC CNI, and a plan check warns without it. The namespace can never be `default`, `kube-*` or
`osmo*`.

Three limits are accepted:

- All EDH users of the namespace share one job role and can run any code of an allowed image under it.
- EDH logs every job's environment values, so they must never be secrets.
- You read the namespace only through `viewer_principal_arns`, which takes IAM roles only.

## Other safeguards

- Initial passwords are random: 20 characters from four character classes. pai delivers them once and keeps no copy.
- Every line that pai prints passes a redaction filter, and `pai edh doctor --json` holds no secrets.
- On a desktop, pai trusts `/etc/pai/config.json` only when root owns it and its folder, and nobody else can write
  them.
- Share an EDH cluster only among teams who trust each other, because its file systems and projects are shared.
- Never commit the setup runbook files. They hold no secrets, but they do hold account-specific ids
  ([how the runbook works](setup-steps.md#how-the-runbook-works)).
