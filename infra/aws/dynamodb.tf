resource "aws_dynamodb_table" "lease" {
  name         = "jammy-lease"
  billing_mode = "PAY_PER_REQUEST" # 온디맨드: 쓴 만큼만 과금
  hash_key     = "lease_id"

  attribute {
    name = "lease_id"
    type = "S"
  }

  # expires_at에 TTL 기능은 켜지 않음 (만료 시 아이템 삭제됨)
  deletion_protection_enabled = false # 8주차 destroy 리허설 대상

  tags = {
    Component = "lease"
  }
}

# lease 역할을 빌릴 수 있는 사람 명단 (실제 통제는 신뢰 정책에서) (#159)
locals {
  lease_operator_principals = [
    "arn:aws:iam::${data.aws_caller_identity.current.account_id}:user/seokhyun",
    aws_iam_user.hyeonseo.arn,
    aws_iam_user.dajeong.arn, # (#234)
  ]
}

# 문지기: 명단에 있는 사람 + MFA + 세션 이름 = 본인 이름
resource "aws_iam_role" "lease_operator" {
  name                 = "jammy-lease-operator"
  max_session_duration = 3600 # 빌린 권한은 최대 1시간

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "sts:AssumeRole"
      Condition = {
        Bool         = { "aws:MultiFactorAuthPresent" = "true" }
        ArnEquals    = { "aws:PrincipalArn" = local.lease_operator_principals }
        StringEquals = { "sts:RoleSessionName" = "$${aws:username}" } # CloudTrail에 누가 썼는지 남김
      }
    }]
  })

  tags = { Component = "lease" }
}

# 역할 권한: lease 테이블만
resource "aws_iam_role_policy" "lease_operator" {
  name = "lease-takeover"
  role = aws_iam_role.lease_operator.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["dynamodb:GetItem", "dynamodb:UpdateItem"] # PutItem 제거: 통째 덮어쓰기 차단
      Resource = aws_dynamodb_table.lease.arn
      Condition = {
        # db-primary 키만 읽기·쓰기
        "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["db-primary"] }
      }
    }]
  })
}

# 현서님 사용자: 액세스 키·로그인 프로필은 콘솔/CLI로 따로 발급 (tfstate에 비밀값 금지)
resource "aws_iam_user" "hyeonseo" {
  name = "jammy-hyeonseo"
  path = "/human/"
  tags = { Component = "lease" }
}

resource "aws_iam_group" "lease_operators" {
  name = "jammy-lease-operators"
  path = "/human/"
}

resource "aws_iam_user_group_membership" "hyeonseo" {
  user   = aws_iam_user.hyeonseo.name
  groups = [aws_iam_group.lease_operators.name]
}

# 입장권 + 본인 MFA 등록만
resource "aws_iam_group_policy" "lease_operators" {
  name  = "assume-lease-operator"
  group = aws_iam_group.lease_operators.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "sts:AssumeRole"
        Resource = aws_iam_role.lease_operator.arn
      },
      {
        Sid    = "SelfMfaRead"
        Effect = "Allow"
        Action = "iam:ListMFADevices"
        Resource = [
          "arn:aws:iam::${data.aws_caller_identity.current.account_id}:mfa/$${aws:username}",
          "arn:aws:iam::${data.aws_caller_identity.current.account_id}:user/human/$${aws:username}",
        ]
      },
      {
        # 등록 기간만 허용. 키 유출 시 MFA 추가 등록 방지
        Sid    = "SelfMfaSetup"
        Effect = "Allow"
        Action = ["iam:CreateVirtualMFADevice", "iam:EnableMFADevice", "iam:DeleteVirtualMFADevice"]
        Resource = [
          "arn:aws:iam::${data.aws_caller_identity.current.account_id}:mfa/$${aws:username}",
          "arn:aws:iam::${data.aws_caller_identity.current.account_id}:user/human/$${aws:username}",
        ]
        Condition = { DateLessThan = { "aws:CurrentTime" = "2026-12-18T00:00:00+09:00" } }
      },
    ]
  })
}
