# pgBackRest 암호 보관 (#82) — 값은 Terraform 밖: 현서님이 이 역할로 직접 Put
locals {
  cipher_param_prefix = "/jammy/pgbackrest"
  hyunseo_account_id  = "822901816653" # 현서님 계정 (계정 간 접근)
}

data "aws_caller_identity" "cipher" {}

resource "aws_iam_role" "pgbackrest_cipher" {
  name = "jammy-pgbackrest-cipher"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${local.hyunseo_account_id}:user/max" }
      Action    = "sts:AssumeRole"
    }]
  })
  tags = { Component = "backup" }
}

resource "aws_iam_role_policy" "pgbackrest_cipher" {
  name = "cipher-pass-put-get"
  role = aws_iam_role.pgbackrest_cipher.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["ssm:PutParameter", "ssm:GetParameter"]
      Resource = [
        "arn:aws:ssm:ap-northeast-2:${data.aws_caller_identity.cipher.account_id}:parameter${local.cipher_param_prefix}/cipher-pass",
        "arn:aws:ssm:ap-northeast-2:${data.aws_caller_identity.cipher.account_id}:parameter${local.cipher_param_prefix}/b1-cipher-pass", # B1 백업 암호 (#104)
      ]
    }]
  })
}

# CI plan 역할은 암호를 읽지 못하게 (oidc.tf deny-backup-object-read와 같은 방식)
resource "aws_iam_role_policy" "gha_plan_deny_cipher_read" {
  name = "deny-pgbackrest-cipher-read"
  role = aws_iam_role.gha_plan.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "DenyCipherParamRead"
        Effect   = "Deny"
        Action   = ["ssm:GetParameter", "ssm:GetParameters", "ssm:GetParameterHistory"]
        Resource = "arn:aws:ssm:ap-northeast-2:${data.aws_caller_identity.cipher.account_id}:parameter${local.cipher_param_prefix}/*"
      },
      {
        Sid      = "DenyParamReadByPath"
        Effect   = "Deny"
        Action   = "ssm:GetParametersByPath"
        Resource = "*"
      }
    ]
  })
}
