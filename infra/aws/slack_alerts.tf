# #69 SNS jammy-alerts → Slack (Amazon Q Developer in chat applications)

# 채널 역할: Chatbot이 맡는 역할. 알림 카드 표시에 필요한 CloudWatch 읽기만
resource "aws_iam_role" "chatbot_alerts" {
  name = "jammy-chatbot-alerts"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "chatbot.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Component = "alerts" }
}

resource "aws_iam_role_policy" "chatbot_alerts_read" {
  name = "chatbot-notification-read"
  role = aws_iam_role.chatbot_alerts.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["cloudwatch:Describe*", "cloudwatch:Get*", "cloudwatch:List*"]
      Resource = "*"
    }]
  })
}

resource "aws_chatbot_slack_channel_configuration" "alerts" {
  region             = "us-east-2" # Chatbot API는 서울 리전 미지원, us-west-2는 SCP 차단
  configuration_name = "jammy-alerts-aws"
  iam_role_arn       = aws_iam_role.chatbot_alerts.arn
  slack_team_id      = var.slack_team_id
  slack_channel_id   = var.slack_channel_id
  sns_topic_arns     = [aws_sns_topic.alerts.arn]

  # 가드레일 = 채널에서 할 수 있는 최대 권한. 읽기 전용으로 상한
  guardrail_policy_arns = ["arn:aws:iam::aws:policy/CloudWatchReadOnlyAccess"]
  logging_level         = "NONE" # 로그 그룹 비용 방지
  tags                  = { Component = "alerts" }
}
