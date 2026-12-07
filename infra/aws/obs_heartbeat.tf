locals {
  obs_hb_name        = "jammy-obs-heartbeat"
  obs_namespace      = "Jammy/Obs"
  obs_hb_token_param = "/jammy/obs/heartbeat-token" # 값은 CLI로만 넣음 (tfstate 밖)
}

data "aws_caller_identity" "obs_hb" {}

data "archive_file" "obs_heartbeat" {
  type        = "zip"
  source_dir  = "${path.module}/lambda/obs_heartbeat"
  output_path = "${path.module}/build/obs_heartbeat.zip"
}

# --- 역할: 토큰 읽기 + 지표 쓰기(네임스페이스 제한) + 로그 ---
resource "aws_iam_role" "obs_heartbeat" {
  name = local.obs_hb_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Component = "obs" }
}

resource "aws_iam_role_policy" "obs_heartbeat" {
  name = "obs-heartbeat-minimal"
  role = aws_iam_role.obs_heartbeat.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:ap-northeast-2:${data.aws_caller_identity.obs_hb.account_id}:parameter${local.obs_hb_token_param}"
      },
      {
        Effect    = "Allow"
        Action    = "cloudwatch:PutMetricData"
        Resource  = "*"
        Condition = { StringEquals = { "cloudwatch:namespace" = local.obs_namespace } }
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.obs_heartbeat.arn}:*"
      }
    ]
  })
}

resource "aws_cloudwatch_log_group" "obs_heartbeat" {
  name              = "/aws/lambda/${local.obs_hb_name}"
  retention_in_days = 14
  tags              = { Component = "obs" }
}

resource "aws_lambda_function" "obs_heartbeat" {
  function_name    = local.obs_hb_name
  role             = aws_iam_role.obs_heartbeat.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "handler.handler"
  filename         = data.archive_file.obs_heartbeat.output_path
  source_code_hash = data.archive_file.obs_heartbeat.output_base64sha256
  timeout          = 10
  memory_size      = 128

  environment {
    variables = {
      TOKEN_PARAM      = local.obs_hb_token_param
      METRIC_NAMESPACE = local.obs_namespace
    }
  }

  depends_on = [aws_cloudwatch_log_group.obs_heartbeat]
  tags       = { Component = "obs" }
}

# --- 함수 URL: 인증은 코드의 Bearer 토큰 (Alertmanager는 SigV4 불가) ---
resource "aws_lambda_function_url" "obs_heartbeat" {
  function_name      = aws_lambda_function.obs_heartbeat.function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "obs_heartbeat_url" {
  statement_id           = "AllowPublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.obs_heartbeat.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

# --- 15분 무신호 경보 (5분 × 3, 지표 없음 = 경보) ---
resource "aws_cloudwatch_metric_alarm" "obs_heartbeat_missing" {
  alarm_name          = "jammy-obs-heartbeat-missing"
  alarm_description   = "모니터링 노트북 Watchdog 15분 무신호"
  namespace           = local.obs_namespace
  metric_name         = "Heartbeat"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
  tags                = { Component = "obs" }
}

output "obs_heartbeat_url" {
  value = aws_lambda_function_url.obs_heartbeat.function_url
}
