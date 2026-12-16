# edge 2대 상태 경보 → jammy-alerts (이메일 + Slack) (#161)
# W4a에서 edge 1대 7분 정지 무경보 → 허브 경보(#95)와 같은 방식으로 추가

resource "aws_cloudwatch_metric_alarm" "edge_status_check" {
  for_each = local.edges

  alarm_name        = "jammy-edge-${each.key}-status-check"
  alarm_description = "edge-${each.key} EC2 상태 검사 실패 또는 지표 없음(정지·삭제). 입구 HAProxy 경로 확인 (#161)"

  namespace   = "AWS/EC2"
  metric_name = "StatusCheckFailed"
  dimensions = {
    InstanceId = aws_instance.edge[each.key].id
  }

  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "breaching" # 정지·삭제로 지표가 없을 때도 ALARM

  alarm_actions = [aws_sns_topic.alerts.arn]
  ok_actions    = [aws_sns_topic.alerts.arn]

  tags = { Component = "edge" }
}

# 정지 시작 즉시 알림 (경보는 지표 2분 누락 뒤에야 울림)
resource "aws_cloudwatch_event_rule" "edge_state_change" {
  name        = "jammy-edge-state-change"
  description = "edge EC2 stopping/stopped/terminated 알림 (#161)"
  event_pattern = jsonencode({
    source      = ["aws.ec2"]
    detail-type = ["EC2 Instance State-change Notification"]
    detail = {
      instance-id = [for k in local.edges : aws_instance.edge[k].id]
      state       = ["stopping", "stopped", "terminated"]
    }
  })
  tags = { Component = "edge" }
}

resource "aws_cloudwatch_event_target" "edge_state_change_sns" {
  rule = aws_cloudwatch_event_rule.edge_state_change.name
  arn  = aws_sns_topic.alerts.arn # 원본 이벤트 그대로 → Chatbot이 카드로 표시
}

# 허브 정지 시작 즉시 알림 (#165)
# W1에서 StatusCheckFailed 경보로는 정지 인지에 8분 → edge(#161)와 같은 EventBridge 방식
resource "aws_cloudwatch_event_rule" "hub_state_change" {
  name        = "jammy-hub-state-change"
  description = "허브 EC2 stopping/stopped/shutting-down/terminated 알림 (#165)"
  event_pattern = jsonencode({
    source      = ["aws.ec2"]
    detail-type = ["EC2 Instance State-change Notification"]
    detail = {
      instance-id = [aws_instance.hub.id]
      state       = ["stopping", "stopped", "shutting-down", "terminated"]
    }
  })
  tags = { Component = "hub" }
}

resource "aws_cloudwatch_event_target" "hub_state_change_sns" {
  rule = aws_cloudwatch_event_rule.hub_state_change.name
  arn  = aws_sns_topic.alerts.arn # 원본 이벤트 그대로 → Chatbot이 카드로 표시
}

# 토픽 정책: AWS 기본 정책 문장을 그대로 두고 EventBridge Publish만 추가
data "aws_iam_policy_document" "alerts_topic" {
  policy_id = "__default_policy_ID"

  statement {
    sid    = "__default_statement_ID"
    effect = "Allow"
    principals {
      type        = "AWS"
      identifiers = ["*"]
    }
    actions = [
      "SNS:GetTopicAttributes",
      "SNS:SetTopicAttributes",
      "SNS:AddPermission",
      "SNS:RemovePermission",
      "SNS:DeleteTopic",
      "SNS:Subscribe",
      "SNS:ListSubscriptionsByTopic",
      "SNS:Publish",
    ]
    resources = [aws_sns_topic.alerts.arn]
    condition {
      test     = "StringEquals"
      variable = "AWS:SourceOwner"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }

  statement {
    sid    = "AllowEventBridgeEdgeStateChange"
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.edge_state_change.arn]
    }
  }

  # 기존 문장은 edge 규칙 ARN으로만 제한되어 있어 허브 규칙용 문장을 따로 추가 (#165)
  statement {
    sid    = "AllowEventBridgeHubStateChange"
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.hub_state_change.arn]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.alerts_topic.json
}
