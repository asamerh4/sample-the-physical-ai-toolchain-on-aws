# Security and identities (reference)

Status (2026-12-21): [partly tested live](../../README.md#validation-status).

What you get: the identities you need, what each one may do, and how pai protects your password, tokens and
certificate trust. It takes about 10 minutes to read (an estimate).

## The identities you need

| Identity | What it is for | How you get it |
|---|---|---|
| Your EDH user | Desktops, jobs and runs | An EDH account in the group `pai-users` (runbook step OP-C6) |
| Your EDH admin sign-in | `pai edh admin user` and `pai edh admin stack` | `pai edh login --user <admin> --role operator` with an EDH admin account |
| Your AWS admin identity | The Terraform folders, image builds and the image lock | Your usual AWS sign-in with admin rights |
| Your install identity | `pai edh desktop install` | A separate, narrow AWS identity with the install permission, PAI's desktop user policy (runbook step OP-A1) |

One person may hold all four. **Keep the install identity apart from your AWS admin identity.** The install
permission denies every change to PAI's install scripts. On the identity that applies `edh-on-aws/infra`, it would
block the next apply that updates them. It also cannot take away rights granted elsewhere, so give it to an identity
without broad Systems Manager or EC2 rights.

Jobs need only your EDH sign-in. Logs, outputs, result lines and `pai edh doctor --aws` need AWS credentials
([what works with which identity](../training-jobs.md#what-works-with-which-identity)).

| Credential | Where it lives | Lifetime |
|---|---|---|
| EDH password | Nowhere: a hidden prompt, sent once over verified TLS | Your directory's policy |
| EDH API token (`edh_...`) | Secrets Manager (with your own AWS credentials), else the OS keychain, else an owner-only file | 30 days, renewed while you use pai |
| CI token | `PAI_EDH_TOKEN` and `PAI_EDH_USER` in your CI secret store; pai never writes it | Set when you create it on the portal page My API Tokens; never renewed |
| EDH admin token | Its own keychain entry or owner-only file, never Secrets Manager | 8 hours, not renewable |

## What sign-in sends

`pai edh login` (tested live) sends your password once, and only over verified TLS:

1. With AWS credentials, it checks that EDH records this portal URL for the cluster. If not, it stops before
   anything is sent (exit 2).
2. It reads your password at a hidden prompt, never from a flag or an environment variable.
3. One call, `POST /api/user/tokens/authenticate`, trades it for a scoped token with an explicit lifetime. There is
   no portal session and no cookie.
4. It stores the token, revokes your previous CLI token, and prints only a hint (`edh_AbCd...xyz`) and the expiry.

With `--token-stdin` (tested live, with a token read from a file), you pass a token instead, such as one from the
portal page My API Tokens. With `--role operator`, pai revokes the new token at once if its user is not an EDH
admin. Sharing a desktop (not tested live) asks for your password once. EDH 26.11.0 does not accept sharing changes
from an API token, so pai uses a one-time portal session.

## Tokens: scope, lifetime and renewal

- The scope lists the exact API paths that pai uses. The token cannot create tokens, reach EDH's admin API or run
  commands. [Sign in with a token](../onboarding.md#sign-in-with-a-token-instead-of-a-password) shows the scope, and
  `pai edh doctor` checks it.
- pai never prints or logs a token, and never writes it to `config.json`. EDH takes the owner of every desktop and
  job from the token.
- A user token lasts 30 days. pai renews it while you use it, once less than 72 hours or three quarters of EDH's
  renewal length remain, whichever is shorter.
- Each renewal sets the expiry to now plus EDH's default token lifetime, 24 hours unless an admin changed it. After
  the first 30 days, a weekend without pai means signing in again.
- The admin token lasts 8 hours and is not renewable. It may manage users, groups, passwords, API tokens, stacks and
  VDI profiles, nothing else. pai refuses `--store secretsmanager` for it.
- `pai edh admin user remove` revokes a user's tokens before it deletes the account. A password reset revokes
  nothing: add `--revoke-tokens` after a suspected compromise.

Not tested live: renewal, `pai edh logout` and the `pai edh token` commands.
[Where the token is kept](../onboarding.md#where-the-token-is-kept) has the store order and the Secrets Manager
policies.

## Certificate trust and pins

pai verifies TLS (1.2 or later) before it sends a single byte. There is no switch to turn verification off. Choose
one trust mode:

| Mode | When | Setting |
|---|---|---|
| System trust store (recommended) | A public CA, or a company CA that your computer already trusts, issued the portal certificate | Nothing |
| CA bundle | A private CA that your computer does not trust issued it | `edh.caBundle` |
| Certificate pin | The portal still uses EDH's default self-signed certificate | `pai edh login --tls-pin <sha256>` or `edh.tlsPinSha256` |

A pin matches exactly one certificate. Read it out of band from AWS Certificate Manager (ACM), never from the
connection: on a mismatch, pai sends nothing and shows no fingerprint. The `cli_settings` output of
`edh-on-aws/infra` prints this command for your portal:

```bash
pai edh admin tls-pin --from-acm arn:aws:acm:<region>:111122223333:certificate/<id>   # not tested live
```

Sign-in over a pinned connection is tested live. `pai edh doctor` warns 30 days before the certificate expires. A
new certificate needs a new pin everywhere ([Keep it running](operations.md#tokens-passwords-and-certificates)). A
trusted certificate (runbook step OP-C1) needs no pin.

The DCV gateway has its own certificate, which the portal pin does not cover. `pai edh desktop connect` (not tested
live) uses `--cert-policy ask-user` by default: the DCV client asks before it accepts an untrusted certificate. Give
the gateway a trusted certificate and use `--cert-policy strict`.

## The guardrail

EDH's controller role is the AWS role that EDH uses to start desktops and submit jobs. It may stop, terminate and
change instances and cancel capacity reservations across the whole account. The guardrail is a deny-only policy keyed
on the tag `pai:protected=true`, so it never widens an EDH role.

- It goes on EDH's controller role (runbook step OP-I1, required). It is recommended on EDH's other roles with
  account-wide EC2 or capacity rights. Add more roles in `guardrail_extra_role_names`, such as the role of EDH's
  Spot interruption capture function. In the live test, it was on eight EDH roles.
- A role that carries it cannot stop, terminate, change, delete or re-tag `pai:protected` resources, images and
  snapshots included. It cannot launch into PAI's subnets, run commands on `pai:protected` instances, or touch the
  `pai:protected` tag key. It cannot change the Auto Scaling groups of PAI's EKS node groups either.
- It may launch into a `pai:protected` reservation only when that also carries `pai:capacity-use=edh-desktops`. It
  can never cancel, change or re-tag one.
- PAI never edits an attached revision. A change creates a new revision, which you attach next to the old one
  (runbook step OP-I1 again). After it verifies, `terraform apply -var detach_superseded=true` in
  `edh-on-aws/operator` removes the old one ([revision swaps](../../operator/README.md#policy-revision-swaps)).
- `pai edh doctor --aws` (tested live) simulates the denies, with a control case that must stay allowed. PAI hands
  its subnets to the Foundation only after the guardrail is attached.

## What the desktop software may do

The install scripts run as root, so they never install a GPU driver, change the kernel or reboot. Root runs no
downloaded code: downloads and builds run as a separate account without sudo. The scripts keep nothing in home
folders or `/apps`, open no listener, take no secret, and use only pinned artifacts
([every rule](../../desktop/README.md#what-the-documents-never-do)).

The desktop owner has full control of their desktop, by design. The install hands the current Isaac Sim and Isaac Lab
trees to the owner, because Kit and Isaac Lab keep data and settings in them. Later installs run code from those
trees, so the owner can influence root on that desktop. Treat each desktop owner as the admin of that desktop. Desktop
images keep root-owned trees, because they are made for other people.

pai sends the scripts with your own AWS identity, so AWS CloudTrail shows who sent each command. It refuses EC2
instance-role credentials (exit 3), because every desktop shares that role.

The install permission allows `ssm:SendCommand` with exactly PAI's scripts, on this cluster's desktops
(`edh:ClusterId`, `edh:NodeType=dcv_node`). It denies other scripts, shell sessions on cluster nodes, EDH tag changes
and changes to PAI's scripts. The identity that carries it follows four rules:

- no other `ssm:SendCommand` grant;
- no broad Systems Manager or EC2 rights;
- no role that trusts `sts:TagSession` from other principals;
- never the identity that applies `edh-on-aws/infra`.

Also keep in mind:

- The permission can read every Run Command's parameters and output in the account and Region. Set
  `allow_run_command_reads = false` in `desktop_user_policy_options` if a workload passes secrets through Run
  Command.
- Owner scope (not tested live) limits each user to their own desktops instead of the whole cluster. It needs
  `desktop_owner_principal_tag` and an IAM Identity Center attribute (runbook step OP-A4). Map that attribute from an
  admin-managed value, never from a profile field users can edit.
- EDH's desktop role, the machine role that every desktop shares, gets read access only (runbook step OP-I3), never
  `ssm:SendCommand`. IAM cannot limit a desktop role to its own instance.

Tested live: the install. Not recorded: which AWS identity ran it. Not tested live: the refusals.

## What jobs may do

A job runs with its catalog entry's rights, not with yours. Your EDH sign-in only picks the job.

- pai submits each AWS Batch job by an active job-definition revision, with a timeout and no owner field. It
  refuses settings that look like secrets.
- The submit policy (runbook step OP-I2) allows only PAI's tagged queues and job definitions. It grants no
  `iam:PassRole` and no queue or job-definition changes.
- Each entry's job role writes only its own outputs (`edh-runs/<entry>/`) and run records, and reads what its inputs
  declare. It never passes roles, deletes objects or uses Amazon ECR.
- Code in a job can still reach the compute environment's instance role. The job roles set what correctly written
  catalog code uses; they do not limit what other code in the job can reach.
- The run-records bucket refuses requests without TLS, and record writes by anything but the job roles.
- The run recorder (`pai-run`, a small layer in each catalog image whose entry uses it) writes only below its own
  run's prefixes. It never reads a secret, and it redacts the job's output.
- Never put secrets in settings, prompts or `catalog_adoption_values`: your team can read all of them. Map a secret
  with `catalog_secrets` instead. The job then gets only its ARN and reads the value at run time with its own role.
- On a cluster shared with non-PAI users, limit who may submit with the Batch user list (runbook step OP-C5, not
  tested live).

Tested live: EDH records the signed-in user as each run's owner. Not tested live: refusing outsiders. The run
recorder's [security notes](../../catalog/job-layer/README.md#security) have the details.

## The EKS connection's limits

Tested live once, on Kubernetes 1.37 with `gpu-check`. `edh-on-aws/eks` adds PAI-owned objects only:

- an access entry for EDH's controller role in the group `pai-edh-submitters`, with no access policy;
- the namespace `edh-jobs`, where EDH may only create, get, list and delete Jobs and list Pods;
- a quota and limits, with the kill switch `quota = { gpus = 0 }`;
- a network policy with no ingress, and egress only to DNS, the Pod Identity agent and TCP 443 (public addresses,
  plus any `egress_allow_cidrs`);
- one job role that reads the configured S3 prefixes, and writes only under `<outputs bucket>/edh-runs/<profile>/`
  and to its own run records;
- admission policies that complete EDH's Job from a job profile and refuse every other Job.

The cluster needs Kubernetes 1.36 or later and its private API endpoint on. When its public endpoint is open to
every address, the `edh-on-aws/eks` plan stops and `pai edh doctor --aws` fails. The egress limits need
network-policy enforcement in the VPC CNI, and a plan check warns without it. The namespace can never be `default`,
`kube-*` or `osmo*`.

Accepted limits:

- All EDH users of the namespace share one job role and can run any code of an allowed image under it.
- EDH logs every job's environment values, so they must never be secrets.
- You read the namespace only through `viewer_principal_arns`, which takes IAM roles only.

## Security notes

- Initial passwords are random: 20 characters from four character classes. pai delivers them once and keeps no
  copy.
- Every line pai prints passes a redaction filter, and `pai edh doctor --json` holds no secrets.
- On a desktop, pai trusts `/etc/pai/config.json` only when root owns it and its folder, and nobody else can write
  them.
- Share an EDH cluster only among teams who trust each other: its file systems and projects are shared.
- Never commit the runbook files: they hold account-specific ids
  ([how the runbook works](setup-steps.md#how-the-runbook-works)).

## Next

- [Sign in, and add or remove teammates](../onboarding.md)
- [The setup runbook, step by step](setup-steps.md)
- [How EDH and PAI work together](architecture.md)
