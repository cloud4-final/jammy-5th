variable "incident_bedrock_workload_enabled" {
  description = "Create the incident explanation profile after the dedicated certificate is approved."
  type        = bool
  default     = false
}

locals {
  incident_bedrock_role_name = "jammy-bedrock-runtime"
  incident_bedrock_region    = "ap-northeast-2"
  incident_bedrock_model     = "amazon.nova-2-lite-v1:0"
  incident_bedrock_profile   = "arn:aws:bedrock:${local.incident_bedrock_region}:${data.aws_caller_identity.current.account_id}:inference-profile/global.${local.incident_bedrock_model}"
}

resource "aws_iam_role" "incident_bedrock_runtime" {
  count                = var.incident_bedrock_workload_enabled ? 1 : 0
  name                 = local.incident_bedrock_role_name
  max_session_duration = 3600
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "rolesanywhere.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"]
      Condition = {
        ArnEquals = { "aws:SourceArn" = aws_rolesanywhere_trust_anchor.sites.arn }
        StringEquals = {
          "aws:SourceAccount"               = data.aws_caller_identity.current.account_id
          "aws:PrincipalTag/x509Subject/CN" = local.incident_bedrock_role_name
        }
      }
    }]
  })

  tags = { Name = local.incident_bedrock_role_name }
}

resource "aws_iam_role_policy" "incident_bedrock_runtime" {
  count = var.incident_bedrock_workload_enabled ? 1 : 0
  name  = "invoke-incident-nova-lite"
  role  = aws_iam_role.incident_bedrock_runtime[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "InvokeInferenceProfileFromSeoul"
        Effect    = "Allow"
        Action    = "bedrock:InvokeModel"
        Resource  = local.incident_bedrock_profile
        Condition = { StringEquals = { "aws:RequestedRegion" = local.incident_bedrock_region } }
      },
      {
        Sid      = "InvokeSourceModelThroughProfile"
        Effect   = "Allow"
        Action   = "bedrock:InvokeModel"
        Resource = "arn:aws:bedrock:${local.incident_bedrock_region}::foundation-model/${local.incident_bedrock_model}"
        Condition = {
          StringEquals = {
            "aws:RequestedRegion"         = local.incident_bedrock_region
            "bedrock:InferenceProfileArn" = local.incident_bedrock_profile
          }
        }
      },
      {
        Sid      = "InvokeGlobalModelThroughProfile"
        Effect   = "Allow"
        Action   = "bedrock:InvokeModel"
        Resource = "arn:aws:bedrock:::foundation-model/${local.incident_bedrock_model}"
        Condition = {
          StringEquals = {
            "aws:RequestedRegion"         = "unspecified"
            "bedrock:InferenceProfileArn" = local.incident_bedrock_profile
          }
        }
      }
    ]
  })
}

resource "aws_rolesanywhere_profile" "incident_bedrock_runtime" {
  count            = var.incident_bedrock_workload_enabled ? 1 : 0
  name             = local.incident_bedrock_role_name
  enabled          = true
  duration_seconds = 3600
  role_arns        = [aws_iam_role.incident_bedrock_runtime[0].arn]

  tags = { Name = local.incident_bedrock_role_name }
}

output "incident_bedrock_workload_identity" {
  description = "Roles Anywhere identifiers for the operator-configured incident bridge."
  value = var.incident_bedrock_workload_enabled ? {
    trust_anchor_arn = aws_rolesanywhere_trust_anchor.sites.arn
    profile_arn      = aws_rolesanywhere_profile.incident_bedrock_runtime[0].arn
    role_arn         = aws_iam_role.incident_bedrock_runtime[0].arn
    certificate_cn   = local.incident_bedrock_role_name
  } : null
}
