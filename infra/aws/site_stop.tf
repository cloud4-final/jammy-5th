variable "site_stop_alarm_enabled" {
  type    = bool
  default = false
}

locals {
  site_stop_name = "jammy-site-stop"
  portal_live    = "portal/_live/now.json.gz"
}

data "archive_file" "site_stop" {
  count       = var.site_stop_alarm_enabled ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/site_stop/handler.py"
  output_path = "${path.module}/build/site-stop.zip"
}

resource "aws_cloudwatch_log_group" "site_stop" {
  count             = var.site_stop_alarm_enabled ? 1 : 0
  name              = "/aws/lambda/${local.site_stop_name}"
  retention_in_days = 14
}

resource "aws_iam_role" "site_stop" {
  count = var.site_stop_alarm_enabled ? 1 : 0
  name  = local.site_stop_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "site_stop" {
  count = var.site_stop_alarm_enabled ? 1 : 0
  name  = "watch-live"
  role  = aws_iam_role.site_stop[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.portal[0].arn}/${local.portal_live}"
      },
      {
        Effect = "Allow", Action = "s3:ListBucket", Resource = aws_s3_bucket.portal[0].arn
      },
      {
        Effect    = "Allow", Action = "cloudwatch:PutMetricData", Resource = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = "Jammy/Portal" } }
      },
      {
        Effect   = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.site_stop[0].arn}:log-stream:*"
      }
    ]
  })
}

resource "aws_lambda_function" "site_stop" {
  count            = var.site_stop_alarm_enabled ? 1 : 0
  function_name    = local.site_stop_name
  role             = aws_iam_role.site_stop[0].arn
  runtime          = "python3.13"
  handler          = "handler.handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.site_stop[0].output_path
  source_code_hash = data.archive_file.site_stop[0].output_base64sha256
  timeout          = 15

  environment {
    variables = {
      LIVE_BUCKET = local.portal_bucket_name
      LIVE_KEY    = local.portal_live
    }
  }

  lifecycle {
    precondition {
      condition     = var.portal_foundation_enabled
      error_message = "Enable portal_foundation_enabled and confirm live publication before enabling the site stop alarm."
    }
  }

  depends_on = [aws_iam_role_policy.site_stop]
}

resource "aws_cloudwatch_event_rule" "site_stop" {
  count               = var.site_stop_alarm_enabled ? 1 : 0
  name                = local.site_stop_name
  schedule_expression = "rate(1 minute)"
}

resource "aws_lambda_permission" "site_stop" {
  count         = var.site_stop_alarm_enabled ? 1 : 0
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.site_stop[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.site_stop[0].arn
}

resource "aws_cloudwatch_event_target" "site_stop" {
  count      = var.site_stop_alarm_enabled ? 1 : 0
  rule       = aws_cloudwatch_event_rule.site_stop[0].name
  arn        = aws_lambda_function.site_stop[0].arn
  depends_on = [aws_lambda_permission.site_stop]
}

resource "aws_cloudwatch_metric_alarm" "site_stop" {
  count               = var.site_stop_alarm_enabled ? 1 : 0
  alarm_name          = local.site_stop_name
  alarm_description   = "Site live publication older than 60 seconds or missing"
  namespace           = "Jammy/Portal"
  metric_name         = "SiteStale"
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
