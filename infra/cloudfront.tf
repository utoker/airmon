# The public URL. CloudFront answers from its cache when it can and asks the
# function when it can't, so the function and the table see one request per
# view per cache window, not one per viewer per poll.

# CloudFront signs each request it sends to the function URL, which accepts
# nothing else (see lambda.tf).
resource "aws_cloudfront_origin_access_control" "lambda" {
  name                              = "airmon-replica-lambda"
  description                       = "Sign requests to the airmon replica's function URL"
  origin_access_control_origin_type = "lambda"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}

# /api/*: cached by the three parameters GET /api/readings takes, and only
# those. Anything else in a query string is dropped before the cache lookup,
# so it can neither split the cache nor reach the function. No header or
# cookie is passed on either. The time is fixed: the server sends no caching
# headers of its own.
resource "aws_cloudfront_cache_policy" "api" {
  name    = "airmon-replica-api"
  comment = "By since, until and resolution, for a fixed time"

  min_ttl     = var.api_cache_seconds
  default_ttl = var.api_cache_seconds
  max_ttl     = var.api_cache_seconds

  parameters_in_cache_key_and_forwarded_to_origin {
    enable_accept_encoding_gzip   = true
    enable_accept_encoding_brotli = true

    query_strings_config {
      query_string_behavior = "whitelist"
      query_strings {
        items = ["since", "until", "resolution"]
      }
    }

    headers_config {
      header_behavior = "none"
    }

    cookies_config {
      cookie_behavior = "none"
    }
  }
}

# The page itself (index.html, the icon): kept for a minute, so a deploy
# shows up within a minute.
resource "aws_cloudfront_cache_policy" "page" {
  name    = "airmon-replica-page"
  comment = "No query string, one minute"

  min_ttl     = 60
  default_ttl = 60
  max_ttl     = 60

  parameters_in_cache_key_and_forwarded_to_origin {
    enable_accept_encoding_gzip   = true
    enable_accept_encoding_brotli = true

    query_strings_config {
      query_string_behavior = "none"
    }

    headers_config {
      header_behavior = "none"
    }

    cookies_config {
      cookie_behavior = "none"
    }
  }
}

# /assets/*: Vite names each file after a hash of its contents, so a file
# never changes under its name and can be kept for a day (AWS's own policy).
data "aws_cloudfront_cache_policy" "optimized" {
  name = "Managed-CachingOptimized"
}

locals {
  origin_id = "replica-function"
}

resource "aws_cloudfront_distribution" "replica" {
  comment         = "airmon cloud replica"
  enabled         = true
  aliases         = [var.hostname]
  is_ipv6_enabled = true
  http_version    = "http2and3"
  price_class     = "PriceClass_100" # North America and Europe edges

  origin {
    origin_id = local.origin_id
    # The function URL without its https:// and trailing slash.
    domain_name              = trimsuffix(trimprefix(aws_lambda_function_url.replica.function_url, "https://"), "/")
    origin_access_control_id = aws_cloudfront_origin_access_control.lambda.id

    custom_origin_config {
      http_port              = 80
      https_port             = 443
      origin_protocol_policy = "https-only"
      origin_ssl_protocols   = ["TLSv1.2"]
    }
  }

  # Read-only everywhere: CloudFront itself refuses POST, PUT and DELETE.
  default_cache_behavior {
    target_origin_id       = local.origin_id
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    compress               = true
    cache_policy_id        = aws_cloudfront_cache_policy.page.id
  }

  ordered_cache_behavior {
    path_pattern           = "/api/*"
    target_origin_id       = local.origin_id
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    compress               = true
    cache_policy_id        = aws_cloudfront_cache_policy.api.id
  }

  ordered_cache_behavior {
    path_pattern           = "/assets/*"
    target_origin_id       = local.origin_id
    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]
    compress               = true
    cache_policy_id        = data.aws_cloudfront_cache_policy.optimized.id
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  # The hostname's certificate (certificate.tf). The distribution's own
  # dXXXX.cloudfront.net name keeps working next to it. sni-only is the free
  # way to serve a certificate; the other one rents dedicated IP addresses.
  # TLS 1.2 is the oldest version accepted.
  viewer_certificate {
    acm_certificate_arn      = aws_acm_certificate_validation.cloud.certificate_arn
    ssl_support_method       = "sni-only"
    minimum_protocol_version = "TLSv1.2_2021"
  }
}
