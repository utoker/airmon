# Two identities, both with no way in but the one described.
# Neither has a password, and nothing here creates an access key.

# --- The deploy role: GitHub Actions, from this repo's main branch ----------

# Lets AWS check the short-lived tokens GitHub gives a workflow run. A run
# trades its token for the role below, so GitHub holds no AWS secret.
resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

locals {
  # What a token from a run on main says about itself. The second form adds
  # GitHub's fixed owner and repo IDs; GitHub uses it for repos that opt in
  # to immutable subject claims. Listing both means opting in later does not
  # break the deploy. A pull request's token matches neither.
  github_subjects = [
    "repo:utoker/airmon:ref:refs/heads/main",
    "repo:utoker@23473739/airmon@1300988688:ref:refs/heads/main",
  ]
}

data "aws_iam_policy_document" "deploy_assume" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]

    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = local.github_subjects
    }
  }
}

resource "aws_iam_role" "deploy" {
  name               = "airmon-deploy"
  description        = "GitHub Actions on utoker/airmon main: push the image, update the function"
  assume_role_policy = data.aws_iam_policy_document.deploy_assume.json
}

# What a deploy does (the deploy-aws job in .github/workflows/deploy.yml):
# push an image, point the function at it, and clear the cached page. If
# that job gains an AWS call, it needs a line here first.
data "aws_iam_policy_document" "deploy" {
  statement {
    sid       = "LogInToEcr"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"] # the action takes no resource
  }

  statement {
    sid = "PushTheImage"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:InitiateLayerUpload",
      "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload",
      "ecr:PutImage",
      # Lambda checks that whoever updates the function may read the image.
      "ecr:BatchGetImage",
      "ecr:GetDownloadUrlForLayer",
    ]
    resources = [aws_ecr_repository.app.arn]
  }

  statement {
    sid = "UpdateTheFunction"
    actions = [
      "lambda:UpdateFunctionCode",
      "lambda:GetFunction",
      "lambda:GetFunctionConfiguration",
    ]
    resources = [aws_lambda_function.replica.arn]
  }

  statement {
    sid       = "ClearTheCachedPage"
    actions   = ["cloudfront:CreateInvalidation", "cloudfront:GetInvalidation"]
    resources = [aws_cloudfront_distribution.replica.arn]
  }
}

resource "aws_iam_role_policy" "deploy" {
  name   = "deploy"
  role   = aws_iam_role.deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}

# --- The Pi's replicator: may write items to the table, nothing else ---------

# Its access key is made with the CLI in Phase 4, not here: Terraform would
# keep the secret in its state file.
resource "aws_iam_user" "replicator" {
  name = "airmon-replicator"
}

data "aws_iam_policy_document" "replicator" {
  statement {
    sid       = "WriteBuckets"
    actions   = ["dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.replica.arn]
  }
}

resource "aws_iam_user_policy" "replicator" {
  name   = "write-replica"
  user   = aws_iam_user.replicator.name
  policy = data.aws_iam_policy_document.replicator.json
}
