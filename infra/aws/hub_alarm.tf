# 허브 상태 검사 실패 → jammy-alerts (이메일 + Slack) (#95)
resource "aws_cloudwatch_metric_alarm" "hub_status_check" {
  alarm_name        = "jammy-hub-status-check"
  alarm_description = "허브 EC2 상태 검사 실패 또는 지표 없음(정지·삭제). A-B 복제·Garage 443 경로 확인 (#95)"

  namespace   = "AWS/EC2"
  metric_name = "StatusCheckFailed"
  dimensions = {
    InstanceId = aws_instance.hub.id # 허브가 교체되면 대상도 따라 바뀜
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

  tags = {
    Component = "hub"
  }
}
