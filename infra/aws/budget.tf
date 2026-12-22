variable "aws_cost_guard_enabled" {
  type    = bool
  default = false
}

variable "monthly_budget_usd" {
  type    = number
  default = 138

  validation {
    condition     = var.monthly_budget_usd > 0
    error_message = "monthly_budget_usd must be positive."
  }
}

variable "s3_egress_alarm_gib" {
  type    = number
  default = 50

  validation {
    condition     = var.s3_egress_alarm_gib > 0
    error_message = "s3_egress_alarm_gib must be positive."
  }
}

resource "aws_budgets_budget" "monthly" {
  count        = var.aws_cost_guard_enabled ? 1 : 0
  name         = "jammy-monthly-cost"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  dynamic "notification" {
    for_each = { actual_80 = ["ACTUAL", 80], actual_100 = ["ACTUAL", 100], forecast_100 = ["FORECASTED", 100] }

    content {
      comparison_operator        = "GREATER_THAN"
      notification_type          = notification.value[0]
      threshold                  = tonumber(notification.value[1])
      threshold_type             = "PERCENTAGE"
      subscriber_email_addresses = [var.alert_email]
    }
  }
}

resource "aws_s3_bucket_metric" "files" {
  count  = var.aws_cost_guard_enabled ? 1 : 0
  bucket = aws_s3_bucket.this["files"].id
  name   = "whole-bucket"
}

resource "aws_cloudwatch_metric_alarm" "files_downloaded" {
  count               = var.aws_cost_guard_enabled ? 1 : 0
  alarm_name          = "jammy-files-daily-bytes-downloaded"
  alarm_description   = "S3 files bucket daily BytesDownloaded, including downloads that may not incur egress charges"
  namespace           = "AWS/S3"
  metric_name         = "BytesDownloaded"
  dimensions          = { BucketName = aws_s3_bucket.this["files"].id, FilterId = aws_s3_bucket_metric.files[0].name }
  statistic           = "Sum"
  period              = 86400
  evaluation_periods  = 1
  threshold           = var.s3_egress_alarm_gib * 1073741824
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}
