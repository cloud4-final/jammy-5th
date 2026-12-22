# 포털 정산 리포트·B1 Airflow 읽기 전용 역할 (#131)
# 신뢰: 같은 trust anchor(jammy-sites) + 인증서 CN이 역할 키와 같을 때만

variable "b1_ops_prefix" {
  description = "B1 Airflow 운영 마감 사본 경로 (예: jammy-meter/jammy-a/close/). null(기본)이면 시험 경로만, 빈 문자열은 거부"
  type        = string
  default     = "jammy-meter/jammy-a/sealed/" # 다정님 회신 (#131)
  nullable    = true

  validation {
    # null = 아직 값 없음(시험 경로만). Terraform의 ||는 양쪽을 다 계산하므로 null에서 오류가 나지 않게 can/try로 감쌈
    condition = var.b1_ops_prefix == null || (
      # jammy-a 아래(archiver-a 쓰기 범위), 한 단계 이상, /로 끝남, 각 구간은 점으로 시작하지 않음(. .. 빈 구간 거부)
      can(regex("^jammy-meter/jammy-a/([A-Za-z0-9_-][A-Za-z0-9._-]*/)+$", var.b1_ops_prefix)) &&
      # 시험 경로와 겹치지 않음(상위·같음·하위 모두 거부)
      try(!startswith("jammy-meter/jammy-a/recovery-test/mwgl-25/", var.b1_ops_prefix) &&
      !startswith(var.b1_ops_prefix, "jammy-meter/jammy-a/recovery-test/mwgl-25/"), false)
    )
    error_message = "b1_ops_prefix는 jammy-meter/jammy-a/ 아래 한 단계 이상의 경로로 /로 끝나야 하고(빈 문자열·.·..·빈 구간 불가), 시험 경로(jammy-meter/jammy-a/recovery-test/mwgl-25/)의 상위·하위·같은 경로면 안 된다. 값이 없으면 지정하지 않는다(null)."
  }
}

variable "b1_b_archive_hours" {
  description = "B1 Airflow가 AWS에서 읽을 B 태양광 원본의 UTC 시간 목록 (YYYY-MM-DDTHH)."
  type        = set(string)
  default = [
    "2026-12-19T03", # B 사본 첫 시험, 동결 예외 (#207)
    "2026-12-22T04", # 합동시험 (#230)
    "2026-12-22T05", # 합동시험 (#230)
    "2026-12-22T06", # 합동시험 연장 (#230)
  ]
  nullable = false

  validation {
    condition = alltrue([
      for hour in var.b1_b_archive_hours :
      can(regex("^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3])$", hour)) &&
      !try(startswith(hour, "0000-"), true) &&
      can(timeadd("${hour}:00:00Z", "0s"))
    ])
    error_message = "b1_b_archive_hours에는 실제 UTC 날짜와 00~23시를 YYYY-MM-DDTHH 형식으로 지정해야 한다."
  }
}

locals {
  portal_prefix = "portal-reports/settlement/"
  b1_b_archive_prefixes = [
    for hour in sort(tolist(var.b1_b_archive_hours)) :
    "jammy-meter/jammy-b/raw/profile=solar/dt=${substr(hour, 0, 10)}/hour=${substr(hour, 11, 2)}/"
  ]
  b1_read_prefixes = concat(
    compact(["jammy-meter/jammy-a/recovery-test/mwgl-25/", var.b1_ops_prefix]),
    local.b1_b_archive_prefixes,
  )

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
