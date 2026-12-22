variable "portal_web_enabled" {
  type    = bool
  default = false
}

variable "portal_custom_domain" {
  type    = bool
  default = false
}

variable "portal_web_reserved_concurrency" {
  type    = number
  default = -1

  validation {
    condition     = var.portal_web_reserved_concurrency >= -1
    error_message = "portal_web_reserved_concurrency must be -1 (unreserved) or a non-negative number."
  }
}

locals {
  portal_web_name   = "jammy-portal-web"
  web_adapter_arm64 = "arn:aws:lambda:ap-northeast-2:753240598075:layer:LambdaAdapterLayerArm64:30"
}

resource "terraform_data" "portal_web_prerequisites" {
  lifecycle {
    precondition {
      condition     = !var.portal_web_enabled || var.portal_foundation_enabled
      error_message = "Enable portal_foundation_enabled and populate the portal secrets before enabling the web entry."
    }
  }
}

data "archive_file" "portal_web" {
  count       = var.portal_web_enabled ? 1 : 0
  type        = "zip"
  source_dir  = "${path.module}/build/portal-web"
  output_path = "${path.module}/build/portal-web.zip"
  excludes    = ["SHA256SUMS"]
}

resource "aws_cloudwatch_log_group" "portal_web" {
  count             = var.portal_web_enabled ? 1 : 0
  name              = "/aws/lambda/${local.portal_web_name}"
  retention_in_days = 30
}

resource "aws_iam_role" "portal_web" {
  count = var.portal_web_enabled ? 1 : 0
  name  = local.portal_web_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "portal_web" {
  count = var.portal_web_enabled ? 1 : 0
  name  = "read-portal"
  role  = aws_iam_role.portal_web[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow", Action = "s3:GetObject"
        Resource = [
          "${aws_s3_bucket.portal[0].arn}/portal/*",
          "${aws_s3_bucket.this["files"].arn}/${local.portal_prefix}*"
        ]
      },
      {
        Effect   = "Allow", Action = "s3:ListBucket"
        Resource = [aws_s3_bucket.portal[0].arn, aws_s3_bucket.this["files"].arn]
      },
      {
        Effect   = "Allow", Action = "secretsmanager:GetSecretValue"
        Resource = [for secret in aws_secretsmanager_secret.portal_web : secret.arn]
      },
      {
        Effect   = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.portal_web[0].arn}:log-stream:*"
      }
    ]
  })
}

resource "aws_lambda_function" "portal_web" {
  count            = var.portal_web_enabled ? 1 : 0
  function_name    = local.portal_web_name
  role             = aws_iam_role.portal_web[0].arn
  runtime          = "python3.13"
  handler          = "run.sh"
  architectures    = ["arm64"]
  layers           = [local.web_adapter_arm64]
  filename         = data.archive_file.portal_web[0].output_path
  source_code_hash = data.archive_file.portal_web[0].output_base64sha256
  memory_size      = 256
  timeout          = 20

  reserved_concurrent_executions = var.portal_web_reserved_concurrency

  environment {
    variables = merge({
      AWS_LAMBDA_EXEC_WRAPPER                                  = "/opt/bootstrap"
      AWS_LWA_PORT                                             = "8080"
      AWS_LWA_ENABLE_COMPRESSION                               = "true"
      AWS_LWA_READINESS_CHECK_PATH                             = "/healthz"
      S3_ENDPOINT                                              = "https://s3.ap-northeast-2.amazonaws.com"
      S3_BUCKET                                                = local.portal_bucket_name
      S3_PREFIX                                                = ""
      PORTAL_PREFIX                                            = "portal"
      PORTAL_REPORTS_BUCKET                                    = aws_s3_bucket.this["files"].id
      PORTAL_REPORTS_PREFIX                                    = local.portal_prefix
      PORTAL_USERS_FILE                                        = "secretsmanager://jammy/portal-users"
      }, var.portal_plants_enabled ? { PORTAL_ASSET_SITES_FILE = "secretsmanager://jammy/portal-plants" } : {}, var.public_status_enabled ? {
      PUBLIC_STATUS_URL                                        = "https://${aws_cloudfront_distribution.public_status[0].domain_name}/${local.public_status_key}"
    } : {})
  }

  depends_on = [aws_iam_role_policy.portal_web, terraform_data.portal_web_prerequisites]
}

module "portal_web_entry" {
  count  = var.portal_web_enabled ? 1 : 0
  source = "./modules/web_entry"
  providers = {
    aws         = aws
    aws.useast1 = aws.useast1
  }

  function_name = aws_lambda_function.portal_web[0].function_name
  domain        = var.portal_custom_domain ? "portal.${var.domain_name}" : null
  zone_id       = aws_route53_zone.main.zone_id
}

output "portal_web_url" {
  value = try(module.portal_web_entry[0].viewer_origin, null)
}
