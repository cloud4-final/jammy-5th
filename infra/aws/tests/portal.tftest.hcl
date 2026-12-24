mock_provider "aws" {
  override_during = plan

  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}

mock_provider "aws" {
  alias           = "useast1"
  override_during = plan
}

variables {
  site_public_cidrs = ["192.0.2.1/32"]
  alert_email       = "ops@example.com"
  slack_team_id     = "T0"
  slack_channel_id  = "C0"
}

run "defaults_create_nothing_new" {
  command = plan

  assert {
    condition     = length(aws_autoscaling_group.portal_relay) == 0 && length(aws_cloudfront_distribution.portal_viewer) == 0 && length(aws_lambda_function.site_stop) == 0 && length(aws_lambda_function.public_status) == 0
    error_message = "AWS features must stay off by default."
  }
}

run "one_self_replacing_relay" {
  command = plan

  variables {
    portal_foundation_enabled = true
    portal_web_enabled        = true
    portal_web_image          = "ghcr.io/cloud4-final/jammy-application/portal-web@sha256:0000000000000000000000000000000000000000000000000000000000000000"
  }

  assert {
    condition     = keys(aws_autoscaling_group.portal_relay) == ["a"] && aws_autoscaling_group.portal_relay["a"].min_size == 1 && aws_autoscaling_group.portal_relay["a"].max_size == 1
    error_message = "The default relay is one instance replaced by its own group."
  }

  assert {
    condition     = length(aws_cloudfront_distribution.portal_viewer[0].origin_group) == 0 && length(aws_lambda_function.site_stop) == 0
    error_message = "A single relay has no origin group and the site alarm has its own flag."
  }

  assert {
    condition     = contains(aws_cloudfront_distribution.portal_viewer[0].default_cache_behavior[0].allowed_methods, "POST")
    error_message = "The portal login form is posted through CloudFront."
  }
}

run "two_relays_fail_over" {
  command = plan

  variables {
    portal_foundation_enabled = true
    portal_web_enabled        = true
    portal_web_image          = "ghcr.io/cloud4-final/jammy-application/portal-web@sha256:0000000000000000000000000000000000000000000000000000000000000000"
    relay_count               = 2
  }

  assert {
    condition     = keys(aws_autoscaling_group.portal_relay) == ["a", "c"] && length(aws_cloudfront_distribution.portal_viewer[0].origin_group) == 1
    error_message = "Two relays sit behind one origin group."
  }

  assert {
    condition     = alltrue([for group in aws_autoscaling_group.portal_relay : length(group.instance_refresh) == 0])
    error_message = "Two relays are replaced one at a time, never by the same apply."
  }
}

run "site_stop_alarm_without_relay" {
  command = plan

  variables {
    portal_foundation_enabled = true
    site_stop_alarm_enabled   = true
  }

  assert {
    condition     = length(aws_cloudwatch_metric_alarm.site_stop) == 1 && length(aws_autoscaling_group.portal_relay) == 0
    error_message = "The site alarm does not depend on the relay."
  }
}

run "image_is_required" {
  command = plan

  variables {
    portal_foundation_enabled = true
    portal_web_enabled        = true
  }

  expect_failures = [terraform_data.portal_web_prerequisites]
}
