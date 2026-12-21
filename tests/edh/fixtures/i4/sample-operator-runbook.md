# One-time setup of EDH cluster edh-test1 for PAI physical-ai-dev

Revision **1**, digest `sha256:a5f2b9f220e976c403493225b00c7e51f2d0a5343abe82bbcf56e180a0429ab6` (format `pai-edh-operator-bundle/1`).

| | |
|---|---|
| PAI deployment | `physical-ai-dev` (project `physical-ai`, environment `dev`) |
| AWS account and Region | `111122223333`, `us-east-1` |
| EDH cluster | `edh-test1`, version `26.11.0` |
| EDH VPC | `vpc-0e0e001` (created by the EDH installer) |
| Topology | `edh_vpc` |
| PAI secondary CIDR | `10.30.0.0/16` |
| Guardrail policy | `arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c` |

PAI's Terraform never changes anything that EDH owns. This runbook lists every change PAI needs on the EDH side, in
order, with the exact commands, how to check each one and how to undo it. Whoever installs EDH and PAI in this account
applies it once, with admin rights: the steps owned by the EDH administrator need admin rights on the EDH cluster or
on its AWS resources, the steps owned by the PAI administrator run PAI's own Terraform. There is no ongoing operator
role: after the setup, users create and run their desktops themselves with `pai edh`, on EDH's default Ubuntu 24.04
stack; PAI desktop images and stacks are optional. The file holds no secrets, but it does hold account-specific ids:
keep it out of version control.

Status of this revision: 14 required, 8 optional and 0 pending steps. A
*pending* step waits for inputs that a later revision fills in; an optional step may stay undone.

## How to apply

**AWS resource steps** (OP-N1, OP-N8, OP-I1, OP-I2) go either through the Terraform root `edh-on-aws/operator`, which
needs only the file `physical-ai-dev-edh-test1.operator.tfvars.json` from this bundle:

```bash
# in a checkout of the PAI repository, with AWS credentials that may change EDH's VPC and roles
cp physical-ai-dev-edh-test1.operator.tfvars.json edh-on-aws/operator/bundle.auto.tfvars.json
terraform -chdir=edh-on-aws/operator init
terraform -chdir=edh-on-aws/operator apply
```

or through the AWS CLI commands of each step. Use one way per step, not both.

**EDH configuration steps** (OP-C*) use the EDH admin portal, or `pai edh` commands run with an EDH administrator's
own short-lived token (`pai edh login --user <admin user> --role operator`).

**Account steps** (OP-A*) are for the account administrator.

**Check the setup:** `pai edh admin bundle verify --aws <bundle json>` names every AWS step that is still missing
(read only). A later PAI or EDH upgrade renders a new revision; apply only the steps it changes.

## Steps

### OP-N1: Associate the PAI secondary CIDR 10.30.0.0/16 with the EDH VPC

**Required.** Owner: EDH administrator.

PAI's private subnets are carved from this CIDR. Associated after the EDH install, it is in no EDH trusted-VPC prefix list, so EDH's security groups do not trust PAI hosts.

```bash
aws ec2 associate-vpc-cidr-block --region us-east-1 --vpc-id vpc-0e0e001 --cidr-block 10.30.0.0/16
```

In `edh-on-aws/operator`: `aws_vpc_ipv4_cidr_block_association.pai[0]`.

- Associate the CIDR only after the EDH install has finished: an install trusts every CIDR that is associated at install time.
- AWS accepts a secondary block from the same RFC 1918 range as the VPC's primary CIDR, from 100.64.0.0/10 or from a publicly routable range, and never one that overlaps an existing route destination.
- Afterwards the PAI administrator applies edh-on-aws/infra again; PAI then creates its subnets and route tables (OP-N2, OP-N3).

Check:

```bash
aws ec2 describe-vpcs --region us-east-1 --vpc-ids vpc-0e0e001 --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='10.30.0.0/16'].CidrBlockState.State" --output text  # expect: associated
```

Undo:

```bash
aws ec2 disassociate-vpc-cidr-block --region us-east-1 --association-id "$(aws ec2 describe-vpcs --region us-east-1 --vpc-ids vpc-0e0e001 --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='10.30.0.0/16'].AssociationId" --output text)"  # only after OP-T3
```

### OP-N2: PAI creates its private subnets in the secondary CIDR (done by PAI's Terraform)

**Required.** Owner: PAI administrator. After OP-N1.

One PAI-owned subnet per Availability Zone that holds an EDH private subnet: no public IP addresses, tagged pai:protected=true and pai:network=physical-ai-dev, never an edh: tag key. Nothing of EDH's network is changed.

- us-east-1a (use1-az1): 10.30.0.0/20, Name=physical-ai-dev-private-1
- us-east-1b (use1-az2): 10.30.16.0/20, Name=physical-ai-dev-private-2
- us-east-1c (use1-az4): 10.30.32.0/20, Name=physical-ai-dev-private-3
- Created by the PAI administrator's `terraform -chdir=edh-on-aws/infra apply` after OP-N1. Foundation and components get them only after OP-I1.

Check:

```bash
aws ec2 describe-subnets --region us-east-1 --filters Name=vpc-id,Values=vpc-0e0e001 Name=tag:pai:network,Values=physical-ai-dev --query 'Subnets[].[AvailabilityZone,CidrBlock,SubnetId,MapPublicIpOnLaunch]' --output table
```

Undo:

```bash
terraform -chdir=edh-on-aws/infra destroy  # PAI administrator, see OP-T3
```

### OP-N3: PAI route tables send 0.0.0.0/0 to EDH's NAT gateway (done by PAI's Terraform)

**Required.** Owner: PAI administrator. After OP-N2.

Each PAI subnet gets its own PAI route table whose only default route is the NAT gateway that EDH's private route table of the same zone uses. There is no route to an internet gateway, and EDH's route tables are not changed.

- us-east-1a: 0.0.0.0/0 -> nat-0f00001
- us-east-1b: 0.0.0.0/0 -> nat-0f00001
- us-east-1c: 0.0.0.0/0 -> nat-0f00001

Check:

```bash
aws ec2 describe-route-tables --region us-east-1 --filters Name=vpc-id,Values=vpc-0e0e001 Name=tag:pai:network,Values=physical-ai-dev --query 'RouteTables[].[RouteTableId,Routes[?DestinationCidrBlock==`0.0.0.0/0`].NatGatewayId|[0]]' --output table
```

Undo:

```bash
terraform -chdir=edh-on-aws/infra destroy  # PAI administrator, see OP-T3
```

### OP-N4: Give the PAI route tables an S3 gateway endpoint (recommended)

**Recommended.** Owner: EDH administrator. After OP-N3.

Training data and container image layers then reach Amazon S3 without NAT gateway data charges.

```bash
aws ec2 create-vpc-endpoint --region us-east-1 --vpc-id vpc-0e0e001 --vpc-endpoint-type Gateway --service-name com.amazonaws.us-east-1.s3 --route-table-ids rtb-0f10001 rtb-0f10002 rtb-0f10003 --tag-specifications 'ResourceType=vpc-endpoint,Tags=[{Key=Name,Value=physical-ai-dev-s3},{Key=Project,Value=physical-ai}]'
```

- The endpoint's routes live in PAI's route tables, which have no in-line routes, so PAI applies keep them. Default (full access) endpoint policy.

Check:

```bash
aws ec2 describe-vpc-endpoints --region us-east-1 --filters Name=vpc-id,Values=vpc-0e0e001 Name=service-name,Values=com.amazonaws.us-east-1.s3 --query 'VpcEndpoints[].[VpcEndpointId,RouteTableIds]' --output json
```

Undo:

```bash
aws ec2 delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids <vpce-id created in this step>
```

### OP-N8: Allow PAI machine clients in EDH's client prefix list

**Required.** Owner: EDH administrator.

EDH's internet-facing portal and DCV gateway accept only the CIDRs in edh-test1-Clients-IP_V4.

```bash
aws ec2 modify-managed-prefix-list --region us-east-1 --prefix-list-id pl-0b00001 --current-version "$(aws ec2 describe-managed-prefix-lists --region us-east-1 --prefix-list-ids pl-0b00001 --query 'PrefixLists[0].Version' --output text)" --add-entries 'Cidr=203.0.113.0/24,Description=Build runners'
```

In `edh-on-aws/operator`: `aws_ec2_managed_prefix_list_entry.clients`.

- Never add 0.0.0.0/0. The list has a fixed maximum number of entries; check that the new entries fit.

Check:

```bash
aws ec2 get-managed-prefix-list-entries --region us-east-1 --prefix-list-id pl-0b00001 --output table
```

Undo:

```bash
aws ec2 modify-managed-prefix-list --region us-east-1 --prefix-list-id pl-0b00001 --current-version "$(aws ec2 describe-managed-prefix-lists --region us-east-1 --prefix-list-ids pl-0b00001 --query 'PrefixLists[0].Version' --output text)" --remove-entries Cidr=203.0.113.0/24
```

### OP-N9: Keep every PAI CIDR out of every EDH trusted-VPC prefix list

**Required.** Owner: EDH administrator.

EDH's security groups trust all traffic from the CIDRs in <cluster_id>-VPC-IP_V4. An EDH install puts every CIDR associated at install time into its list, PAI's included, so a new install into this VPC must be fixed at once.

```bash
aws ec2 get-managed-prefix-list-entries --region us-east-1 --prefix-list-id pl-0a00001  # edh-test1-VPC-IP_V4
aws ec2 modify-managed-prefix-list --region us-east-1 --prefix-list-id <list-id> --current-version <version> --remove-entries Cidr=<entry that overlaps a PAI CIDR>  # only when an entry overlaps 10.30.0.0/16
```

- Action is needed only when the check reports an overlap; the entry belongs to EDH's stack, so use the CLI.

Undo:

- Re-add an entry only after PAI has been removed from the account.

### OP-N10: Exclude EDH's internet-facing public subnets from VPC Block Public Access, where it blocks ingress

**Required.** Owner: EDH administrator.

When VPC Block Public Access blocks ingress in this account and Region, EDH's portal load balancer and DCV gateway are unreachable from the internet until their public subnets are excluded. Exclude only these subnets, never the VPC. Users on a private network (VPN, Direct Connect or Session Manager port forwarding) need no exclusion.

```bash
aws ec2 describe-vpc-block-public-access-options --region us-east-1 --query 'VpcBlockPublicAccessOptions.[InternetGatewayBlockMode,ExclusionsAllowed]' --output text  # off: nothing to do
aws ec2 create-vpc-block-public-access-exclusion --region us-east-1 --subnet-id subnet-0d00001 --internet-gateway-exclusion-mode allow-bidirectional --tag-specifications 'ResourceType=vpc-block-public-access-exclusion,Tags=[{Key=Project,Value=physical-ai},{Key=Purpose,Value=EDH-endpoints}]'
```

- PAI subnets are private and never need an exclusion.
- allow-bidirectional is for the subnets of internet-facing load balancers. In block-bidirectional mode, outbound traffic through a NAT gateway also needs allow-egress on the NAT gateway's subnet (aws ec2 describe-nat-gateways --nat-gateway-ids <nat-id> --query 'NatGateways[0].SubnetId').

Check:

```bash
aws ec2 describe-vpc-block-public-access-exclusions --region us-east-1 --max-results 100 --query 'VpcBlockPublicAccessExclusions[].[ExclusionId,ResourceArn,InternetGatewayExclusionMode,State]' --output table
```

Undo:

```bash
aws ec2 delete-vpc-block-public-access-exclusion --region us-east-1 --exclusion-id <exclusion-id>  # per exclusion created in this step
```

### OP-I1: Attach the PAI guardrail pai-edh-guardrail-physical-ai-dev-788bf96c to EDH's controller role

**Required.** Owner: EDH administrator.

EDH's controller role can stop, terminate and change instances, cancel capacity reservations and change Auto Scaling groups across the whole account. The guardrail is deny-only: with it, EDH's roles can no longer change, delete or re-tag PAI resources tagged pai:protected=true, and nothing EDH does with its own resources changes. PAI releases its subnets in the EDH VPC to its other components only after this step.

```bash
aws iam attach-role-policy --role-name edh-test1-ControllerRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c
aws iam attach-role-policy --role-name edh-test1-DcvPlacementRole --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c  # recommended
```

In `edh-on-aws/operator`: `aws_iam_role_policy_attachment.pai`.

- Review the policy document in inputs.policy_documents.guardrail: it contains Deny statements only.
- Confirm that each role has a free managed-policy slot (IAM limits managed policies per role).
- Recommended roles carry account-wide EC2, capacity or Auto Scaling rights of EDH's desktop placement, capacity and pool functions. To cover a further EDH role, the PAI administrator adds it to guardrail_extra_role_names and renders a new revision.
- PAI never edits an attached revision: a PAI release that changes the guardrail renders a new revision, and this step runs once more for it.
- Reserved desktops keep working: EDH may still launch into reservations tagged pai:capacity-use=edh-desktops, but never cancel, change or re-tag them (OP-I1.1 proves it).
- If its role is not among the roles above, find the role of this EDH function, which may terminate instances account-wide: aws lambda get-function-configuration --function-name arn:aws:lambda:us-east-1:111122223333:function:edh-test1-NestedVirtLauncher --query Role --output text
- EDH's Spot interruption capture function (on clusters that have it) may create and deregister images account-wide, PAI images included: add its role to guardrail_extra_role_names. Find it with: aws lambda get-function-configuration --region us-east-1 --function-name edh-test1-SpotInterruptionCapture --query Role --output text

Check:

```bash
aws iam list-attached-role-policies --role-name edh-test1-ControllerRole-TEST --query "AttachedPolicies[?PolicyArn=='arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c'].PolicyName" --output text
aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST --action-names ec2:TerminateInstances --resource-arns 'arn:aws:ec2:us-east-1:111122223333:instance/*' --context-entries ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny
aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST --action-names ec2:CancelCapacityReservation --resource-arns 'arn:aws:ec2:us-east-1:111122223333:capacity-reservation/*' --context-entries ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny
```

Undo:

```bash
aws iam detach-role-policy --role-name edh-test1-ControllerRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c  # last step of the teardown (OP-T2)
aws iam detach-role-policy --role-name edh-test1-DcvPlacementRole --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c  # last step of the teardown (OP-T2)
```

### OP-I1.1: Prove by IAM policy simulation that EDH can launch reserved desktops but cannot change their reservations (read only)

**Required.** Owner: PAI administrator. After OP-I1.

The guardrail denies EDH's roles launches into capacity reservations tagged pai:protected=true, except into reservations that are also tagged pai:capacity-use=edh-desktops, which back reserved desktops. Before the first reserved desktop, simulating the controller role's calls shows both directions: a launch is denied without the desktop tag and allowed with it, and cancelling, modifying or re-tagging a desktop reservation stays denied.

- `pai edh admin bundle verify --aws` runs the same simulations. They need iam:SimulatePrincipalPolicy on EDH's controller role and change nothing.
- Reserved desktops need the tagged launch to be allowed. implicitDeny there means that EDH's own controller policy, a permissions boundary or a service control policy refuses it; explicitDeny means that a guardrail revision without the desktop exemption is attached.
- Any EDH user can name a desktop reservation by its id, so its seats are shared: keep the number of reserved desktops at or below the reservation's instance count.
- cr-0aaa002: created by edh-on-aws/infra with the two tags.
- cr-0aaa001: listed in existing_capacity_reservation_ids; edh-on-aws/infra added the two tags.

Check:

```bash
aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST --action-names ec2:RunInstances --resource-arns 'arn:aws:ec2:us-east-1:111122223333:capacity-reservation/*' --context-entries ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny (a pai:protected reservation without the desktop tag)
aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST --action-names ec2:RunInstances --resource-arns 'arn:aws:ec2:us-east-1:111122223333:capacity-reservation/*' --context-entries ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string ContextKeyName=aws:ResourceTag/pai:capacity-use,ContextKeyValues=edh-desktops,ContextKeyType=string --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: allowed (a reservation for desktops)
aws iam simulate-principal-policy --policy-source-arn arn:aws:iam::111122223333:role/edh-test1-ControllerRole-TEST --action-names ec2:CancelCapacityReservation ec2:ModifyCapacityReservation ec2:CreateTags ec2:DeleteTags --resource-arns 'arn:aws:ec2:us-east-1:111122223333:capacity-reservation/*' --context-entries ContextKeyName=aws:ResourceTag/pai:protected,ContextKeyValues=true,ContextKeyType=string ContextKeyName=aws:ResourceTag/pai:capacity-use,ContextKeyValues=edh-desktops,ContextKeyType=string --query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output text  # expect: explicitDeny for each
```

### OP-I2: Attach the PAI Batch submit policy to EDH's controller role

**Required.** Owner: EDH administrator.

EDH's own controller policy allows Batch submissions only to edh-* names. This allow policy adds the PAI front-door queues and job-definition revisions, and only while they carry the EDH visibility and pai:protected tags.

```bash
aws iam attach-role-policy --role-name edh-test1-ControllerRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-batch-submit-edh-test1-0f0f0f0f
```

In `edh-on-aws/operator`: `aws_iam_role_policy_attachment.pai`.

- Review the policy document in inputs.policy_documents.batch_submit: no iam:PassRole, no job-definition or queue writes.

Check:

```bash
aws iam list-attached-role-policies --role-name edh-test1-ControllerRole-TEST --query "AttachedPolicies[?PolicyArn=='arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-batch-submit-edh-test1-0f0f0f0f'].PolicyName" --output text
```

Undo:

```bash
aws iam detach-role-policy --role-name edh-test1-ControllerRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-batch-submit-edh-test1-0f0f0f0f
```

### OP-I3: Attach the PAI desktop policies (container pulls, desktop software reads) to EDH's desktop role

**Required.** Owner: EDH administrator.

Every EDH desktop shares EDH's desktop role. Containers on desktops (enable_desktop_containers): the read-only ECR policy lets it pull the PAI images (repository/physical-ai/*) for `pai edh container pull` and the isaaclab-image add-on; it allows ecr:GetAuthorizationToken and the three pull actions, nothing else. PAI desktop software (enable_desktop_software): the desktop read policy lets every PAI document read the settings parameter /physical-ai/edh/desktop-software (the release floor) and the runtime library document, plus the Isaac Sim mirror object and a private fork's pai CLI source archive if configured; it never allows ssm:SendCommand.

```bash
aws iam attach-role-policy --role-name edh-test1-VdiNodeRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-desktop-ecr-read-edh-test1-57a5cbce
```

In `edh-on-aws/operator`: `aws_iam_role_policy_attachment.pai`.

- Review the policy document in inputs.policy_documents.desktop_ecr_read. On a desktop, `pai edh container check` shows whether the role can pull.

Check:

```bash
aws iam list-attached-role-policies --role-name edh-test1-VdiNodeRole-TEST --query "AttachedPolicies[?PolicyArn=='arn:aws:iam::111122223333:policy/physical-ai/pai-edh-desktop-ecr-read-edh-test1-57a5cbce'].PolicyName" --output text
```

Undo:

```bash
aws iam detach-role-policy --role-name edh-test1-VdiNodeRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-desktop-ecr-read-edh-test1-57a5cbce  # images already pulled keep working
```

### OP-I4: Attach the read-only policy for PAI run records and run outputs to EDH's desktop role (optional)

**Recommended.** Owner: EDH administrator.

For desktops without IAM Identity Center: `pai edh runs` reads the run records and the run outputs (edh-runs/ in the checkpoints and models buckets) with EDH's desktop role. The policy only lists and reads. Every desktop shares the role, so every desktop user can read the team's runs. Engineers with IAM Identity Center get the same statements in their permission set instead (OP-A1).

```bash
aws iam attach-role-policy --role-name edh-test1-VdiNodeRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-runs-read
```

In `edh-on-aws/operator`: `aws_iam_role_policy_attachment.pai`.

- Review the policy document in inputs.policy_documents.runs_read: s3:ListBucket and s3:GetObject on the records (v1/) and on edh-runs/ only.

Check:

```bash
aws iam list-attached-role-policies --role-name edh-test1-VdiNodeRole-TEST --query "AttachedPolicies[?PolicyArn=='arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-runs-read'].PolicyName" --output text
```

Undo:

```bash
aws iam detach-role-policy --role-name edh-test1-VdiNodeRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-runs-read
```

### OP-C1: Give the EDH portal a trusted certificate and DNS name (recommended)

**Recommended.** Owner: EDH administrator.

With EDH's default self-signed certificate, which matches no host name, every user must pin the certificate before the CLI connects; TLS verification is never turned off.

- Follow EDH's documented procedure to replace the certificate of the portal load balancer and to update LoadBalancerDNSName and DCVEntryPointDNSName in EDH's configuration.

```bash
pai edh admin tls-pin --from-acm arn:aws:acm:us-east-1:111122223333:certificate/00000000-0000-0000-0000-000000000000  # prints edh.tlsPinSha256 while the default certificate is in use
```

- The portal currently uses the load balancer's own DNS name, so it serves EDH's default certificate.
- The DCV gateway serves a certificate of its own: EDH's DCV load balancer passes TLS through to the gateway, so neither the portal pin nor the portal certificate covers it, and EDH publishes no reference fingerprint for it. To let users verify it, give the gateway a certificate from a CA that their DCV clients trust; they then connect with `pai edh desktop connect --cert-policy strict`.

Undo:

- Restore the previous listener certificate.

### OP-C6: Create the PAI directory groups; give each engineer an EDH user

**Required.** Owner: EDH administrator.

The PAI desktop project grants access by group (OP-C4.1). Onboarding an engineer is two commands: an EDH administrator creates the user, the engineer signs in once and the CLI keeps a scoped, renewable token.

- Create the group pai-users, and pai-viewers and pai-image-owners only for the optional projects pai-review and pai-image-bake (EDH admin portal for a directory that EDH manages; the directory's own tools for an existing Active Directory or OpenLDAP).

```bash
pai edh login --user <admin user> --role operator      # an EDH administrator's own 8-hour token
pai edh admin user add <user> --email <email>           # random compliant password, shown once; group pai-users
pai edh admin user add --from-csv team.csv --password-file ~/team-passwords.csv  # bulk: passwords go into that new owner-only file
pai edh login --user <user>                             # run by each engineer: password prompt, then a scoped, renewable token
```

- Passwords are never stored or logged. On clusters that restrict logins to directory groups, the PAI groups must be among them.
- Only engineers without an EDH user need `pai edh admin user add`; in an existing directory, add them to pai-users there.

Check:

```bash
pai edh whoami  # run by the engineer
```

Undo:

```bash
pai edh admin user remove <user>  # offboarding: revokes the user's API tokens first
```

### OP-C4.1: Create the PAI desktop project, link the desktop budget and attach EDH's Ubuntu 24.04 stack

**Required.** Owner: EDH administrator. After OP-C6.

Users create their desktops themselves in project pai, on EDH's default Ubuntu 24.04 (x86_64) software stack: no PAI image is needed. EDH refuses new desktops in the project while its budget physical-ai-dev-edh-desktops is exceeded.

- Admin > Projects > create pai: allowed groups pai-users; AWS budget physical-ai-dev-edh-desktops.
- Admin > Projects > pai: add EDH's default Ubuntu 24.04 (x86_64) software stack (base OS ubuntu2404).
- Optional: create pai-review (PAI shared review sessions): allowed groups pai-users, pai-viewers.
- Optional: create pai-image-bake (PAI image bake and candidate tests): allowed groups pai-image-owners.
- Optional, for image bakes: Admin > Projects > pai-image-bake: add EDH's default Ubuntu 24.04 (x86_64) software stack (the builder of `pai edh image bake`).

REST: POST /api/projects per entry of inputs.catalog.projects. PUT replaces every association, so later edits read the project, merge and write it back.

- Each team points its desktops at the project once: pai edh init --cluster-id edh-test1 --project pai (edh.project).
- No PAI project allows all users (*), and no PAI stack is attached to project default.

Undo:

- Detach the stacks, then deactivate the projects.

### OP-C5: Limit EDH's Batch pages and API to the PAI users

**Required.** Owner: EDH administrator. After OP-I2.

Only on an EDH cluster that also serves non-PAI users: without this overlay every user of the cluster can submit to the PAI front door.

```bash
aws ssm get-parameter --region us-east-1 --name /edh/edh-test1/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers --query Parameter.Value --output text  # record the previous value first
aws ssm put-parameter --region us-east-1 --type String --overwrite --name /edh/edh-test1/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers --value '["alice","bob"]'
```

- EDH reads the overlay within about 10 minutes.

Check:

```bash
aws ssm get-parameter --region us-east-1 --name /edh/edh-test1/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers --query Parameter.Value --output text
```

Undo:

```bash
aws ssm put-parameter --region us-east-1 --type String --overwrite --name /edh/edh-test1/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers --value '<recorded value>'  # or: aws ssm delete-parameter --region us-east-1 --name /edh/edh-test1/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers
```

### OP-C9: Decide on desktop screenshots (attestation)

**Recommended.** Owner: EDH administrator.

EDH can capture desktop screenshots; decide whether that is acceptable for the scenes PAI users work on.

- Record the decision where the team keeps its adoption decisions.

### OP-C8: Hardening, only if this cluster has HPC queues for other users: restrict capacity_reservation_id on them

**Optional.** Owner: EDH administrator.

PAI uses no HPC queue. The guardrail lets EDH launch into the reservations for PAI desktops, so a job on an HPC queue whose users may choose capacity_reservation_id could take seats that reserved desktops count on.

- On every HPC queue that other users submit to, add capacity_reservation_id to the queue's restricted_parameters (queue_mapping.yml).

- Nothing to do on a cluster without HPC queues.

Undo:

- Remove capacity_reservation_id from restricted_parameters again.

### OP-C7: Bake the PAI desktop image (optional)

**Optional.** Owner: PAI maintainers. After OP-C4.1.

A speed-up for teams that want desktops with Isaac Sim and Isaac Lab already installed and validated, instead of installing them with `pai edh desktop install` on EDH's default Ubuntu 24.04 stack. The version catalog keeps the current image (N) and the previous one (N-1).

```bash
pai edh image bake  # dry run: the plan with the exact EDH and SSM requests
pai edh image bake --execute --yes  # then: pai edh admin stack create --from-image <ami-id>
```

- The bake runs on a temporary EDH desktop of project pai-image-bake on EDH's default Ubuntu 24.04 (x86_64) software stack: EDH's bootstrap installs the NVIDIA GRID driver and PAI never installs one. PAI's documents (image-prepare, setup, image-generalize) install the software, the maintainer's own AWS credentials create a private AMI tagged pai:stack and pai:protected=true, and EDH deletes the builder. It needs enable_desktop_image_documents = true, project pai-image-bake with EDH's default Ubuntu 24.04 (x86_64) software stack attached, and the image policy on the maintainer's AWS identity (OP-A1).
- With a PAI image, the PAI administrator sets stack_ami_ids.candidate to it and renders the next bundle revision; after the candidate tests, stack_ami_ids.promoted.

Check:

```bash
pai edh image list
```

Undo:

- Keep the previous image (N-1); deregister older ones.

### OP-C2: Create the PAI VDI profiles for PAI desktop images

**Optional.** Owner: EDH administrator.

Only for the stacks of PAI desktop images (OP-C3). Exact single-GPU sizes only (a pattern such as g6e.* would also offer multi-GPU sizes), on every EDH private subnet.

- Admin > Virtual desktops > VDI profiles > create pai-gpu: allowed instance types g6e.xlarge,g6e.2xlarge,g6e.4xlarge,g6e.8xlarge,g6e.16xlarge,g7.2xlarge,g7.4xlarge,g7.8xlarge; allowed subnets subnet-0a00001,subnet-0b00001,subnet-0c00001; maximum root size 1000 GB.
- Admin > Virtual desktops > VDI profiles > create pai-gpu-lite: allowed instance types g6.4xlarge,g6.8xlarge; allowed subnets subnet-0a00001,subnet-0b00001,subnet-0c00001; maximum root size 1000 GB.
- Admin > Virtual desktops > VDI profiles > create pai-gpu-candidate: allowed instance types g6e.xlarge,g6e.2xlarge,g6e.4xlarge,g6e.8xlarge,g6e.16xlarge,g7.2xlarge,g7.4xlarge,g7.8xlarge,g6.4xlarge,g6.8xlarge; allowed subnets subnet-0a00001,subnet-0b00001,subnet-0c00001; maximum root size 1000 GB.

```bash
pai edh admin stack create --from-image latest --dry-run  # one idempotent step: a stack for the newest PAI image and the PAI GPU profile pai-gpu; run it again without --dry-run
```

REST: POST /api/dcv/virtual_desktops/profiles, one call per entry of inputs.catalog.profiles (EDH administrator).

- `pai edh admin stack create` gives the profile pai-gpu the single-GPU sizes of g6e and g7 (--families and --multi-gpu change that) and checks every size against the cluster's allow and deny lists, the Region's offerings and the x86_64 architecture.
- `pai edh admin stack register` (OP-C3) creates a missing pai-gpu profile with the sizes `stack create` selects; check that they match the values listed here (desktop_instance_types, by default the single-GPU sizes of g6e and g7).

Undo:

- Deactivate the profiles (EDH refuses while a stack uses one).

### OP-C3.2: Create or update the candidate stack pai-isaacsim6-candidate

**Optional.** Owner: EDH administrator. After OP-C7.

The new image is tested in project pai-image-bake before users see it.

- Admin > Virtual desktops > Software stacks > pai-isaacsim6-candidate: AMI ami-0bbb001, base OS ubuntu2404, root size 512, profile pai-gpu-candidate, share scope none.

```bash
pai edh admin stack register --stack pai-isaacsim6-candidate --ami ami-0bbb001 --profile pai-gpu-candidate --share-scope none  # dry run; add --execute (later candidates: pai edh admin stack rollover)
```

Undo:

- Deactivate the stack, or set its previous AMI.

### OP-C4.2: Attach pai-isaacsim6-candidate to project pai-image-bake

**Optional.** Owner: EDH administrator. After OP-C3.2.

- Admin > Projects > pai-image-bake: add the software stack pai-isaacsim6-candidate.

Undo:

- Detach the stack.

### OP-C3.3: Create or update the user stack pai-isaacsim6

**Optional.** Owner: EDH administrator. After OP-C3.2. Waits for stack_ami_ids.promoted (the candidate AMI after its tests pass).

The PAI desktop image for users (share scope project, so sessions can be shared inside the project).

- Admin > Virtual desktops > Software stacks > pai-isaacsim6: AMI <pending>, base OS ubuntu2404, root size 512, profile pai-gpu, share scope project (set at creation).

Undo:

- Set the previous AMI (N-1).

### OP-C3.4: Create or update the lite stack pai-isaacsim6-lite

**Optional.** Owner: EDH administrator. After OP-C3.3. Waits for stack_ami_ids.promoted (the candidate AMI after its tests pass).

- Admin > Virtual desktops > Software stacks > pai-isaacsim6-lite: AMI <pending>, base OS ubuntu2404, root size 512, profile pai-gpu-lite, share scope project.

Undo:

- Set the previous AMI (N-1), or deactivate the stack.

### OP-C4.3: Attach the PAI stacks to project pai

**Optional.** Owner: EDH administrator. After OP-C3.3, OP-C4.1. Waits for stack_ami_ids.promoted (the candidate AMI after its tests pass).

- Admin > Projects > pai: add the software stack pai-isaacsim6 (and pai-isaacsim6-lite once it is tested).

- Users need no stack setting: `pai edh desktop create` then picks pai-isaacsim6 from the stacks their project shows (edh.softwareStackId chooses another one).

Undo:

- Detach the stacks.

### OP-A1: Give engineers their own AWS identity (recommended)

**Recommended.** Owner: Account administrator.

Without IAM Identity Center, desktops have no per-user AWS identity: training from desktops goes through the EDH Batch front door, and engineers with AWS access launch it from their workstations.

- IAM Identity Center: permission sets for PAI developers (PassRole only to PAI roles, narrowed by iam:PassedToService) and read-only viewers.

Check:

```bash
aws sts get-caller-identity
```

Undo:

- Remove the assignments; detach the PAI desktop user and image policies.

### OP-A2: Activate the cost-allocation tags

**Required.** Owner: Account administrator (payer account).

The desktop budget filters on edh:JobProject and the training budget on Component; an inactive tag key leaves its budget at zero.

```bash
aws ce update-cost-allocation-tags-status --cost-allocation-tags-status TagKey=Project,Status=Active TagKey=Environment,Status=Active TagKey=Component,Status=Active TagKey=edh:JobProject,Status=Active TagKey=edh:JobOwner,Status=Active TagKey=edh:ClusterId,Status=Active TagKey=pai:capacity-use,Status=Active
```

- A tag key can be activated once it has appeared on a billed resource; new keys can take up to a day to show.

Check:

```bash
aws ce list-cost-allocation-tags --tag-keys Project Environment Component edh:JobProject edh:JobOwner edh:ClusterId pai:capacity-use --query 'CostAllocationTags[].[TagKey,Status]' --output table
```

### OP-A3: Keep PAI identities away from EDH-owned resources (recommended)

**Recommended.** Owner: Account administrator.

A technical backstop for the ownership rule: PAI's deployer reads EDH but never writes it, nobody rewrites an attached PAI policy, and only PAI's deployer writes /physical-ai/edh/*.

- Deny the PAI deployer ssm:PutParameter and ssm:DeleteParameter on parameter/edh/*, iam:AttachRolePolicy, iam:DetachRolePolicy and iam:PutRolePolicy on the EDH roles, and ec2:AssociateVpcCidrBlock and ec2:ModifyManagedPrefixList.
- Deny every PAI principal iam:CreatePolicyVersion, iam:SetDefaultPolicyVersion and iam:DeletePolicyVersion on policy/physical-ai/pai-*.
- Allow ssm:PutParameter on parameter/physical-ai/edh/* to the PAI deployer only.
- Deny every principal except the PAI deployer ssm:CreateDocument, ssm:UpdateDocument*, ssm:DeleteDocument and ssm:ModifyDocumentPermission on document/physical-ai-dev-edh-edh-test1-desktop-*, and ssm:PutParameter and ssm:DeleteParameter* on parameter/physical-ai/edh/desktop-software. The PAI desktop user policy already denies them to PAI users.

Undo:

- Detach the deny.

### OP-A5: Block public sharing of SSM documents in this Region (recommended)

**Recommended.** Owner: Account administrator.

The PAI desktop documents run as root on desktops and are never shared; the account setting makes a public share impossible.

```bash
aws ssm update-service-setting --region us-east-1 --setting-id /ssm/documents/console/public-sharing-permission --setting-value Disable
```

Check:

```bash
aws ssm get-service-setting --region us-east-1 --setting-id /ssm/documents/console/public-sharing-permission --query ServiceSetting.SettingValue --output text  # expect Disable
```

Undo:

```bash
aws ssm update-service-setting --region us-east-1 --setting-id /ssm/documents/console/public-sharing-permission --setting-value Enable
```

Not applicable to this configuration: OP-P1, OP-P2, OP-A4.

## Teardown (reverse order)

Remove PAI before EDH is ever uninstalled.

### OP-T1: Remove the PAI catalog objects and overlays; offboard PAI users

Owner: EDH administrator. First: Users have deleted their PAI desktops.

Reverse of OP-C2 to OP-C7.

- Detach every stack from the PAI projects (EDH's default Ubuntu 24.04 (x86_64) software stack stays in EDH's catalog); deactivate the PAI stacks that exist (pai edh admin stack retire), then the projects pai, pai-review, pai-image-bake, then the PAI profiles. Offboard users with `pai edh admin user remove <user>` (it revokes their tokens first).

```bash
aws ssm put-parameter --region us-east-1 --type String --overwrite --name /edh/edh-test1/configuration/FeatureFlags/CONTAINERS_MANAGEMENT_BATCH/AllowedUsers --value '<value recorded in OP-C5>'  # or delete-parameter
```

### OP-T2: Detach the PAI policies from EDH's roles, the guardrail last

Owner: EDH administrator. First: PAI compute is gone from the PAI subnets (Batch at 0 vCPUs or removed; Cosmos and Arena hosts removed).

Reverse of OP-I4, OP-I3, OP-I2 and OP-I1. The guardrail protects PAI resources until PAI compute is gone.

```bash
aws iam detach-role-policy --role-name edh-test1-ControllerRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-batch-submit-edh-test1-0f0f0f0f
aws iam detach-role-policy --role-name edh-test1-VdiNodeRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-desktop-ecr-read-edh-test1-57a5cbce
aws iam detach-role-policy --role-name edh-test1-VdiNodeRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-dev-edh-runs-read
aws iam detach-role-policy --role-name edh-test1-ControllerRole-TEST --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c
aws iam detach-role-policy --role-name edh-test1-DcvPlacementRole --policy-arn arn:aws:iam::111122223333:policy/physical-ai/pai-edh-guardrail-physical-ai-dev-788bf96c
```

- `terraform destroy` of edh-on-aws/infra fails with DeleteConflict while a PAI policy is still attached: that interlock is intended.

### OP-T3: Destroy edh-on-aws/infra (PAI subnets, route tables, policies, reservations, budgets)

Owner: PAI administrator. First: The Foundation no longer publishes the PAI subnets (back to its own network, or destroyed).

```bash
aws ec2 describe-network-interfaces --region us-east-1 --filters Name=subnet-id,Values=subnet-0f10001,subnet-0f10002,subnet-0f10003 --query 'NetworkInterfaces[].NetworkInterfaceId'  # expect: []
terraform -chdir=edh-on-aws/infra destroy
```

### OP-T4: Remove the network changes of the setup: S3 endpoint, client entries, then the CIDR association

Owner: EDH administrator. First: edh-on-aws/infra is destroyed: no PAI subnet is left in the secondary CIDR.

```bash
aws ec2 delete-vpc-endpoints --region us-east-1 --vpc-endpoint-ids <vpce-id from OP-N4>  # or remove the PAI route tables from an existing endpoint
aws ec2 modify-managed-prefix-list --region us-east-1 --prefix-list-id pl-0b00001 --current-version "$(aws ec2 describe-managed-prefix-lists --region us-east-1 --prefix-list-ids pl-0b00001 --query 'PrefixLists[0].Version' --output text)" --remove-entries Cidr=203.0.113.0/24
aws ec2 disassociate-vpc-cidr-block --region us-east-1 --association-id "$(aws ec2 describe-vpcs --region us-east-1 --vpc-ids vpc-0e0e001 --query "Vpcs[0].CidrBlockAssociationSet[?CidrBlock=='10.30.0.0/16'].AssociationId" --output text)"
```

- If you applied the AWS steps with edh-on-aws/operator: terraform -chdir=edh-on-aws/operator destroy removes OP-N1, OP-N8 and the attachments in one go.

### OP-T5: Remove the Block Public Access exclusions of OP-N10 that EDH no longer needs

Owner: EDH administrator.

```bash
aws ec2 delete-vpc-block-public-access-exclusion --region us-east-1 --exclusion-id <exclusion-id>
```

## EDH upgrades (blue/green)

### OP-U1: After installing a new EDH cluster into this VPC, remove the PAI CIDRs from its trusted-VPC prefix list at once

Owner: EDH administrator. The new install puts every CIDR associated with the VPC into <new_cluster_id>-VPC-IP_V4, PAI's included. The OP-N9 check and `pai edh admin bundle verify --aws` scan every EDH cluster in the account and flag it.

```bash
aws ec2 modify-managed-prefix-list --region us-east-1 --prefix-list-id <new list id> --current-version <version> --remove-entries Cidr=10.30.0.0/16
```

### OP-U2: Before uninstalling the old EDH cluster, detach the PAI policies from its roles

Owner: EDH administrator. The old cluster's roles keep their own revisions until then. If the old cluster's installer created this VPC, never run its plain uninstaller while PAI is deployed: it deletes resources PAI depends on. Remove PAI first, or hand the VPC over.

```bash
aws iam detach-role-policy --role-name <old controller role> --policy-arn <PAI policy ARN>
```

### OP-U3: Point PAI at the new cluster

Owner: PAI administrator. Discovery, roles, the portal URL and the Batch submit policy follow edh_cluster_id. An EDH administrator applies the one-time setup of the new bundle revision for the new cluster; users run `pai edh login` once more.

```bash
terraform -chdir=edh-on-aws/infra apply -var edh_cluster_id=<new cluster id>
```
