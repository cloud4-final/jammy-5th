# 포털 정산 리포트·B1 Airflow 읽기 전용 역할 (#131)
# 신뢰: 같은 trust anchor(jammy-sites) + 인증서 CN이 역할 키와 같을 때만

variable "b1_ops_prefix" {
  description = "B1 Airflow 운영 마감 사본 경로 (예: jammy-meter/jammy-a/xxx/). 빈 값이면 시험 경로만"
  type        = string
  default     = ""

  validation {
    condition = var.b1_ops_prefix == "" || (
      startswith(var.b1_ops_prefix, "jammy-meter/jammy-a/") && # archiver-a 쓰기 범위 밖이면 사본이 있을 수 없음
      endswith(var.b1_ops_prefix, "/") &&
      !startswith("jammy-meter/jammy-a/recovery-test/mwgl-25/", var.b1_ops_prefix)
    )
    error_message = "b1_ops_prefix는 jammy-meter/jammy-a/ 아래(archiver-a 쓰기 범위)여야 하고, /로 끝나야 하며, 시험 경로를 포함하는 상위 경로면 안 된다."
  }
}

locals {
  portal_prefix = "portal-reports/settlement/"
  b1_read_prefixes = compact([
    "jammy-meter/jammy-a/recovery-test/mwgl-25/",
    var.b1_ops_prefix,
  ])

  # 키 = 인증서 CN, 값 = 역할 이름
  data_roles = {
    "portal-writer-a"   = "jammy-portal-writer-a"
    "portal-reader-b"   = "jammy-portal-reader-b"
    "airflow-reader-b1" = "jammy-airflow-reader-b1"
  }

  # 역할별 읽기 경로 (writer는 읽기 없음)
  read_prefixes = {
    "portal-reader-b"   = [local.portal_prefix]
    "airflow-reader-b1" = local.b1_read_prefixes
  }
}

data "aws_iam_policy_document" "data_role_trust" {
  for_each = local.data_roles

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
      values   = [each.key]
    }
  }
}

resource "aws_iam_role" "data_role" {
  for_each           = local.data_roles
  name               = each.value
  assume_role_policy = data.aws_iam_policy_document.data_role_trust[each.key].json
  tags               = { Component = "portal" }
}

# A writer: 정산 리포트 경로에 Put만 (Delete·Get·List 없음, 덮어쓰기는 버전 관리로 이전본 보존)
data "aws_iam_policy_document" "portal_write" {
  statement {
    sid       = "PortalPut"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.this["files"].arn}/${local.portal_prefix}*"]
  }
}

resource "aws_iam_role_policy" "portal_write" {
  name   = "s3-portal-write"
  role   = aws_iam_role.data_role["portal-writer-a"].id
  policy = data.aws_iam_policy_document.portal_write.json
}

# 읽기 역할: 지정 경로 Get + 그 경로 prefix로만 List
data "aws_iam_policy_document" "data_read" {
  for_each = local.read_prefixes

  statement {
    sid       = "ReadObjects"
    actions   = ["s3:GetObject"]
    resources = [for p in each.value : "${aws_s3_bucket.this["files"].arn}/${p}*"]
  }

  statement {
    sid       = "ReadList"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.this["files"].arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = flatten([for p in each.value : [p, "${p}*"]])
    }
  }
}

resource "aws_iam_role_policy" "data_read" {
  for_each = local.read_prefixes
  name     = "s3-read"
  role     = aws_iam_role.data_role[each.key].id
  policy   = data.aws_iam_policy_document.data_read[each.key].json
}
