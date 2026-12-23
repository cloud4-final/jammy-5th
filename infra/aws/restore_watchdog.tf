locals {
  restore_watchdog_name = "${local.restore_test_name}-watchdog"
  restore_watchdog_rules = var.restore_test_enabled ? {
    limit = { schedule = "rate(5 minutes)", pattern = null }
    spot = {
      schedule = null
      pattern = jsonencode({
        source        = ["aws.ec2"]
        "detail-type" = ["EC2 Spot Instance Interruption Warning"]
      })
    }
  } : {}
}

data "archive_file" "restore_watchdog" {
  count       = var.restore_test_enabled ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/restore_watchdog/handler.py"
  output_path = "${path.module}/build/restore-watchdog.zip"
}

resource "aws_cloudwatch_log_group" "restore_watchdog" {
  count             = var.restore_test_enabled ? 1 : 0
  name              = "/aws/lambda/${local.restore_watchdog_name}"
  retention_in_days = 30
}

resource "aws_iam_role" "restore_watchdog" {
  count = var.restore_test_enabled ? 1 : 0
  name  = local.restore_watchdog_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "restore_watchdog" {
  count = var.restore_test_enabled ? 1 : 0
  name  = "restore-watchdog"
  role  = aws_iam_role.restore_watchdog[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Action = "ec2:DescribeInstances", Resource = "*" },
      {
        Effect    = "Allow", Action = "ec2:TerminateInstances", Resource = "${local.restore_ec2_account}:instance/*"
        Condition = { StringEquals = { "ec2:ResourceTag/JammyRestoreTest" = "true" } }
      },
      {
        Effect   = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.restore_watchdog[0].arn}:log-stream:*"
      },
      { Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.alerts.arn }
    ]
  })
}

resource "aws_lambda_function" "restore_watchdog" {
  count            = var.restore_test_enabled ? 1 : 0
  function_name    = local.restore_watchdog_name
  role             = aws_iam_role.restore_watchdog[0].arn
  runtime          = "python3.13"
  handler          = "handler.handler"
  architectures    = ["arm64"]
  filename         = data.archive_file.restore_watchdog[0].output_path
  source_code_hash = data.archive_file.restore_watchdog[0].output_base64sha256
  timeout          = 30

  environment {
    variables = { TOPIC_ARN = aws_sns_topic.alerts.arn }
  }

  depends_on = [aws_iam_role_policy.restore_watchdog]
}

resource "aws_cloudwatch_event_rule" "restore_watchdog" {
  for_each            = local.restore_watchdog_rules
  name                = "${local.restore_watchdog_name}-${each.key}"
  schedule_expression = each.value.schedule
  event_pattern       = each.value.pattern
}

resource "aws_lambda_permission" "restore_watchdog" {
  for_each      = aws_cloudwatch_event_rule.restore_watchdog
  statement_id  = "AllowEventBridge-${each.key}"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.restore_watchdog[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = each.value.arn
}

resource "aws_cloudwatch_event_target" "restore_watchdog" {
  for_each   = aws_cloudwatch_event_rule.restore_watchdog
  rule       = each.value.name
  arn        = aws_lambda_function.restore_watchdog[0].arn
  depends_on = [aws_lambda_permission.restore_watchdog]
}
