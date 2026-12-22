variable "operator_ui_secrets_enabled" {
  type    = bool
  default = false
}

variable "operator_ui_enabled" {
  type    = bool
  default = false
}

variable "operator_ui_public_enabled" {
  type    = bool
  default = false
}

variable "operator_ui_writes_enabled" {
  type    = bool
  default = false
}

variable "operator_custom_domain" {
  type    = bool
  default = false
}

variable "operator_ui_viewer_origin" {
  type    = string
  default = ""

  validation {
    condition     = var.operator_ui_viewer_origin == "" || can(regex("^https://[a-zA-Z0-9.-]+$", var.operator_ui_viewer_origin))
    error_message = "The viewer origin must be an HTTPS origin without a path."
  }
}

variable "operator_ui_reserved_concurrency" {
  type    = number
  default = -1

  validation {
    condition     = var.operator_ui_reserved_concurrency >= -1
    error_message = "operator_ui_reserved_concurrency must be -1 (unreserved) or a non-negative number."
  }
}

locals {
  operator_ui_name       = "jammy-operator-ui"
  operator_snapshot_name = "jammy-operator-snapshot"
  dashboard_key          = "snapshot/dashboard.json"
  dashboard_edge_origin  = "http://edge.jammy.internal:8082"
  dashboard_origin       = var.operator_custom_domain ? "https://ops.${var.domain_name}" : var.operator_ui_viewer_origin
  operator_functions = var.operator_ui_enabled ? {
    ui       = local.operator_ui_name
    snapshot = local.operator_snapshot_name
  } : {}
}

resource "terraform_data" "operator_ui_prerequisites" {
  lifecycle {
    precondition {
      condition     = !var.operator_ui_enabled || (var.portal_foundation_enabled && var.operator_ui_secrets_enabled)
      error_message = "Enable the bucket and dashboard secret names and populate the secrets before enabling operator_ui_enabled."
    }

    precondition {
      condition     = !var.operator_ui_public_enabled || var.operator_ui_enabled
      error_message = "Verify operator_ui_enabled privately before creating the public URL."
    }

    precondition {
      condition     = !var.operator_ui_writes_enabled || (var.operator_ui_public_enabled && local.dashboard_origin != "")
      error_message = "Enable writes only after confirming the public read path and setting its HTTPS viewer origin."
    }
  }
}

resource "aws_secretsmanager_secret" "operator_ui" {
  for_each = var.operator_ui_secrets_enabled ? toset(["dashboard-users", "dashboard-hmac"]) : toset([])
  name     = "jammy/${each.key}"
}

resource "aws_security_group" "operator_ui" {
  count  = var.operator_ui_enabled ? 1 : 0
  name   = local.operator_ui_name
  vpc_id = aws_vpc.main.id
}

resource "aws_security_group" "operator_secrets_endpoint" {
  count  = var.operator_ui_enabled ? 1 : 0
  name   = "${local.operator_ui_name}-secrets"
  vpc_id = aws_vpc.main.id

  ingress {
    protocol        = "tcp"
    from_port       = 443
    to_port         = 443
    security_groups = [aws_security_group.operator_ui[0].id]
  }
}

resource "aws_vpc_endpoint" "operator_s3" {
  count             = var.operator_ui_enabled ? 1 : 0
  vpc_id            = aws_vpc.main.id
  service_name      = "com.amazonaws.ap-northeast-2.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.public.id]
}

resource "aws_vpc_endpoint" "operator_secrets" {
  count               = var.operator_ui_enabled ? 1 : 0
  vpc_id              = aws_vpc.main.id
  service_name        = "com.amazonaws.ap-northeast-2.secretsmanager"
  vpc_endpoint_type   = "Interface"
  private_dns_enabled = true
  subnet_ids          = [for subnet in aws_subnet.public : subnet.id]
  security_group_ids  = [aws_security_group.operator_secrets_endpoint[0].id]
}

resource "aws_vpc_security_group_egress_rule" "operator_s3" {
  count             = var.operator_ui_enabled ? 1 : 0
  security_group_id = aws_security_group.operator_ui[0].id
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  prefix_list_id    = aws_vpc_endpoint.operator_s3[0].prefix_list_id
}

resource "aws_vpc_security_group_egress_rule" "operator_network" {
  for_each                     = var.operator_ui_enabled ? { edge = 8082, secrets = 443 } : {}
  security_group_id            = aws_security_group.operator_ui[0].id
  ip_protocol                  = "tcp"
  from_port                    = each.value
  to_port                      = each.value
  referenced_security_group_id = each.key == "edge" ? aws_security_group.edge.id : aws_security_group.operator_secrets_endpoint[0].id
}

resource "aws_route53_zone" "operator_private" {
  count = var.operator_ui_enabled ? 1 : 0
  name  = "jammy.internal"
  vpc { vpc_id = aws_vpc.main.id }
}

resource "aws_route53_record" "operator_edge" {
  count   = var.operator_ui_enabled ? 1 : 0
  zone_id = aws_route53_zone.operator_private[0].zone_id
  name    = "edge.jammy.internal"
  type    = "A"
  ttl     = 30
  records = [for edge in aws_instance.edge : edge.private_ip]
}

resource "aws_cloudwatch_log_group" "operator_ui" {
  for_each          = local.operator_functions
  name              = "/aws/lambda/${each.value}"
  retention_in_days = 30
}

resource "aws_iam_role" "operator_ui" {
  for_each = local.operator_functions
  name     = each.value
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy_attachment" "operator_ui" {
  for_each   = aws_iam_role.operator_ui
  role       = each.value.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_iam_role_policy" "operator_ui" {
  for_each = aws_iam_role.operator_ui
  name     = "dashboard-data"
  role     = each.value.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow", Action = each.key == "ui" ? "s3:GetObject" : "s3:PutObject"
        Resource = "${aws_s3_bucket.portal[0].arn}/${local.dashboard_key}"
      },
      {
        Effect   = "Allow", Action = "secretsmanager:GetSecretValue"
        Resource = [for k, secret in aws_secretsmanager_secret.operator_ui : secret.arn if each.key == "ui" || k == "dashboard-users"]
      }
    ]
  })
}

data "archive_file" "operator_ui" {
  count       = var.operator_ui_enabled ? 1 : 0
  type        = "zip"
  source_dir  = "${path.module}/build/operator-dashboard"
  output_path = "${path.module}/build/operator-dashboard.zip"
  excludes    = ["SHA256SUMS"]
}

data "archive_file" "snapshot" {
  count       = var.operator_ui_enabled ? 1 : 0
  type        = "zip"
  source_file = "${path.module}/lambda/snapshot/handler.py"
  output_path = "${path.module}/build/snapshot.zip"
}

resource "aws_lambda_function" "operator_ui" {
  count            = var.operator_ui_enabled ? 1 : 0
  function_name    = local.operator_ui_name
  role             = aws_iam_role.operator_ui["ui"].arn
  runtime          = "python3.13"
  handler          = "run.sh"
  architectures    = ["arm64"]
  layers           = [local.web_adapter_arm64]
  filename         = data.archive_file.operator_ui[0].output_path
  source_code_hash = data.archive_file.operator_ui[0].output_base64sha256
  timeout          = 20
  memory_size      = 256

  reserved_concurrent_executions = var.operator_ui_reserved_concurrency

  vpc_config {
    security_group_ids = [aws_security_group.operator_ui[0].id]
    subnet_ids         = [for subnet in aws_subnet.public : subnet.id]
  }

  environment {
    variables = {
      AWS_LAMBDA_EXEC_WRAPPER       = "/opt/bootstrap"
      AWS_LWA_PORT                  = "8080"
      AWS_LWA_ENABLE_COMPRESSION    = "true"
      AWS_LWA_READINESS_CHECK_PATH  = "/healthz"
      HTTP_PORT                     = "8080"
      DASHBOARD_USERS_FILE          = "secretsmanager://jammy/dashboard-users"
      DASHBOARD_HMAC_SECRET         = "secretsmanager://jammy/dashboard-hmac"
      DASHBOARD_READ_URL            = local.dashboard_edge_origin
      DASHBOARD_SNAPSHOT_PREFIX     = "s3://${local.portal_bucket_name}/snapshot/"
      DASHBOARD_PUBLIC_ORIGIN       = local.dashboard_origin
      DASHBOARD_PROXY_WRITE_ENABLED = tostring(var.operator_ui_writes_enabled)
      INSTRUCTION_API_URL           = local.dashboard_edge_origin
    }
  }

  depends_on = [aws_iam_role_policy_attachment.operator_ui, aws_iam_role_policy.operator_ui, aws_cloudwatch_log_group.operator_ui, terraform_data.operator_ui_prerequisites]
}

resource "aws_lambda_function" "snapshot" {
  count                          = var.operator_ui_enabled ? 1 : 0
  function_name                  = local.operator_snapshot_name
  role                           = aws_iam_role.operator_ui["snapshot"].arn
  runtime                        = "python3.13"
  handler                        = "handler.handler"
  architectures                  = ["arm64"]
  filename                       = data.archive_file.snapshot[0].output_path
  source_code_hash               = data.archive_file.snapshot[0].output_base64sha256
  timeout                        = 35
  memory_size                    = 256
  reserved_concurrent_executions = 1

  vpc_config {
    security_group_ids = [aws_security_group.operator_ui[0].id]
    subnet_ids         = [for subnet in aws_subnet.public : subnet.id]
  }

  environment {
    variables = {
      DASHBOARD_USERS_SECRET = aws_secretsmanager_secret.operator_ui["dashboard-users"].arn
      SNAPSHOT_EDGE_IPS      = jsonencode([for edge in aws_instance.edge : edge.private_ip])
      SNAPSHOT_BUCKET        = aws_s3_bucket.portal[0].id
    }
  }

  depends_on = [aws_iam_role_policy_attachment.operator_ui, aws_iam_role_policy.operator_ui, aws_cloudwatch_log_group.operator_ui]
}

resource "aws_cloudwatch_event_rule" "snapshot" {
  count               = var.operator_ui_enabled ? 1 : 0
  name                = local.operator_snapshot_name
  schedule_expression = "rate(1 minute)"
}

resource "aws_lambda_permission" "snapshot" {
  count         = var.operator_ui_enabled ? 1 : 0
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.snapshot[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.snapshot[0].arn
}

resource "aws_cloudwatch_event_target" "snapshot" {
  count      = var.operator_ui_enabled ? 1 : 0
  rule       = aws_cloudwatch_event_rule.snapshot[0].name
  arn        = aws_lambda_function.snapshot[0].arn
  depends_on = [aws_lambda_permission.snapshot]
}

module "operator_ui_entry" {
  count  = var.operator_ui_public_enabled ? 1 : 0
  source = "./modules/web_entry"
  providers = {
    aws         = aws
    aws.useast1 = aws.useast1
  }

  function_name = aws_lambda_function.operator_ui[0].function_name
  domain        = var.operator_custom_domain ? "ops.${var.domain_name}" : null
  zone_id       = aws_route53_zone.main.zone_id
}

output "operator_ui_url" {
  value = try(module.operator_ui_entry[0].viewer_origin, null)
}
