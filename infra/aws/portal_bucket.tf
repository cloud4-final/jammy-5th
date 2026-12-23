variable "portal_foundation_enabled" {
  type    = bool
  default = false
}

variable "portal_tenant_ids" {
  type    = set(string)
  default = []

  validation {
    condition     = alltrue([for id in var.portal_tenant_ids : can(regex("^[a-zA-Z0-9][a-zA-Z0-9_.-]*$", id))])
    error_message = "Each tenant must be one S3 key segment."
  }
}

variable "portal_plants_enabled" {
  type    = bool
  default = false
}

locals {
  portal_bucket_name = "jammy-hybrid-portal-2026"
  portal_web_secrets = var.portal_foundation_enabled ? toset(concat(
    ["portal-users"], var.portal_plants_enabled ? ["portal-plants"] : []
  )) : toset([])
}

resource "aws_s3_bucket" "portal" {
  count  = var.portal_foundation_enabled ? 1 : 0
  bucket = local.portal_bucket_name
}

resource "aws_s3_bucket_public_access_block" "portal" {
  count                   = var.portal_foundation_enabled ? 1 : 0
  bucket                  = aws_s3_bucket.portal[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "portal" {
  count  = var.portal_foundation_enabled ? 1 : 0
  bucket = aws_s3_bucket.portal[0].id
  rule { object_ownership = "BucketOwnerEnforced" }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "portal" {
  count  = var.portal_foundation_enabled ? 1 : 0
  bucket = aws_s3_bucket.portal[0].id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "portal_history" {
  count  = var.portal_foundation_enabled && length(var.portal_tenant_ids) > 0 ? 1 : 0
  bucket = aws_s3_bucket.portal[0].id

  dynamic "rule" {
    for_each = var.portal_tenant_ids

    content {
      id     = "history-${rule.key}"
      status = "Enabled"
      filter { prefix = "portal/${rule.key}/1m/" }
      expiration { days = 7 }
    }
  }
}

resource "aws_secretsmanager_secret" "portal_web" {
  for_each = local.portal_web_secrets
  name     = "jammy/${each.key}"
}
