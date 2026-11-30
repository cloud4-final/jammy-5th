# 명령 보관 큐: lease 만료·전달 실패 시 명령 라우터가 넣고, lease 주인 dispatcher가 꺼냄 (#60)

resource "aws_sqs_queue" "commands_dlq" {
  name                      = "jammy-commands-dlq.fifo"
  fifo_queue                = true
  message_retention_seconds = 86400 # 1일: 실패 원인 확인용
  sqs_managed_sse_enabled   = true
  tags                      = { Component = "commands" }
}

resource "aws_sqs_queue" "commands" {
  name                        = "jammy-commands.fifo"
  fifo_queue                  = true
  content_based_deduplication = false # 중복 방지 ID는 라우터가 command_id로 지정
  message_retention_seconds   = 3600  # 상한선. 실제 폐기는 dispatcher가 valid_until로
  visibility_timeout_seconds  = 30
  receive_wait_time_seconds   = 20 # 롱 폴링
  sqs_managed_sse_enabled     = true
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.commands_dlq.arn
    maxReceiveCount     = 3
  })
  tags = { Component = "commands" }
}

# DLQ는 commands 큐에서 오는 메시지만 받음
resource "aws_sqs_queue_redrive_allow_policy" "commands_dlq" {
  queue_url = aws_sqs_queue.commands_dlq.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.commands.arn]
  })
}

# 거점 역할: 본 큐에서 꺼내기·삭제만 (넣기 없음)
data "aws_iam_policy_document" "site_sqs" {
  statement {
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.commands.arn]
  }
}

resource "aws_iam_role_policy" "site_sqs" {
  for_each = local.sites
  name     = "sqs-commands-consume"
  role     = aws_iam_role.site[each.key].id
  policy   = data.aws_iam_policy_document.site_sqs.json
}
