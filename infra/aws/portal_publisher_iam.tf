data "aws_iam_policy_document" "portal_publisher_trust" {
  for_each = var.portal_foundation_enabled ? local.sites : toset([])

  statement {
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
      values   = ["portal-publisher-${each.key}"]
    }
  }
}

resource "aws_iam_role" "portal_publisher" {
  for_each           = data.aws_iam_policy_document.portal_publisher_trust
  name               = "jammy-portal-publisher-${each.key}"
  assume_role_policy = each.value.json
}

resource "aws_iam_role_policy" "portal_publisher" {
  for_each = aws_iam_role.portal_publisher
  name     = "publish-portal"
  role     = each.value.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow", Action = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.portal[0].arn}/portal/*"
      },
      {
        Effect = "Allow", Action = "s3:ListBucket", Resource = aws_s3_bucket.portal[0].arn
      },
      {
        Effect    = "Allow", Action = "dynamodb:GetItem", Resource = aws_dynamodb_table.lease.arn
        Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["db-primary"] } }
      }
    ]
  })
}

resource "aws_rolesanywhere_profile" "portal_publisher" {
  count            = var.portal_foundation_enabled ? 1 : 0
  name             = "jammy-portal-publisher"
  enabled          = true
  role_arns        = [for role in aws_iam_role.portal_publisher : role.arn]
  duration_seconds = 3600
}

output "portal_publisher_role_arns" {
  value = { for site, role in aws_iam_role.portal_publisher : site => role.arn }
}

output "portal_publisher_profile_arn" {
  value = try(aws_rolesanywhere_profile.portal_publisher[0].arn, null)
}
