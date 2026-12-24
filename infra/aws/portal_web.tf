variable "portal_web_enabled" {
  type    = bool
  default = false
}

variable "portal_web_image" {
  type    = string
  default = ""

  validation {
    condition     = var.portal_web_image == "" || can(regex("^ghcr\\.io/cloud4-final/jammy-application/portal-web@sha256:[a-f0-9]{64}$", var.portal_web_image))
    error_message = "portal_web_image must be the portal-web image pinned by sha256 digest."
  }
}

variable "relay_count" {
  type    = number
  default = 1

  validation {
    condition     = contains([1, 2], var.relay_count)
    error_message = "relay_count must be 1 or 2."
  }
}

variable "relay_instance_type" {
  type    = string
  default = "t4g.micro"
}

variable "relay_ami_id" {
  type    = string
  default = "ami-08e4ac0105ca82311"

  validation {
    condition     = can(regex("^ami-[0-9a-f]+$", var.relay_ami_id))
    error_message = "relay_ami_id must start with ami-."
  }
}

locals {
  portal_web_name = "jammy-portal-relay"
  portal_domain   = "portal.${var.domain_name}"
  portal_relays = {
    for zone, host in { a = "portal-origin", c = "portal-origin-c" } :
    zone => "${host}.${var.domain_name}"
    if var.portal_web_enabled && (zone == "a" || var.relay_count == 2)
  }
}

resource "terraform_data" "portal_web_prerequisites" {
  lifecycle {
    precondition {
      condition     = !var.portal_web_enabled || var.portal_foundation_enabled
      error_message = "Enable portal_foundation_enabled and populate the portal secrets before enabling the web entry."
    }

    precondition {
      condition     = !var.portal_web_enabled || var.portal_web_image != ""
      error_message = "Set portal_web_image before enabling the web entry."
    }
  }
}

resource "random_password" "portal_origin" {
  count   = var.portal_web_enabled ? 1 : 0
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "portal_origin_secret" {
  count = var.portal_web_enabled ? 1 : 0
  name  = "/jammy/portal/origin-secret"
  type  = "SecureString"
  value = random_password.portal_origin[0].result
}

resource "aws_ssm_parameter" "portal_relay_image" {
  count = var.portal_web_enabled ? 1 : 0
  name  = "/jammy/portal/relay-image"
  type  = "String"
  value = var.portal_web_image

  depends_on = [terraform_data.portal_web_prerequisites]
}

resource "aws_iam_role" "portal_relay" {
  count              = var.portal_web_enabled ? 1 : 0
  name               = local.portal_web_name
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_instance_profile" "portal_relay" {
  count = var.portal_web_enabled ? 1 : 0
  name  = local.portal_web_name
  role  = aws_iam_role.portal_relay[0].name
}

resource "aws_iam_role_policy" "portal_relay" {
  count = var.portal_web_enabled ? 1 : 0
  name  = "serve-portal"
  role  = aws_iam_role.portal_relay[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow", Action = "s3:GetObject"
        Resource = [
          "${aws_s3_bucket.portal[0].arn}/portal/*",
          "${aws_s3_bucket.portal[0].arn}/public/status.json",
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
        Effect   = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"]
        Resource = [for secret in aws_secretsmanager_secret.portal_origin_tls : secret.arn]
      },
      {
        Effect   = "Allow", Action = "ec2:AssociateAddress"
        Resource = [for eip in aws_eip.portal_relay : "arn:aws:ec2:ap-northeast-2:${data.aws_caller_identity.current.account_id}:elastic-ip/${eip.allocation_id}"]
      },
      {
        Effect = "Allow", Action = "ec2:AssociateAddress"
        Resource = [
          "arn:aws:ec2:ap-northeast-2:${data.aws_caller_identity.current.account_id}:instance/*",
          "arn:aws:ec2:ap-northeast-2:${data.aws_caller_identity.current.account_id}:network-interface/*"
        ]
        Condition = { StringEquals = { "aws:ResourceTag/Role" = "portal-relay" } }
      },
      {
        Effect   = "Allow", Action = "autoscaling:SetInstanceHealth"
        Resource = "arn:aws:autoscaling:ap-northeast-2:${data.aws_caller_identity.current.account_id}:autoScalingGroup:*:autoScalingGroupName/${local.portal_web_name}-*"
      },
      {
        Effect   = "Allow", Action = "ssm:GetParameter"
        Resource = [aws_ssm_parameter.portal_origin_secret[0].arn, aws_ssm_parameter.portal_relay_image[0].arn]
      },
      {
        Effect = "Allow"
        Action = [
          "ssm:UpdateInstanceInformation",
          "ssmmessages:CreateControlChannel",
          "ssmmessages:CreateDataChannel",
          "ssmmessages:OpenControlChannel",
          "ssmmessages:OpenDataChannel",
          "ec2messages:AcknowledgeMessage",
          "ec2messages:DeleteMessage",
          "ec2messages:FailMessage",
          "ec2messages:GetEndpoint",
          "ec2messages:GetMessages",
          "ec2messages:SendReply",
        ]
        Resource = "*"
      },
      {
        Effect   = "Allow", Action = ["route53:ListHostedZones", "route53:GetChange"]
        Resource = "*"
      },
      {
        Effect = "Allow", Action = "route53:ChangeResourceRecordSets", Resource = aws_route53_zone.main.arn
        Condition = {
          "ForAllValues:StringEquals" = {
            "route53:ChangeResourceRecordSetsNormalizedRecordNames" = [for host in local.portal_relays : "_acme-challenge.${host}"]
            "route53:ChangeResourceRecordSetsRecordTypes"           = ["TXT"]
          }
        }
      }
    ]
  })
}

data "aws_ec2_managed_prefix_list" "cloudfront" {
  count = var.portal_web_enabled ? 1 : 0
  name  = "com.amazonaws.global.cloudfront.origin-facing"
}

resource "aws_security_group" "portal_relay" {
  count       = var.portal_web_enabled ? 1 : 0
  name        = local.portal_web_name
  description = "Portal relay: HTTPS from CloudFront only"
  vpc_id      = aws_vpc.main.id

  ingress {
    description     = "HTTPS from CloudFront"
    from_port       = 443
    to_port         = 443
    protocol        = "tcp"
    prefix_list_ids = [data.aws_ec2_managed_prefix_list.cloudfront[0].id]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Name = local.portal_web_name, Component = "portal" }
}

resource "aws_eip" "portal_relay" {
  for_each = local.portal_relays
  domain   = "vpc"
  tags     = { Name = "${local.portal_web_name}-${each.key}-eip", Component = "portal" }
}

resource "aws_secretsmanager_secret" "portal_origin_tls" {
  for_each                = local.portal_relays
  name                    = "jammy/portal-origin-tls-${each.key}"
  recovery_window_in_days = 0
}

resource "aws_launch_template" "portal_relay" {
  for_each               = local.portal_relays
  name                   = "${local.portal_web_name}-${each.key}"
  image_id               = var.relay_ami_id
  instance_type          = var.relay_instance_type
  update_default_version = true

  instance_initiated_shutdown_behavior = "terminate"

  iam_instance_profile { name = aws_iam_instance_profile.portal_relay[0].name }

  network_interfaces {
    associate_public_ip_address = true
    security_groups             = [aws_security_group.portal_relay[0].id]
  }

  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      volume_size = 8
      volume_type = "gp3"
      encrypted   = true
    }
  }

  credit_specification { cpu_credits = "standard" }

  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }

  dynamic "tag_specifications" {
    for_each = toset(["instance", "volume", "network-interface"])

    content {
      resource_type = tag_specifications.key
      tags = {
        Name      = "${local.portal_web_name}-${each.key}"
        Role      = "portal-relay"
        Component = "portal"
        Project   = "jammy"
        Part      = "aws"
        Owner     = "hong"
        ManagedBy = "terraform"
      }
    }
  }

  user_data = base64encode(templatefile("${path.module}/userdata/portal-relay.sh.tftpl", {
    host          = each.value
    viewer_host   = local.portal_domain
    email         = var.alert_email
    allocation_id = aws_eip.portal_relay[each.key].allocation_id
    tls_secret    = aws_secretsmanager_secret.portal_origin_tls[each.key].name
    secret_param  = aws_ssm_parameter.portal_origin_secret[0].name
    image_param   = aws_ssm_parameter.portal_relay_image[0].name
    environment = merge({
      AWS_REGION            = "ap-northeast-2"
      PORTAL_LISTEN_ADDR    = "127.0.0.1:8080"
      S3_ENDPOINT           = "https://s3.ap-northeast-2.amazonaws.com"
      S3_BUCKET             = local.portal_bucket_name
      S3_PREFIX             = ""
      PORTAL_PREFIX         = "portal"
      PORTAL_REPORTS_BUCKET = aws_s3_bucket.this["files"].id
      PORTAL_REPORTS_PREFIX = local.portal_prefix
      PORTAL_USERS_FILE     = "secretsmanager://jammy/portal-users"
      PORTAL_LIVE_KEY       = local.portal_live
      }, var.portal_plants_enabled ? { PORTAL_ASSET_SITES_FILE = "secretsmanager://jammy/portal-plants" } : {},
    var.public_status_enabled ? { PORTAL_PUBLIC_STATUS_KEY = local.public_status_key } : {})
  }))
}

resource "aws_autoscaling_group" "portal_relay" {
  for_each                  = local.portal_relays
  name                      = "${local.portal_web_name}-${each.key}"
  min_size                  = 1
  max_size                  = 1
  desired_capacity          = 1
  vpc_zone_identifier       = [aws_subnet.public[each.key].id]
  health_check_type         = "EC2"
  health_check_grace_period = 600
  enabled_metrics           = ["GroupInServiceInstances"]

  launch_template {
    id      = aws_launch_template.portal_relay[each.key].id
    version = aws_launch_template.portal_relay[each.key].latest_version
  }

  dynamic "instance_refresh" {
    for_each = var.relay_count == 1 ? [1] : []

    content {
      strategy = "Rolling"
      preferences { min_healthy_percentage = 0 }
    }
  }

  depends_on = [aws_iam_role_policy.portal_relay]
}

resource "aws_route53_record" "portal_origin" {
  for_each = local.portal_relays
  zone_id  = aws_route53_zone.main.zone_id
  name     = each.value
  type     = "A"
  ttl      = 60
  records  = [aws_eip.portal_relay[each.key].public_ip]
}

resource "aws_acm_certificate" "portal_viewer" {
  count             = var.portal_web_enabled ? 1 : 0
  provider          = aws.useast1
  domain_name       = local.portal_domain
  validation_method = "DNS"

  lifecycle { create_before_destroy = true }
}

resource "aws_route53_record" "portal_viewer_validation" {
  count   = var.portal_web_enabled ? 1 : 0
  zone_id = aws_route53_zone.main.zone_id
  name    = one(aws_acm_certificate.portal_viewer[0].domain_validation_options).resource_record_name
  type    = one(aws_acm_certificate.portal_viewer[0].domain_validation_options).resource_record_type
  records = [one(aws_acm_certificate.portal_viewer[0].domain_validation_options).resource_record_value]
  ttl     = 300
}

resource "aws_acm_certificate_validation" "portal_viewer" {
  count                   = var.portal_web_enabled ? 1 : 0
  provider                = aws.useast1
  certificate_arn         = aws_acm_certificate.portal_viewer[0].arn
  validation_record_fqdns = [aws_route53_record.portal_viewer_validation[0].fqdn]
}

resource "aws_cloudfront_distribution" "portal_viewer" {
  count           = var.portal_web_enabled ? 1 : 0
  enabled         = true
  is_ipv6_enabled = true
  aliases         = [local.portal_domain]
  price_class     = "PriceClass_200"

  dynamic "origin" {
    for_each = local.portal_relays

    content {
      origin_id           = "relay-${origin.key}"
      domain_name         = origin.value
      connection_attempts = var.relay_count == 2 ? 1 : 3
      connection_timeout  = var.relay_count == 2 ? 3 : 10

      custom_header {
        name  = "X-Origin-Verify"
        value = random_password.portal_origin[0].result
      }

      custom_origin_config {
        http_port              = 80
        https_port             = 443
        origin_protocol_policy = "https-only"
        origin_ssl_protocols   = ["TLSv1.2"]
      }
    }
  }

  dynamic "origin_group" {
    for_each = var.relay_count == 2 ? [1] : []

    content {
      origin_id = "relays"

      failover_criteria { status_codes = [500, 502, 503, 504] }
      member { origin_id = "relay-a" }
      member { origin_id = "relay-c" }
    }
  }

  default_cache_behavior {
    target_origin_id         = var.relay_count == 2 ? "relays" : "relay-a"
    viewer_protocol_policy   = "redirect-to-https"
    allowed_methods          = ["GET", "HEAD", "OPTIONS", "PUT", "POST", "PATCH", "DELETE"]
    cached_methods           = ["GET", "HEAD"]
    cache_policy_id          = "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    origin_request_policy_id = "b689b0a8-53d0-40ab-baf2-68738e2966ac"
    compress                 = false
  }

  restrictions {
    geo_restriction { restriction_type = "none" }
  }

  viewer_certificate {
    acm_certificate_arn      = aws_acm_certificate_validation.portal_viewer[0].certificate_arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }
}

resource "aws_route53_record" "portal_viewer" {
  for_each = var.portal_web_enabled ? toset(["A", "AAAA"]) : toset([])
  zone_id  = aws_route53_zone.main.zone_id
  name     = local.portal_domain
  type     = each.key

  alias {
    name                   = aws_cloudfront_distribution.portal_viewer[0].domain_name
    zone_id                = aws_cloudfront_distribution.portal_viewer[0].hosted_zone_id
    evaluate_target_health = false
  }
}

resource "aws_cloudwatch_metric_alarm" "portal_relay_in_service" {
  for_each = local.portal_relays

  alarm_name          = "${local.portal_web_name}-${each.key}-in-service"
  namespace           = "AWS/AutoScaling"
  metric_name         = "GroupInServiceInstances"
  dimensions          = { AutoScalingGroupName = aws_autoscaling_group.portal_relay[each.key].name }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

resource "aws_route53_health_check" "portal_viewer" {
  count             = var.portal_web_enabled ? 1 : 0
  fqdn              = local.portal_domain
  port              = 443
  type              = "HTTPS"
  resource_path     = "/healthz"
  enable_sni        = true
  request_interval  = 30
  failure_threshold = 3
  tags              = { Name = "${local.portal_web_name}-healthz", Component = "portal" }

  depends_on = [aws_route53_record.portal_viewer]
}

resource "aws_sns_topic" "portal_viewer" {
  count    = var.portal_web_enabled ? 1 : 0
  provider = aws.useast1
  name     = "${local.portal_web_name}-healthz"
}

resource "aws_sns_topic_subscription" "portal_viewer" {
  count     = var.portal_web_enabled ? 1 : 0
  provider  = aws.useast1
  topic_arn = aws_sns_topic.portal_viewer[0].arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_metric_alarm" "portal_viewer" {
  count               = var.portal_web_enabled ? 1 : 0
  provider            = aws.useast1
  alarm_name          = "${local.portal_web_name}-healthz"
  namespace           = "AWS/Route53"
  metric_name         = "HealthCheckStatus"
  dimensions          = { HealthCheckId = aws_route53_health_check.portal_viewer[0].id }
  statistic           = "Minimum"
  period              = 60
  evaluation_periods  = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.portal_viewer[0].arn]
  ok_actions          = [aws_sns_topic.portal_viewer[0].arn]
}

output "portal_web_url" {
  value = var.portal_web_enabled ? "https://${local.portal_domain}" : null
}
