variable "restore_test_enabled" {
  type    = bool
  default = false
}

variable "restore_test_schedule_enabled" {
  type    = bool
  default = false
}

variable "restore_test_volume_gib" {
  type    = number
  default = 100

  validation {
    condition     = var.restore_test_volume_gib >= 30
    error_message = "The restore disk must be at least 30 GiB."
  }
}

variable "restore_test_cipher_kms_key_arn" {
  type    = string
  default = null
}

locals {
  restore_test_name   = "jammy-repo3-restore-test"
  restore_test_cipher = "${local.cipher_param_prefix}/cipher-pass"
  restore_ec2_root    = "arn:aws:ec2:ap-northeast-2"
  restore_ec2_account = "${local.restore_ec2_root}:${data.aws_caller_identity.current.account_id}"
}

resource "aws_security_group" "restore_test" {
  count  = var.restore_test_enabled ? 1 : 0
  name   = local.restore_test_name
  vpc_id = aws_vpc.main.id

  egress {
    protocol    = "tcp"
    from_port   = 443
    to_port     = 443
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    protocol    = "tcp"
    from_port   = 80
    to_port     = 80
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_cloudwatch_log_group" "restore_test" {
  count             = var.restore_test_enabled ? 1 : 0
  name              = "/jammy/${local.restore_test_name}"
  retention_in_days = 90
}

resource "aws_iam_role" "restore_test" {
  count = var.restore_test_enabled ? 1 : 0
  name  = local.restore_test_name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "ec2.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "restore_test" {
  count = var.restore_test_enabled ? 1 : 0
  name  = "restore-repo3"
  role  = aws_iam_role.restore_test[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect    = "Allow", Action = "s3:ListBucket", Resource = aws_s3_bucket.this["backup"].arn
        Condition = { StringLike = { "s3:prefix" = ["pgbackrest/jammy", "pgbackrest/jammy/*"] } }
      },
      {
        Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.this["backup"].arn}/pgbackrest/jammy/*"
      },
      {
        Effect   = "Allow", Action = "ssm:GetParameter"
        Resource = "arn:aws:ssm:ap-northeast-2:${data.aws_caller_identity.current.account_id}:parameter${local.restore_test_cipher}"
      },
      {
        Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.alerts.arn
      },
      {
        Effect   = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.restore_test[0].arn}:log-stream:*"
      }
      ], var.restore_test_cipher_kms_key_arn == null ? [] : [{
        Effect   = "Allow"
        Action   = "kms:Decrypt"
        Resource = var.restore_test_cipher_kms_key_arn
        Condition = {
          StringEquals = {
            "kms:ViaService"                      = "ssm.ap-northeast-2.amazonaws.com"
            "kms:EncryptionContext:PARAMETER_ARN" = "arn:aws:ssm:ap-northeast-2:${data.aws_caller_identity.current.account_id}:parameter${local.restore_test_cipher}"
          }
        }
    }])
  })
}

resource "aws_iam_instance_profile" "restore_test" {
  count = var.restore_test_enabled ? 1 : 0
  name  = local.restore_test_name
  role  = aws_iam_role.restore_test[0].name
}

resource "aws_launch_template" "restore_test" {
  count                                = var.restore_test_enabled ? 1 : 0
  name                                 = local.restore_test_name
  image_id                             = var.edge_ami_id
  instance_type                        = "m7i.large"
  instance_initiated_shutdown_behavior = "terminate"
  user_data = base64encode(templatefile("${path.module}/userdata/restore-test.sh.tftpl", {
    bucket         = aws_s3_bucket.this["backup"].id
    cipher_param   = local.restore_test_cipher
    log_group      = aws_cloudwatch_log_group.restore_test[0].name
    topic_arn      = aws_sns_topic.alerts.arn
    restore_script = filebase64("${path.module}/../onpremise/postgresql/common/pgbr-restore-test.sh")
  }))

  iam_instance_profile {
    arn = aws_iam_instance_profile.restore_test[0].arn
  }

  metadata_options {
    http_tokens = "required"
  }

  instance_market_options {
    market_type = "spot"
    spot_options {
      spot_instance_type             = "one-time"
      instance_interruption_behavior = "terminate"
    }
  }

  network_interfaces {
    associate_public_ip_address = true
    subnet_id                   = aws_subnet.public["a"].id
    security_groups             = [aws_security_group.restore_test[0].id]
  }

  block_device_mappings {
    device_name = "/dev/sda1"
    ebs {
      delete_on_termination = true
      encrypted             = true
      volume_type           = "gp3"
      volume_size           = var.restore_test_volume_gib
    }
  }

  tag_specifications {
    resource_type = "instance"
    tags          = { Name = local.restore_test_name, JammyRestoreTest = "true" }
  }

  depends_on = [aws_iam_role_policy.restore_test]
}

resource "aws_scheduler_schedule_group" "restore_test" {
  count = var.restore_test_enabled ? 1 : 0
  name  = local.restore_test_name
}

resource "aws_iam_role" "restore_scheduler" {
  count = var.restore_test_enabled ? 1 : 0
  name  = "${local.restore_test_name}-scheduler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow", Action = "sts:AssumeRole", Principal = { Service = "scheduler.amazonaws.com" }
      Condition = { ArnEquals = { "aws:SourceArn" = aws_scheduler_schedule_group.restore_test[0].arn } }
    }]
  })
}

resource "aws_iam_role_policy" "restore_scheduler" {
  count = var.restore_test_enabled ? 1 : 0
  name  = "launch-restore-template"
  role  = aws_iam_role.restore_scheduler[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow", Action = "ec2:RunInstances"
        Resource = [
          aws_launch_template.restore_test[0].arn,
          "${local.restore_ec2_root}::image/${var.edge_ami_id}",
          "${local.restore_ec2_account}:subnet/${aws_subnet.public["a"].id}",
          aws_security_group.restore_test[0].arn,
        ]
      },
      {
        Effect = "Allow", Action = "ec2:RunInstances"
        Resource = [
          "${local.restore_ec2_account}:instance/*",
          "${local.restore_ec2_account}:volume/*",
          "${local.restore_ec2_account}:network-interface/*",
          "${local.restore_ec2_account}:spot-instances-request/*",
        ]
      },
      {
        Effect    = "Allow", Action = "ec2:CreateTags", Resource = "${local.restore_ec2_account}:instance/*"
        Condition = { StringEquals = { "ec2:CreateAction" = "RunInstances", "aws:RequestTag/JammyRestoreTest" = "true" } }
      },
      {
        Effect    = "Allow", Action = "iam:PassRole", Resource = aws_iam_role.restore_test[0].arn
        Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } }
      }
    ]
  })
}

resource "aws_scheduler_schedule" "restore_test" {
  count                        = var.restore_test_enabled ? 1 : 0
  name                         = local.restore_test_name
  group_name                   = aws_scheduler_schedule_group.restore_test[0].name
  schedule_expression          = "cron(0 3 1 * ? *)"
  schedule_expression_timezone = "Asia/Seoul"
  state                        = var.restore_test_schedule_enabled ? "ENABLED" : "DISABLED"

  flexible_time_window { mode = "OFF" }

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:ec2:runInstances"
    role_arn = aws_iam_role.restore_scheduler[0].arn
    input = jsonencode({
      MinCount = 1
      MaxCount = 1
      LaunchTemplate = {
        LaunchTemplateId = aws_launch_template.restore_test[0].id
        Version          = tostring(aws_launch_template.restore_test[0].latest_version)
      }
      ClientToken = "<aws.scheduler.execution-id>"
    })
    retry_policy {
      maximum_event_age_in_seconds = 60
      maximum_retry_attempts       = 0
    }
  }

  depends_on = [aws_iam_role_policy.restore_scheduler, aws_cloudwatch_event_target.restore_watchdog]
}

resource "aws_cloudwatch_metric_alarm" "restore_schedule_failed" {
  count               = var.restore_test_enabled ? 1 : 0
  alarm_name          = "${local.restore_test_name}-launch-failed"
  namespace           = "AWS/Scheduler"
  metric_name         = "TargetErrorCount"
  dimensions          = { ScheduleGroup = aws_scheduler_schedule_group.restore_test[0].name }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
}

output "restore_test_launch_template" {
  value = var.restore_test_enabled ? {
    id      = aws_launch_template.restore_test[0].id
    version = aws_launch_template.restore_test[0].latest_version
  } : null
}
