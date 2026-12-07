# The cloud replica's AWS side (docs/cloud-replica.md, Phase 3): a read-only
# copy of the dashboard that keeps answering when the Pi is offline.
#
#   dynamodb.tf     the table the Pi's replicator fills
#   ecr.tf          where the server's container image is stored
#   lambda.tf       the server, run from that image
#   cloudfront.tf   the public URL and its cache
#   certificate.tf  the hostname's certificate
#   iam.tf          who may deploy, and what the Pi may write
#   monitoring.tf   an alarm when the server fails
#
# README.md in this directory has the commands.

terraform {
  required_version = ">= 1.10" # the first with use_lockfile

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # 6.23 is the first that can read an `aws login` session.
      version = "~> 6.23"
    }
  }

  # The bucket was made by hand and is not managed here, so nothing in this
  # directory can delete its own state.
  backend "s3" {
    bucket       = "airmon-tfstate-61b58b27"
    key          = "cloud-replica/terraform.tfstate"
    region       = "us-east-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  # CloudFront only takes certificates from us-east-1, so everything lives
  # there.
  region = "us-east-1"

  default_tags {
    tags = {
      project = "airmon"
      managed = "terraform"
    }
  }
}

# This is a public repo: the account ID is looked up, never written down.
data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region

  # One name for the function, so the image repository's policy can name the
  # function's ARN before the function exists.
  function_name = "airmon-replica"
}
