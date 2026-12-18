# =============================================================================
# Budgets (PAI-owned).
#
# Desktop budget: always created, because the one-time setup links the PAI desktop project to it (bundle step
# OP-C4.1), and EDH refuses a link to a budget that does not exist. EDH then refuses new desktops while the
# budget is exceeded. It filters on EDH's edh:JobProject cost tag: the PAI desktop project, plus "dcv", the
# project EDH writes on desktop root volumes and network interfaces. Reservation charges are included through
# the pai:capacity-use tag. Cost-allocation tags must be activated first (bundle step OP-A2).
#
# Training budget (optional): filters on the Component tag that the Isaac Lab and GR00T stacks set.
#
# Alerts at 50, 80 and 100 percent of actual cost and 100 percent of forecast cost go to budget_alert_emails
# and budget_alert_sns_topic_arn. Without either, the budgets exist without alerts (a check warns).
# =============================================================================

locals {
  budget_has_subscribers = length(var.budget_alert_emails) > 0 || var.budget_alert_sns_topic_arn != null

  budget_notifications = [
    { threshold = 50, type = "ACTUAL" },
    { threshold = 80, type = "ACTUAL" },
    { threshold = 100, type = "ACTUAL" },
    { threshold = 100, type = "FORECASTED" },
  ]

  desktop_budget_name  = "${local.prefix}-edh-desktops"
  training_budget_name = "${local.prefix}-edh-training"

  desktop_budget_tag_values = concat(
    [format("user:edh:JobProject$%s", var.desktop_project), "user:edh:JobProject$dcv"],
    length(var.capacity_reservations) + length(var.existing_capacity_reservation_ids) > 0 ? ["user:pai:capacity-use$edh-desktops"] : []
  )
}

resource "aws_budgets_budget" "desktops" {
  name         = local.desktop_budget_name
  budget_type  = "COST"
  limit_amount = tostring(var.desktop_budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "TagKeyValue"
    values = local.desktop_budget_tag_values
  }

  dynamic "notification" {
    for_each = local.budget_has_subscribers ? local.budget_notifications : []
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value.threshold
      threshold_type             = "PERCENTAGE"
      notification_type          = notification.value.type
      subscriber_email_addresses = var.budget_alert_emails
      subscriber_sns_topic_arns  = var.budget_alert_sns_topic_arn == null ? [] : [var.budget_alert_sns_topic_arn]
    }
  }

  tags = local.common_tags
}

resource "aws_budgets_budget" "training" {
  count = var.training_budget_limit_usd == null ? 0 : 1

  name         = local.training_budget_name
  budget_type  = "COST"
  limit_amount = tostring(var.training_budget_limit_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "TagKeyValue"
    values = ["user:Component$isaac-lab", "user:Component$gr00t"]
  }

  dynamic "notification" {
    for_each = local.budget_has_subscribers ? local.budget_notifications : []
    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value.threshold
      threshold_type             = "PERCENTAGE"
      notification_type          = notification.value.type
      subscriber_email_addresses = var.budget_alert_emails
      subscriber_sns_topic_arns  = var.budget_alert_sns_topic_arn == null ? [] : [var.budget_alert_sns_topic_arn]
    }
  }

  tags = local.common_tags
}
