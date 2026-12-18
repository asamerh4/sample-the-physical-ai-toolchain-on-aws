# =============================================================================
# Capacity reservations for the "reserved" desktop option (optional, none by default).
#
# A reserved desktop is created into a targeted On-Demand Capacity Reservation with an explicit EDH private
# subnet in the reservation's Availability Zone, so its start never fails for lack of capacity while the
# reservation is active. Every reservation that backs desktops is:
#   * targeted: an "open" reservation would be consumed by any matching launch in the account, EDH desktops
#     included, and could not be held for PAI;
#   * tagged pai:protected=true AND pai:capacity-use=edh-desktops (local.desktop_reservation_tags): the guardrail
#     denies EDH roles cancelling, modifying or re-tagging it, and exempts launches into it, and only into it,
#     from its launch denial, so EDH can still start reserved desktops there (bundle step OP-I1.1 proves both);
#   * billed around the clock for every reserved instance, used or not. Set end_date to stop billing.
#
# Two sources, both PAI-owned:
#   * capacity_reservations: created here, with both tags;
#   * existing_capacity_reservation_ids: reservations the PAI administrator created elsewhere (for example in the
#     console) for PAI desktops and owns. This root adds the two tags to each (aws_ec2_tag) and removes them again
#     on destroy; the reservation itself stays. It refuses a reservation that EDH created (EDH tags its own
#     reservations with edh: keys) and one that is already designated for another use (another pai:capacity-use
#     value). Never list a reservation that another team uses. `pai edh admin bundle verify --aws` checks that
#     every listed reservation is targeted, active and tagged, and prints the edh.reserved settings for each.
#
# The tags are read with the Resource Groups Tagging API (tag:GetResources) and written with ec2:CreateTags and
# ec2:DeleteTags on the listed reservations: the PAI administrator's identity needs these three rights.
#
# After the reservation ends, AWS will not start stopped instances that still target it: move such desktops
# off the reservation before end_date (the runbook and the CLI warn ahead of time).
# =============================================================================

resource "aws_ec2_capacity_reservation" "pai" {
  for_each = var.capacity_reservations

  instance_type           = each.value.instance_type
  instance_platform       = each.value.instance_platform
  availability_zone       = each.value.availability_zone
  instance_count          = each.value.instance_count
  instance_match_criteria = "targeted"
  tenancy                 = "default"
  end_date_type           = each.value.end_date == null ? "unlimited" : "limited"
  end_date                = each.value.end_date

  tags = merge(local.common_tags, local.pai_protected_tags, local.desktop_reservation_tags, {
    Name = "${local.prefix}-${each.key}"
  })

  lifecycle {
    precondition {
      condition     = contains(local.edh_azs, each.value.availability_zone)
      error_message = "Capacity reservation ${each.key}: ${each.value.availability_zone} holds no EDH private subnet (EDH zones: ${join(", ", local.edh_azs)}). Reserved desktops are created in an EDH private subnet of the reservation's zone."
    }
  }

  depends_on = [terraform_data.edh_contract]
}

# --- Existing PAI-owned reservations: read their tags (read only), then add the two desktop tags ---

data "aws_resourcegroupstaggingapi_resources" "existing_capacity_reservations" {
  count = length(var.existing_capacity_reservation_ids) > 0 ? 1 : 0

  # Only reservations that carry (or once carried) a tag are returned; an untagged reservation has no edh: key.
  resource_arn_list = [
    for id in sort(var.existing_capacity_reservation_ids) :
    "arn:${local.partition}:ec2:${var.aws_region}:${local.account_id}:capacity-reservation/${id}"
  ]
}

locals {
  existing_reservation_tags_by_id = {
    for m in try(data.aws_resourcegroupstaggingapi_resources.existing_capacity_reservations[0].resource_tag_mapping_list, []) :
    element(split("/", m.resource_arn), length(split("/", m.resource_arn)) - 1) => m.tags
  }

  # EDH tags every reservation it creates with edh: keys (edh:ClusterId and others); PAI never tags those.
  existing_reservations_created_by_edh = sort([
    for id, tags in local.existing_reservation_tags_by_id : "${id} (${join(", ", sort([for k in keys(tags) : k if startswith(k, "edh:")]))})"
    if anytrue([for k in keys(tags) : startswith(k, "edh:")])
  ])
  existing_reservations_for_other_use = sort([
    for id, tags in local.existing_reservation_tags_by_id : "${id} (pai:capacity-use=${tags["pai:capacity-use"]})"
    if lookup(tags, "pai:capacity-use", local.desktop_reservation_tags["pai:capacity-use"]) != local.desktop_reservation_tags["pai:capacity-use"]
  ])
}

# Holder of the checks on the listed reservations; they stop the plan before any tag is written.
resource "terraform_data" "existing_capacity_reservations" {
  count = length(var.existing_capacity_reservation_ids) > 0 ? 1 : 0

  input = sort(var.existing_capacity_reservation_ids)

  lifecycle {
    precondition {
      condition     = length(local.existing_reservations_created_by_edh) == 0
      error_message = "existing_capacity_reservation_ids lists reservations that EDH created (they carry EDH's tags): ${join("; ", local.existing_reservations_created_by_edh)}. PAI never tags or uses EDH's reservations: list only reservations that the PAI administrator created for PAI desktops."
    }
    precondition {
      condition     = length(local.existing_reservations_for_other_use) == 0
      error_message = "existing_capacity_reservation_ids lists reservations that are designated for another use: ${join("; ", local.existing_reservations_for_other_use)}. Only a reservation meant for PAI desktops may be tagged pai:capacity-use=edh-desktops, because that tag lets EDH launch into it."
    }
  }

  depends_on = [terraform_data.edh_contract]
}

# The two tags of local.desktop_reservation_tags, written as literals so that tests/test_edh_ownership_boundary.py
# can prove statically that this root tags nothing else.
resource "aws_ec2_tag" "existing_reservation_protected" {
  for_each = toset(var.existing_capacity_reservation_ids)

  resource_id = each.value
  key         = "pai:protected"
  value       = "true"

  depends_on = [terraform_data.existing_capacity_reservations]
}

resource "aws_ec2_tag" "existing_reservation_capacity_use" {
  for_each = toset(var.existing_capacity_reservation_ids)

  resource_id = each.value
  key         = "pai:capacity-use"
  value       = "edh-desktops"

  depends_on = [terraform_data.existing_capacity_reservations]
}

locals {
  # Settings for the CLI's "reserved" option (edh.reserved in config.json), one per reservation created here.
  reserved_desktop_settings = {
    for k, r in aws_ec2_capacity_reservation.pai : k => {
      capacityReservationId = r.id
      subnetId              = try(local.edh_private_subnets_by_az[r.availability_zone][0], null)
      instanceType          = r.instance_type
      endsAt                = var.capacity_reservations[k].end_date
    }
  }

  # Instance types that reserved desktops use; the main VDI profile must allow them (bundle step OP-C2).
  reserved_instance_types = distinct([for r in values(var.capacity_reservations) : r.instance_type])

  # True when any reservation backs desktops: then OP-I1.1 is required and OP-C8 applies.
  desktop_reservations_in_use = length(var.capacity_reservations) + length(var.existing_capacity_reservation_ids) > 0

  capacity_reservations_for_bundle = concat(
    [
      for k in sort(keys(var.capacity_reservations)) : {
        key                     = k
        id                      = try(aws_ec2_capacity_reservation.pai[k].id, null)
        managed_by              = "edh-on-aws/infra"
        instance_type           = var.capacity_reservations[k].instance_type
        availability_zone       = var.capacity_reservations[k].availability_zone
        instance_count          = var.capacity_reservations[k].instance_count
        end_date                = var.capacity_reservations[k].end_date
        instance_match_criteria = "targeted"
        edh_subnet_id           = try(local.edh_private_subnets_by_az[var.capacity_reservations[k].availability_zone][0], null)
        tags                    = local.desktop_reservation_tags
      }
    ],
    [
      for id in sort(var.existing_capacity_reservation_ids) : {
        key                     = id
        id                      = id
        managed_by              = "existing"
        instance_type           = null
        availability_zone       = null
        instance_count          = null
        end_date                = null
        instance_match_criteria = "targeted"
        edh_subnet_id           = null
        tags                    = local.desktop_reservation_tags
      }
    ]
  )
}
