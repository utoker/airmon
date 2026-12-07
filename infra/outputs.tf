output "cloud_url" {
  description = "The replica's public address until Phase 5 gives it a hostname"
  value       = "https://${aws_cloudfront_distribution.replica.domain_name}"
}

output "distribution_id" {
  value = aws_cloudfront_distribution.replica.id
}

output "function_name" {
  value = aws_lambda_function.replica.function_name
}

output "table_name" {
  value = aws_dynamodb_table.replica.name
}

output "replicator_user" {
  value = aws_iam_user.replicator.name
}

# The three below contain the account ID. Fine in a terminal; keep them out
# of files and logs in this public repo.
output "alarm_topic_arn" {
  description = "Subscribe an email address to this to get the alarm (README.md)"
  value       = aws_sns_topic.alarms.arn
}

output "ecr_repository_url" {
  value = aws_ecr_repository.app.repository_url
}

output "deploy_role_arn" {
  description = "For Phase 5: store it as a GitHub Actions secret, not a variable"
  value       = aws_iam_role.deploy.arn
}
