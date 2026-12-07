# The replica's own hostname and the certificate CloudFront serves for it.
#
# DNS for utoker.com is at Cloudflare, not in AWS, so the two records the
# hostname needs are made there by hand and not managed here (README.md,
# "The hostname"):
#
#   1. the validation record: proves to AWS that the domain's owner asked for
#      this certificate. It must stay in place, because AWS checks it again
#      at every renewal.
#   2. the hostname itself, pointing at the distribution.

# Free, and renewed by AWS for as long as CloudFront uses it and the
# validation record exists. It must be in us-east-1 for CloudFront, which is
# where everything here is.
resource "aws_acm_certificate" "cloud" {
  domain_name       = var.hostname
  validation_method = "DNS"

  lifecycle {
    # A replacement is issued before the old one is deleted: a certificate
    # that CloudFront is using can't be deleted.
    create_before_destroy = true
  }
}

# Creates nothing. It waits until AWS has seen the validation record and
# issued the certificate, so the distribution is never given one it can't
# use yet. On a first build, apply the certificate alone, create the record,
# then apply the rest (README.md).
resource "aws_acm_certificate_validation" "cloud" {
  certificate_arn = aws_acm_certificate.cloud.arn
}
