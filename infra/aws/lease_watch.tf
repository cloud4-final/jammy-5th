locals {
  lease_watch_name = "jammy-lease-watch"
  lease_namespace  = "Jammy/Lease"
}

data "archive_file" "lease_watch" {
  type        = "zip"
  source_dir  = "${path.module}/lambda/lease_watch"
  output_path = "${path.module}/build/lease_watch.zip"
}

# --- Lambda 역할: lease 읽기(db-primary만) + 지표 쓰기(네임스페이스 제한) + 로그 ---
resource "aws_iam_role" "lease_watch" {
  name = local.lease_watch_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Component = "lease" }
}

resource "aws_iam_role_policy" "lease_watch" {
  name = "lease-watch-minimal"
  role = aws_iam_role.lease_watch.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "dynamodb:GetItem"
        Resource  = aws_dynamodb_table.lease.arn
        Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["db-primary"] } }
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = local.lease_namespace } }
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.lease_watch.arn}:*"
      }
    ]
  })
}

resource "aws_cloudwatch_log_group" "lease_watch" {
  name              = "/aws/lambda/${local.lease_watch_name}"
  retention_in_days = 14
  tags              = { Component = "lease" }
}

resource "aws_lambda_function" "lease_watch" {
  function_name    = local.lease_watch_name
  role             = aws_iam_role.lease_watch.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "handler.handler"
  filename         = data.archive_file.lease_watch.output_path
  source_code_hash = data.archive_file.lease_watch.output_base64sha256
  timeout          = 10
  memory_size      = 128

  environment {
    variables = {
      LEASE_TABLE      = aws_dynamodb_table.lease.name
      LEASE_ID         = "db-primary"
      METRIC_NAMESPACE = local.lease_namespace
    }
  }

  depends_on = [aws_cloudwatch_log_group.lease_watch]
  tags       = { Component = "lease" }
}

# --- 1분 스케줄 ---
resource "aws_cloudwatch_event_rule" "lease_watch" {
  name                = local.lease_watch_name
  schedule_expression = "rate(1 minute)"
  tags                = { Component = "lease" }
}

resource "aws_cloudwatch_event_target" "lease_watch" {
  rule = aws_cloudwatch_event_rule.lease_watch.name
  arn  = aws_lambda_function.lease_watch.arn
}

resource "aws_lambda_permission" "lease_watch" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.lease_watch.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.lease_watch.arn
}

# --- 알림 ---
resource "aws_sns_topic" "alerts" {
  name = "jammy-alerts"
  tags = { Component = "lease" }
}

resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# ① lease 만료 2분 연속, 또는 지표 없음
resource "aws_cloudwatch_metric_alarm" "lease_expired" {
  alarm_name          = "jammy-lease-expired"
  alarm_description   = "lease db-primary 만료 2분 연속 또는 지표 없음"
  namespace           = local.lease_namespace
  metric_name         = "LeaseRemainingSeconds"
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 0
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
  tags                = { Component = "lease" }
}

# ② 감시기 고장: 1분간 호출 0번 또는 오류 1번 이상
resource "aws_cloudwatch_metric_alarm" "lease_watch_broken" {
  alarm_name          = "jammy-lease-watch-broken"
  alarm_description   = "lease 감시 Lambda 미실행 또는 오류"
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]

  metric_query {
    id          = "broken"
    expression  = "IF(FILL(inv, 0) < 1 OR FILL(err, 0) > 0, 1, 0)"
    return_data = true
  }
  metric_query {
    id = "inv"
    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Invocations"
      dimensions  = { FunctionName = aws_lambda_function.lease_watch.function_name }
      period      = 60
      stat        = "Sum"
    }
  }
  metric_query {
    id = "err"
    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      dimensions  = { FunctionName = aws_lambda_function.lease_watch.function_name }
      period      = 60
      stat        = "Sum"
    }
  }
  tags = { Component = "lease" }
}

# ③ SQS 보관 큐 적체: 가장 오래된 메시지 5분 초과
resource "aws_cloudwatch_metric_alarm" "commands_backlog" {
  alarm_name          = "jammy-commands-backlog"
  alarm_description   = "명령 보관 큐에 5분 넘은 메시지"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  dimensions          = { QueueName = aws_sqs_queue.commands.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 300
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
  tags                = { Component = "commands" }
}
