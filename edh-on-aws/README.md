# EDH integration for the Physical AI Toolchain (Preview, work in progress)

> **Status: work in progress.** This component is being built on the `feature/edh-integration` branch. Nothing here is
> ready for use yet. The [validation status](#validation-status) table records what has been tested.

`edh-on-aws` is an **optional** component that lets teams who use this toolchain work on an existing
[Engineering Development Hub](https://github.com/awslabs/engineering-development-hub) (EDH) cluster in the same AWS
account and Region. EDH is an open-source engineering portal that runs in your own account: remote GPU desktops
(Amazon DCV), directory logins, job scheduling, shared storage and budgets.

With this component:

- **Every engineer gets a private GPU desktop** with Isaac Sim, created with one command (`pai edh desktop create`)
  and reached through EDH's gateway over HTTPS. No shared login, no public IP address on the desktop.
- **Training can be submitted through EDH** (a Batch front door) by teammates without their own AWS access; every
  job carries its owner's name. Engineers with AWS access keep launching training as they do today.
- **No EDH code changes.** PAI never writes resources that EDH owns: it renders a list of the changes it needs on
  EDH's side, the EDH operator applies them with their own credentials, PAI checks every step, and only then deploys
  its own resources.

## How it fits together

| Part | What it does | Who applies it |
|---|---|---|
| `edh-on-aws/infra/` (Terraform) | Reads the EDH cluster's settings (read-only), creates PAI-owned resources only: PAI subnets in the network range the operator added, the guardrail and Batch access policies (left unattached for the operator), optional capacity reservations for reserved desktops, the Batch front-door queue and job definitions, budgets and alarms. Renders the operator handoff bundle. | PAI administrator |
| Operator handoff bundle | A runbook plus a JSON list of numbered steps: network range, desktop software stack and profile, attaching the guardrail to EDH's roles, client network entries. | EDH operator |
| `pai edh` commands | `doctor` (read-only checks of every prerequisite and bundle step), `desktop create/start/stop/list/schedule/resize`, the training front door, and `admin bundle render/verify`. | Engineers, PAI administrator |
| Guardrail | An IAM deny, keyed on the `pai:protected` tag, that stops EDH's account-wide roles from stopping, changing or deleting PAI resources. PAI deploys nothing into EDH's network until it is attached. | EDH operator attaches it; PAI verifies it |

## GPU desktop availability

A stopped GPU instance gives its capacity back, so at peak demand it may not start again. Each desktop therefore
chooses how firmly it holds its GPU:

| Option | Behaviour | Cost | Start at peak |
|---|---|---|---|
| **Workday hold** (default) | Runs through the team's working window and is not idle-stopped inside it; stops at night and on weekends | The hourly GPU price for the hours of the window | Only the morning start can fail |
| On-demand | Starts only when asked and stops when idle | Only the hours used | Every start can fail |
| Reserved | Launches into a targeted, `pai:protected`-tagged On-Demand Capacity Reservation | The reservation is billed around the clock, used or not | Always starts |

If a start is refused for lack of capacity, `pai edh desktop start` offers to switch the stopped desktop to the next
GPU type the profile allows and tries once more. It never moves a desktop to another Availability Zone.

## Requirements

- EDH **26.11.0 or later**, installed in the same AWS account and Region, with DCV high-scale enabled, a cluster used
  only by teams who trust each other, and a named EDH operator.
- A trusted TLS certificate on the EDH endpoint is recommended; the CLI always verifies TLS (pass a CA bundle for a
  private certificate).
- IAM Identity Center is optional. Without it, desktops have no per-user AWS identity, and training goes through the
  EDH front door or is launched from a workstation with the user's own credentials.

## Not in this component (yet)

- An EKS front door through EDH.
- Shared, reservation-backed desktop pools.
- EDH clusters shared with untrusted teams.

## Validation status

| Item | Status |
|---|---|
| Static checks (`terraform fmt`/`validate`, unit tests, ownership-boundary test) | Not run yet |
| Isaac Sim on an EDH desktop (private session, runs without admin rights, idle stop, the three availability options, capacity fallback) | Not run yet |
| Training through the EDH front door (test jobs complete, owner tag, outsiders refused) | Not run yet |
