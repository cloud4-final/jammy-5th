# 재주입 Job 전용 역할 (#147): B 클러스터(jammy/app-b2) Job이 A에 넣기 전 원본 lease 확인
# 신뢰: 기존 trust anchor + 인증서 CN이 replayer-b일 때만 (archiver와 같은 방식)
data "aws_iam_policy_document" "replayer_b_trust" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]
    principals {
      type        = "Service"
      identifiers = ["rolesanywhere.amazonaws.com"]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_rolesanywhere_trust_anchor.sites.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:PrincipalTag/x509Subject/CN"
      values   = ["replayer-b"]
    }
  }
}

resource "aws_iam_role" "replayer_b" {
  name               = "jammy-replayer-b"
  assume_role_policy = data.aws_iam_policy_document.replayer_b_trust.json
  tags               = { Component = "lease" }
}

# 권한: lease 아이템 db-primary 조회만 (테이블 ARN만, 인덱스 제외. Query·Scan·쓰기 없음)
data "aws_iam_policy_document" "replayer_b_lease" {
  statement {
    sid       = "LeaseReadDbPrimary"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.lease.arn]
    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["db-primary"]
    }
  }
}

resource "aws_iam_role_policy" "replayer_b_lease" {
  name   = "lease-read"
  role   = aws_iam_role.replayer_b.id
  policy = data.aws_iam_policy_document.replayer_b_lease.json
}

# 이 역할만 담은 프로필. Job 종료 후 역할·프로필 함께 회수하기 쉽게 jammy-sites와 분리
resource "aws_rolesanywhere_profile" "replayer_b" {
  name             = "jammy-replayer-b"
  enabled          = true
  role_arns        = [aws_iam_role.replayer_b.arn]
  duration_seconds = 3600
  tags             = { Component = "lease" }
}

output "replayer_b_role_arn" {
  value = aws_iam_role.replayer_b.arn
}

output "replayer_b_profile_arn" {
  value = aws_rolesanywhere_profile.replayer_b.arn
}
