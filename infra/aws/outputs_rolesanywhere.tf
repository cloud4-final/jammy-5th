output "rolesanywhere_trust_anchor_arn" {
  value = aws_rolesanywhere_trust_anchor.sites.arn
}

output "archiver_rolesanywhere_profile_arn" {
  value = aws_rolesanywhere_profile.sites.arn
}

output "archiver_a_role_arn" {
  value = aws_iam_role.archiver["a"].arn
}
