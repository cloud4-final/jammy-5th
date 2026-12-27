mock_provider "aws" {
  override_during = plan

  mock_data "aws_caller_identity" {
    defaults = { account_id = "111122223333" }
  }

  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }

  mock_resource "aws_rolesanywhere_trust_anchor" {
    defaults = { arn = "arn:aws:rolesanywhere:ap-northeast-2:111122223333:trust-anchor/mock" }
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

run "incident_role_is_opt_in" {
  command = plan

  assert {
    condition     = length(aws_iam_role.incident_bedrock_runtime) + length(aws_iam_role_policy.incident_bedrock_runtime) + length(aws_rolesanywhere_profile.incident_bedrock_runtime) == 0
    error_message = "The default plan must not create incident workload access."
  }
}

run "one_certificate_and_one_nova_profile" {
  command = plan

  variables {
    incident_bedrock_workload_enabled = true
  }

  assert {
    condition = alltrue([
      jsondecode(aws_iam_role.incident_bedrock_runtime[0].assume_role_policy).Statement[0].Principal.Service == "rolesanywhere.amazonaws.com",
      jsondecode(aws_iam_role.incident_bedrock_runtime[0].assume_role_policy).Statement[0].Condition.ArnEquals["aws:SourceArn"] == aws_rolesanywhere_trust_anchor.sites.arn,
      jsondecode(aws_iam_role.incident_bedrock_runtime[0].assume_role_policy).Statement[0].Condition.StringEquals["aws:PrincipalTag/x509Subject/CN"] == "jammy-bedrock-runtime",
      jsondecode(aws_iam_role.incident_bedrock_runtime[0].assume_role_policy).Statement[0].Condition.StringEquals["aws:SourceAccount"] == "111122223333",
      length(aws_rolesanywhere_profile.incident_bedrock_runtime[0].role_arns) == 1,
    ])
    error_message = "The incident profile must only assume its own role with the dedicated certificate."
  }

  assert {
    condition = (
      alltrue([
        for statement in jsondecode(aws_iam_role_policy.incident_bedrock_runtime[0].policy).Statement :
        statement.Action == "bedrock:InvokeModel" && !strcontains(statement.Resource, "*")
      ]) &&
      toset([for statement in jsondecode(aws_iam_role_policy.incident_bedrock_runtime[0].policy).Statement : statement.Resource]) == toset([
        "arn:aws:bedrock:ap-northeast-2:111122223333:inference-profile/global.amazon.nova-2-lite-v1:0",
        "arn:aws:bedrock:ap-northeast-2::foundation-model/amazon.nova-2-lite-v1:0",
        "arn:aws:bedrock:::foundation-model/amazon.nova-2-lite-v1:0",
      ])
    )
    error_message = "Only the Seoul Nova 2 Lite Global inference call may be authorized."
  }
}
