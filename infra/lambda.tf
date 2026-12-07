# The server: the image from the Dockerfile at the repo root, run by Lambda
# as a read-only replica. Lambda starts a copy when a request arrives and
# bills only while one is being answered, so nothing here is always on.

resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${local.function_name}"
  retention_in_days = 14
}

# --- What the function may do: write its log and read the table -------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda" {
  name               = "${local.function_name}-lambda"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "lambda" {
  statement {
    sid       = "WriteItsLog"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.lambda.arn}:*"]
  }

  statement {
    sid       = "ReadTheTable"
    actions   = ["dynamodb:Query"] # the only call server/app/dynamo.py makes
    resources = [aws_dynamodb_table.replica.arn]
  }
}

resource "aws_iam_role_policy" "lambda" {
  name   = "read-replica"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda.json
}

# --- The function ------------------------------------------------------------

resource "aws_lambda_function" "replica" {
  function_name = local.function_name
  role          = aws_iam_role.lambda.arn

  package_type  = "Image"
  image_uri     = "${aws_ecr_repository.app.repository_url}:${var.image_tag}"
  architectures = ["x86_64"] # what GitHub's runners build without emulation

  memory_size = var.lambda_memory_mb
  timeout     = 15 # seconds; the largest read takes well under one

  reserved_concurrent_executions = var.lambda_reserved_concurrency

  environment {
    variables = {
      # Read-only replica on the table (server/app/main.py).
      AIRMON_STORE          = "dynamodb"
      AIRMON_DYNAMODB_TABLE = aws_dynamodb_table.replica.name

      # boto3 retries a throttled DynamoDB read up to 10 times by default,
      # backing off for longer than the timeout above. Fail fast instead: a
      # second try, then an error the alarm can see.
      AWS_RETRY_MODE   = "standard"
      AWS_MAX_ATTEMPTS = "2"

      # The Lambda Web Adapter (see the Dockerfile) reports a 5xx answer from
      # the server as a failed invocation. Without this Lambda counts it as a
      # success and the alarm in monitoring.tf never sees it.
      AWS_LWA_ERROR_STATUS_CODES = "500-599"

      # A new connection to the server for each request. uvicorn closes a
      # connection after an unhandled error, and the adapter would send the
      # next request down the dead one and fail it too (seen under the Lambda
      # emulator). The connection is to localhost, so a new one costs nothing.
      AWS_LWA_POOL_IDLE_TIMEOUT_SECONDS = "0"
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.lambda.name
  }

  lifecycle {
    # Deploys point the function at each new image. Terraform creates the
    # function from var.image_tag and then leaves the image alone, or every
    # apply would roll the function back.
    ignore_changes = [image_uri]
  }

  depends_on = [
    aws_iam_role_policy.lambda,
    aws_ecr_repository_policy.app,
  ]
}

# --- Its HTTPS address, for CloudFront only -----------------------------------

# A function URL is a plain HTTPS endpoint for one function. AWS_IAM means it
# refuses requests that are not signed by an allowed AWS identity, and the two
# permissions below allow exactly one: this project's CloudFront distribution.
# Opened directly, the URL answers 403.
resource "aws_lambda_function_url" "replica" {
  function_name      = aws_lambda_function.replica.function_name
  authorization_type = "AWS_IAM"
  invoke_mode        = "BUFFERED"
}

# Lambda wants both permissions for a call through a function URL.
resource "aws_lambda_permission" "cloudfront_url" {
  statement_id           = "AllowCloudFrontServicePrincipal"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.replica.function_name
  principal              = "cloudfront.amazonaws.com"
  source_arn             = aws_cloudfront_distribution.replica.arn
  function_url_auth_type = "AWS_IAM"
}

resource "aws_lambda_permission" "cloudfront_invoke" {
  statement_id             = "AllowCloudFrontServicePrincipalInvokeFunction"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.replica.function_name
  principal                = "cloudfront.amazonaws.com"
  source_arn               = aws_cloudfront_distribution.replica.arn
  invoked_via_function_url = true # through the URL only, not a direct invoke
}
