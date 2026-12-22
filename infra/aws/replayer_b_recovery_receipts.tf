# B→A 복구 실행기: 기존 B Job 역할로 복구 계획과 완료 영수증을 보존한다.
locals {
  replayer_b_recovery_records = [
    "${aws_s3_bucket.this["backup"].arn}/recovery/b-to-a/*/plan-*.json",
    "${aws_s3_bucket.this["backup"].arn}/recovery/b-to-a/*/receipt-*.json",
  ]
}

data "aws_iam_policy_document" "replayer_b_recovery_records" {
  statement {
    sid       = "ReadRecoveryRecords"
    actions   = ["s3:GetObject"]
    resources = local.replayer_b_recovery_records
  }

  statement {
    sid       = "CreateRecoveryRecords"
    actions   = ["s3:PutObject"]
    resources = local.replayer_b_recovery_records

    condition {
      test     = "StringEquals"
      variable = "s3:if-none-match"
      values   = ["*"]
    }
  }
}

resource "aws_iam_role_policy" "replayer_b_recovery_records" {
  name   = "recovery-records"
  role   = aws_iam_role.replayer_b.id
  policy = data.aws_iam_policy_document.replayer_b_recovery_records.json
}
