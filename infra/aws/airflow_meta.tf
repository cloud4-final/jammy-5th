# airflow-meta/b1 백업·복원 시험용 (#181)
locals {
  airflow_meta_prefix = "airflow-meta/b1/"
  airflow_meta_principals = [
    "arn:aws:iam::${data.aws_caller_identity.current.account_id}:user/seokhyun",
    aws_iam_user.dajeong.arn,
  ]
}

resource "aws_iam_role" "airflow_meta_b1" {
  name                 = "jammy-airflow-meta-b1"
  max_session_duration = 3600

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "sts:AssumeRole"
      Condition = {
        Bool         = { "aws:MultiFactorAuthPresent" = "true" }
        ArnEquals    = { "aws:PrincipalArn" = local.airflow_meta_principals }
        StringEquals = { "sts:RoleSessionName" = "$${aws:username}" }
      }
    }]
  })

  tags = { Component = "airflow-meta" }
}

# 접두어 한정 업로드·버전 지정 회수·목록. 삭제 권한 없음
resource "aws_iam_role_policy" "airflow_meta_b1" {
  name = "airflow-meta-b1-rw"
  role = aws_iam_role.airflow_meta_b1.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ObjectRw"
        Effect   = "Allow"
        Action   = ["s3:PutObject", "s3:GetObject", "s3:GetObjectVersion"]
        Resource = "${aws_s3_bucket.this["backup"].arn}/${local.airflow_meta_prefix}*"
      },
      {
        Sid      = "ListPrefixOnly"
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:ListBucketVersions"]
        Resource = aws_s3_bucket.this["backup"].arn
        Condition = {
          StringLike = { "s3:prefix" = [local.airflow_meta_prefix, "${local.airflow_meta_prefix}*"] }
        }
      },
    ]
  })
}

# 액세스 키는 CLI로 따로 발급 (tfstate에 비밀값 금지)
resource "aws_iam_user" "dajeong" {
  name = "jammy-dajeong"
  path = "/human/"
  tags = { Component = "airflow-meta" }
}

resource "aws_iam_group" "airflow_meta_operators" {
  name = "jammy-airflow-meta-operators"
  path = "/human/"
}

resource "aws_iam_user_group_membership" "dajeong" {
  user = aws_iam_user.dajeong.name
  groups = [
    aws_iam_group.airflow_meta_operators.name,
    aws_iam_group.lease_operators.name, # lease 역할 입장권 (#234)
  ]
}

resource "aws_iam_group_policy" "airflow_meta_operators" {
  name  = "assume-airflow-meta-b1"
  group = aws_iam_group.airflow_meta_operators.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "sts:AssumeRole"
        Resource = aws_iam_role.airflow_meta_b1.arn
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
        # 등록 기간만 허용 (12/23 00:00 KST)
        Sid    = "SelfMfaSetup"
        Effect = "Allow"
        Action = ["iam:CreateVirtualMFADevice", "iam:EnableMFADevice", "iam:DeleteVirtualMFADevice"]
        Resource = [
          "arn:aws:iam::${data.aws_caller_identity.current.account_id}:mfa/$${aws:username}",
          "arn:aws:iam::${data.aws_caller_identity.current.account_id}:user/human/$${aws:username}",
        ]
        Condition = { DateLessThan = { "aws:CurrentTime" = "2026-12-23T00:00:00+09:00" } }
      },
    ]
  })
}
