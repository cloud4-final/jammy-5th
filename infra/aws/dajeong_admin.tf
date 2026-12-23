# 정다정 임시 관리자 역할: 발표일까지, 동결 예외 (#234)
# 만료 후에는 새로 빌릴 수 없음. 발표 후 이 파일째 삭제
locals {
  dajeong_admin_until = "2026-12-28T15:00:00Z" # 12/29 00:00 KST

  # 삭제·보존 설정 변경을 막을 버킷 (tfstate 버킷은 Terraform 밖에서 만들어 이름으로 지정)
  dajeong_admin_protected_buckets = [
    aws_s3_bucket.this["backup"].arn,
    "arn:aws:s3:::jammy-hybrid-tfstate-2026",
  ]
}

resource "aws_iam_role" "dajeong_admin" {
  name                 = "jammy-dajeong-admin"
  max_session_duration = 3600

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { AWS = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:root" }
      Action    = "sts:AssumeRole"
      Condition = {
        Bool         = { "aws:MultiFactorAuthPresent" = "true" }
        ArnEquals    = { "aws:PrincipalArn" = aws_iam_user.dajeong.arn }
        StringEquals = { "sts:RoleSessionName" = "$${aws:username}" }
        DateLessThan = { "aws:CurrentTime" = local.dajeong_admin_until }
      }
    }]
  })

  tags = { Component = "temp-admin" }
}

resource "aws_iam_role_policy_attachment" "dajeong_admin" {
  role       = aws_iam_role.dajeong_admin.name
  policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"
}

# 명시적 Deny는 AdministratorAccess보다 우선
resource "aws_iam_role_policy" "dajeong_admin_protect_buckets" {
  name = "deny-protected-bucket-loss"
  role = aws_iam_role.dajeong_admin.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # tfstate는 본체 키만 (versions.tf backend key). 잠금 파일 .tflock은 지울 수 있어야 해서 끝에 * 금지
        Sid    = "DenyObjectDelete"
        Effect = "Deny"
        Action = "s3:DeleteObject"
        Resource = [
          "${aws_s3_bucket.this["backup"].arn}/*",
          "arn:aws:s3:::jammy-hybrid-tfstate-2026/aws/terraform.tfstate",
        ]
      },
      {
        # 버전 삭제는 두 버킷 전체 (잠금 파일 포함)
        Sid      = "DenyObjectVersionDelete"
        Effect   = "Deny"
        Action   = "s3:DeleteObjectVersion"
        Resource = [for arn in local.dajeong_admin_protected_buckets : "${arn}/*"]
      },
      {
        # PutLifecycleConfiguration이 수명 주기 삭제도 포함
        Sid      = "DenyBucketDeleteAndRetention"
        Effect   = "Deny"
        Action   = ["s3:DeleteBucket", "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration"]
        Resource = local.dajeong_admin_protected_buckets
      },
    ]
  })
}

# 그룹이 아닌 본인에게만 입장권
resource "aws_iam_user_policy" "dajeong_assume_admin" {
  name = "assume-dajeong-admin"
  user = aws_iam_user.dajeong.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "sts:AssumeRole"
      Resource = aws_iam_role.dajeong_admin.arn
    }]
  })
}
