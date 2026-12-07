output "cloud_url" {
  description = "The replica's public address"
  value       = "https://${var.hostname}"
}

output "cloudfront_domain" {
  description = "What the hostname's DNS record points at (a CNAME, DNS-only)"
  value       = aws_cloudfront_distribution.replica.domain_name
}

output "certificate_validation_records" {
  description = "The DNS record that proves the domain to AWS (a CNAME, DNS-only). Keep it: renewals check it"
  value = [
    for o in aws_acm_certificate.cloud.domain_validation_options : {
      name  = o.resource_record_name
      type  = o.resource_record_type
      value = o.resource_record_value
    }
  ]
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
  description = "The Actions secret AWS_DEPLOY_ROLE_ARN (README.md). A secret, not a variable"
  value       = aws_iam_role.deploy.arn
}
