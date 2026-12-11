# 계량 원본 백업 (#106, #113): archiver 역할 → files 버킷 jammy-meter/jammy-<거점>/ 아래만
# SSE-S3(AES256)라 KMS 권한 불필요
locals {
  meter_prefix = { for s in local.sites : s => "jammy-meter/jammy-${s}/" }
}

data "aws_iam_policy_document" "site_meter" {
  for_each = local.sites

  # 자기 경로 객체 올리기·받기·멀티파트 중단
  statement {
    sid       = "MeterObjects"
    actions   = ["s3:PutObject", "s3:AbortMultipartUpload", "s3:GetObject"]
    resources = ["${aws_s3_bucket.this["files"].arn}/${local.meter_prefix[each.key]}*"]
  }

  # 목록은 자기 경로 prefix로 조회할 때만
  statement {
    sid       = "MeterList"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.this["files"].arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = [local.meter_prefix[each.key], "${local.meter_prefix[each.key]}*"]
    }
  }
}

resource "aws_iam_role_policy" "site_meter" {
  for_each = local.sites
  name     = "s3-meter-upload"
  role     = aws_iam_role.archiver[each.key].id
  policy   = data.aws_iam_policy_document.site_meter[each.key].json
}
