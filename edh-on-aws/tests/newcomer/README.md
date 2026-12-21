# Newcomer test: does the start path work on a fresh computer?

This test runs what a new ML developer does on a fresh computer to train through EDH with only an EDH sign-in, and
reports each step. It runs on a throwaway EC2 "laptop" (bare Ubuntu 24.04, no inbound access, reached only through
AWS Systems Manager) or directly on your own computer.

The steps, in order:

1. Check the tools: git, and Python 3.10 or later with `venv`.
2. Clone the repository and install the CLI: `pip install -e .`.
3. Sign in with a token created on the EDH portal (My API Tokens): `pai edh login --token-stdin`.
4. Check the setup: `pai edh whoami` and `pai edh doctor`.
5. List what you can run: `pai edh tree` and `pai edh catalog`.
6. Dry-run the first job: `pai edh run gpu-check --dry-run`.
7. Add your own catalog entry (the UR10 reach entry of [catalog-onboarding.md](../../docs/catalog-onboarding.md)),
   validate and compile it, and dry-run it.
8. With `--live`: run `gpu-check` for real and show its run record.

The CLI runs with AWS credentials switched off, as for an engineer with only an EDH sign-in.

## Run it on a throwaway laptop

You need Terraform and the AWS CLI on your computer, with AWS credentials that may create an EC2 instance, an IAM
role and a security group.

```bash
cp edh-on-aws/tests/newcomer/newcomer.env.example edh-on-aws/tests/newcomer/newcomer.env.local   # fill it in once
edh-on-aws/tests/newcomer/run.sh          # about 5 minutes
edh-on-aws/tests/newcomer/run.sh --live   # also runs gpu-check for real: about 20 minutes, about $1 of GPU time
```

`run.sh` creates the laptop, runs the journey on it as an ordinary user, prints one line per step, and removes the
laptop. `--keep` keeps it, and prints how to remove it. The exit code is 0 when the journey passed.

`newcomer.env.local` (git-ignored) holds what a newcomer is given: the portal, the cluster id, the user name, the
certificate pin, the desktop project, and the repository and branch. It also names a private subnet with outbound
internet access and the Secrets Manager secret with the test user's token. The laptop's role can read only that one
secret.

## Run it on your own computer

```bash
PAI_REPO_URL=<repository URL> PAI_REF=<branch> EDH_ENDPOINT=https://<portal> EDH_CLUSTER_ID=<cluster id> \
  EDH_USER=<user> EDH_TLS_PIN=<sha256> EDH_TOKEN_FILE=<file with your token> \
  bash edh-on-aws/tests/newcomer/journey.sh
```

The token file is read once and removed. The journey works in `~/pai-newcomer` (set `WORK` to change it), and keeps
each step's full output in `~/pai-newcomer/logs/`.

## A passing run

```text
JOURNEY tools ok 1s
JOURNEY clone ok 1s
JOURNEY install ok 31s
JOURNEY login ok 1s
JOURNEY whoami ok 1s
JOURNEY project ok 0s
JOURNEY doctor ok 3s
JOURNEY tree ok 1s
JOURNEY catalog ok 2s
JOURNEY dry-run ok 1s
JOURNEY team-entry ok 1s
JOURNEY team-dry-run ok 1s
JOURNEY live-run skipped 0s set LIVE=1 to submit gpu-check for real
JOURNEY result ok
```

A failed step prints the last lines of its output, and for `pai edh doctor` every failing check with its fix.
