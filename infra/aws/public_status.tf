variable "public_status_enabled" {
  type    = bool
  default = false
}

locals {
  public_status_name = "jammy-public-status"
  public_status_key  = "public/status.json"
}

data "archive_file" "public_status" {
  count       = var.public_status_enabled ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/public_status/handler.py"
  output_path = "${path.module}/build/public-status.zip"
}

resource "aws_cloudwatch_log_group" "public_status" {
  count             = var.public_status_enabled ? 1 : 0
  name              = "/aws/lambda/${local.public_status_name}"
  retention_in_days = 30
}

resource "aws_iam_role" "public_status" {
  count = var.public_status_enabled ? 1 : 0
  name  = local.public_status_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "public_status" {
  count = var.public_status_enabled ? 1 : 0
  name  = "publish-status"
  role  = aws_iam_role.public_status[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow", Action = "dynamodb:GetItem", Resource = aws_dynamodb_table.lease.arn
        Condition = { "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = ["db-primary"] } }
      },
      {
        Effect = "Allow", Action = ["cloudwatch:GetMetricStatistics"], Resource = "*"
      },
      {
        Effect   = "Allow", Action = "s3:GetObject"
        Resource = [for tenant in var.portal_tenant_ids : "${aws_s3_bucket.portal[0].arn}/portal/${tenant}/latest.json"]
      },
      {
        Effect   = "Allow", Action = "s3:PutObject"
        Resource = "${aws_s3_bucket.portal[0].arn}/${local.public_status_key}"
      },
      {
        Effect   = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.public_status[0].arn}:log-stream:*"
      }
    ]
  })
}

resource "aws_lambda_function" "public_status" {
  count                          = var.public_status_enabled ? 1 : 0
  function_name                  = local.public_status_name
  role                           = aws_iam_role.public_status[0].arn
  runtime                        = "python3.13"
  handler                        = "handler.handler"
  architectures                  = ["arm64"]
  filename                       = data.archive_file.public_status[0].output_path
  source_code_hash               = data.archive_file.public_status[0].output_base64sha256
  timeout                        = 50
  reserved_concurrent_executions = 1

  environment {
    variables = {
      LEASE_TABLE    = aws_dynamodb_table.lease.name
      STATUS_BUCKET  = local.portal_bucket_name
      STATUS_TENANTS = jsonencode(sort(tolist(var.portal_tenant_ids)))
    }
  }

  lifecycle {
    precondition {
      condition     = var.portal_foundation_enabled && length(var.portal_tenant_ids) > 0
      error_message = "Enable portal_foundation_enabled and enumerate the complete public status tenant set."
    }
  }

  depends_on = [aws_iam_role_policy.public_status]
}

resource "aws_cloudwatch_event_rule" "public_status" {
  count               = var.public_status_enabled ? 1 : 0
  name                = local.public_status_name
  schedule_expression = "rate(1 minute)"
}

resource "aws_lambda_permission" "public_status" {
  count         = var.public_status_enabled ? 1 : 0
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.public_status[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.public_status[0].arn
}

resource "aws_cloudwatch_event_target" "public_status" {
  count      = var.public_status_enabled ? 1 : 0
  rule       = aws_cloudwatch_event_rule.public_status[0].name
  arn        = aws_lambda_function.public_status[0].arn
  depends_on = [aws_lambda_permission.public_status]
}

resource "aws_cloudfront_origin_access_control" "public_status" {
  count                             = var.public_status_enabled ? 1 : 0
  name                              = local.public_status_name
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

resource "aws_cloudfront_cache_policy" "public_status" {
  count       = var.public_status_enabled ? 1 : 0
  name        = local.public_status_name
  min_ttl     = 0
  default_ttl = 30
  max_ttl     = 30

  parameters_in_cache_key_and_forwarded_to_origin {
    cookies_config { cookie_behavior = "none" }
    headers_config { header_behavior = "none" }
    query_strings_config { query_string_behavior = "none" }
    enable_accept_encoding_gzip = true
  }
}

resource "aws_cloudfront_distribution" "public_status" {
  count               = var.public_status_enabled ? 1 : 0
  enabled             = true
  is_ipv6_enabled     = true
  default_root_object = local.public_status_key
  price_class         = "PriceClass_200"

  origin {
    origin_id                = "status"
    domain_name              = aws_s3_bucket.portal[0].bucket_regional_domain_name
    origin_access_control_id = aws_cloudfront_origin_access_control.public_status[0].id
  }

  default_cache_behavior {
    target_origin_id       = "status"
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    cache_policy_id        = aws_cloudfront_cache_policy.public_status[0].id
    compress               = true
  }

  restrictions {
    geo_restriction { restriction_type = "none" }
  }

  viewer_certificate { cloudfront_default_certificate = true }
}

resource "aws_s3_bucket_policy" "public_status" {
  count  = var.public_status_enabled ? 1 : 0
  bucket = aws_s3_bucket.portal[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "s3:GetObject"
      Resource  = "${aws_s3_bucket.portal[0].arn}/${local.public_status_key}"
      Principal = { Service = "cloudfront.amazonaws.com" }
      Condition = { StringEquals = { "AWS:SourceArn" = aws_cloudfront_distribution.public_status[0].arn } }
    }]
  })

  depends_on = [aws_s3_bucket_public_access_block.portal]
}

output "public_status_url" {
  value = var.public_status_enabled ? "https://${aws_cloudfront_distribution.public_status[0].domain_name}/${local.public_status_key}" : null
}
