# Where the server's container image is stored. Lambda can only run an image
# from ECR in its own region.

resource "aws_ecr_repository" "app" {
  name = "airmon"

  # Tags can move, so `latest` can follow each deploy. The function itself
  # is pinned to an image's digest, not to a tag.
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true # the basic scan is free
  }
}

# ECR storage is not always-free (0.10 USD per GB a month), so keep only the
# image in use and the one before it, for a rollback.
resource "aws_ecr_lifecycle_policy" "app" {
  repository = aws_ecr_repository.app.name

  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the last two images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = 2
      }
      action = { type = "expire" }
    }]
  })
}

# Lets the Lambda service pull the image for functions in this account. If
# this were missing, Lambda would try to add it itself with the permissions
# of whoever deploys, and the deploy role would need rights to rewrite this
# policy.
data "aws_iam_policy_document" "ecr_lambda" {
  statement {
    sid     = "LambdaECRImageRetrievalPolicy"
    actions = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:sourceArn"
      values   = ["arn:aws:lambda:${local.region}:${local.account_id}:function:*"]
    }
  }
}

resource "aws_ecr_repository_policy" "app" {
  repository = aws_ecr_repository.app.name
  policy     = data.aws_iam_policy_document.ecr_lambda.json
}
