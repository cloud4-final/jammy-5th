# 명령 라우터 (#63): 입구 안 HAProxy 옆 앱. lease 확인 → 지시 API 전달 / 실패 시 SQS 보관

# 지시 API 받는 곳: 쉼표 목록, 앞에서부터 시도 main → a1 → a2 (#111)
# 이름은 TARGET_URL 유지: 입구 router-apply가 ^TARGET_URL= 로 확인함 (빈 값이면 라우터 정지)
variable "instruction_api_urls" {
  type = list(string)
  default = [
    "http://10.11.10.2:30080/v1/instructions",
    "http://10.11.20.2:30080/v1/instructions",
    "http://10.11.30.2:30080/v1/instructions",
  ]
}

# B 지시 API (#135): lease 주인이 B일 때만 사용, A 목록과 섞지 않음
# cp-b2 jammy-platform-instruction-api NodePort 30080. 빈 목록이면 B 주인일 때 SQS 보관
variable "instruction_api_urls_b" {
  type    = list(string)
  default = ["http://10.21.20.1:30080/v1/instructions"]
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
    "TARGET_URL=${join(",", var.instruction_api_urls)}",
    "TARGET_URL_B=${join(",", var.instruction_api_urls_b)}",
    "EPOCH_HEADER=${var.epoch_header}",
    "QUEUE_URL=${aws_sqs_queue.commands.url}",
    "CONNECT_TIMEOUT=1", # 연결 단계: 거부·초과면 다음 노드
    "FORWARD_TIMEOUT=3", # 응답 대기: 초과면 SQS 보관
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
