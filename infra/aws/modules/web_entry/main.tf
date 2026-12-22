terraform {
  required_providers {
    aws = {
      source                = "hashicorp/aws"
      configuration_aliases = [aws.useast1]
    }
  }
}

variable "function_name" { type = string }
variable "domain" { type = string }
variable "zone_id" { type = string }

resource "aws_acm_certificate" "viewer" {
  count             = var.domain == null ? 0 : 1
  provider          = aws.useast1
  domain_name       = var.domain
  validation_method = "DNS"

  lifecycle { create_before_destroy = true }
}

resource "aws_route53_record" "validation" {
  count   = var.domain == null ? 0 : 1
  zone_id = var.zone_id
  name    = one(aws_acm_certificate.viewer[0].domain_validation_options).resource_record_name
  type    = one(aws_acm_certificate.viewer[0].domain_validation_options).resource_record_type
  records = [one(aws_acm_certificate.viewer[0].domain_validation_options).resource_record_value]
  ttl     = 300
}

resource "aws_acm_certificate_validation" "viewer" {
  count                   = var.domain == null ? 0 : 1
  provider                = aws.useast1
  certificate_arn         = aws_acm_certificate.viewer[0].arn
  validation_record_fqdns = [aws_route53_record.validation[0].fqdn]
}

resource "aws_lambda_function_url" "origin" {
  function_name      = var.function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "url" {
  statement_id           = "AllowFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = var.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "via_url" {
  statement_id             = "AllowInvokeViaFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = var.function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_cloudfront_distribution" "viewer" {
  enabled         = true
  is_ipv6_enabled = true
  aliases         = var.domain == null ? [] : [var.domain]
  price_class     = "PriceClass_200"

  origin {
    origin_id   = "lambda"
    domain_name = trimsuffix(trimprefix(aws_lambda_function_url.origin.function_url, "https://"), "/")

    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }

  default_cache_behavior {
    target_origin_id         = "lambda"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    origin_request_policy_id = "b689b0a8-53d0-40ab-baf2-68738e2966ac"
  }

  restrictions {
    geo_restriction { restriction_type = "none" }
  }

  viewer_certificate {
    cloudfront_default_certificate = var.domain == null
    acm_certificate_arn            = try(aws_acm_certificate_validation.viewer[0].certificate_arn, null)
    ssl_support_method             = var.domain == null ? null : "sni-only"
    minimum_protocol_version       = var.domain == null ? null : "TLSv1.2_2021"
  }

  depends_on = [aws_lambda_permission.url, aws_lambda_permission.via_url]
}

resource "aws_route53_record" "viewer" {
  for_each = var.domain == null ? toset([]) : toset(["A", "AAAA"])
  zone_id  = var.zone_id
  name     = var.domain
  type     = each.key

  alias {
    name                   = aws_cloudfront_distribution.viewer.domain_name
    zone_id                = aws_cloudfront_distribution.viewer.hosted_zone_id
    evaluate_target_health = false
  }
}

output "viewer_origin" {
  value = "https://${coalesce(var.domain, aws_cloudfront_distribution.viewer.domain_name)}"
}
