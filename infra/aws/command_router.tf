# 명령 라우터 (#63): 입구 안 HAProxy 옆 앱. lease 확인 → 지시 API 전달 / 실패 시 SQS 보관

# 지시 API 받는 곳: 준혁님 답 오기 전에는 빈 값 → 라우터를 띄우지 않음
variable "instruction_api_url" {
  type    = string
  default = "http://10.11.10.2:30080/v1/instructions"
}

variable "epoch_header" {
  type    = string
  default = "X-Jammy-Lease-Epoch"
}

resource "aws_ssm_parameter" "router_code" {
  name  = "/jammy/edge/command-router-py"
  type  = "String"
  tier  = "Advanced" # 4KB 초과 대비 (최대 8KB, 유료)
  value = file("${path.module}/files/command_router.py")
  tags  = { Name = "jammy-edge-command-router-py", Component = "edge" }
}

# systemd EnvironmentFile 형식 (비밀값 없음)
resource "aws_ssm_parameter" "router_env" {
  name = "/jammy/edge/command-router-env"
  type = "String"
  tier = "Standard"
  value = join("\n", [
    "AWS_REGION=ap-northeast-2",
    "LEASE_TABLE=${aws_dynamodb_table.lease.name}",
    "LEASE_ID=db-primary",
    "FORWARD_HOLDER=A",
    "TARGET_URL=${var.instruction_api_url}",
    "EPOCH_HEADER=${var.epoch_header}",
    "QUEUE_URL=${aws_sqs_queue.commands.url}",
    "FORWARD_TIMEOUT=3",
    "PORT=8081",
  ])
  tags = { Name = "jammy-edge-command-router-env", Component = "edge" }
}

# lease 읽기(db-primary만) + 본 큐 넣기만
resource "aws_iam_role_policy" "edge_command_router" {
  name = "edge-command-router"
  role = aws_iam_role.edge.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "ReadLease"
        Effect    = "Allow"
        Action    = "dynamodb:GetItem"
        Resource  = aws_dynamodb_table.lease.arn
        Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["db-primary"] } }
      },
      {
        Sid      = "SendCommand"
        Effect   = "Allow"
        Action   = "sqs:SendMessage"
        Resource = aws_sqs_queue.commands.arn
      },
    ]
  })
}
