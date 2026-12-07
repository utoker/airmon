# One alarm: the replica's server failed a request or turned one away.

# The alarm notifies this topic. Who gets the email is not in Terraform: the
# address must stay out of this public repo, and as a variable it would be
# dropped by any apply that forgot to pass it. README.md has the one command
# that subscribes an address.
resource "aws_sns_topic" "alarms" {
  name = "airmon-replica-alarms"
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name        = "airmon-replica-lambda-errors"
  alarm_description = <<-EOT
    The airmon cloud replica failed or refused a request in the last 5 minutes.
    Errors: the server crashed, timed out, or answered 5xx (a throttled
    DynamoDB read shows up here). Throttles: more requests at once than the
    function's concurrency cap. Its log is in /aws/lambda/airmon-replica.
  EOT

  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = 1
  evaluation_periods  = 1
  # No requests means no data points, which is fine.
  treat_missing_data = "notBreaching"

  alarm_actions = [aws_sns_topic.alarms.arn]

  # Lambda reports the two in separate metrics, and a period with only
  # throttles has no Errors data point at all, so fill the gaps with 0.
  metric_query {
    id          = "failed"
    label       = "Failed or refused requests"
    expression  = "FILL(errors, 0) + FILL(throttles, 0)"
    return_data = true
  }

  metric_query {
    id = "errors"

    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Errors"
      stat        = "Sum"
      period      = 300
      dimensions  = { FunctionName = aws_lambda_function.replica.function_name }
    }
  }

  metric_query {
    id = "throttles"

    metric {
      namespace   = "AWS/Lambda"
      metric_name = "Throttles"
      stat        = "Sum"
      period      = 300
      dimensions  = { FunctionName = aws_lambda_function.replica.function_name }
    }
  }
}
