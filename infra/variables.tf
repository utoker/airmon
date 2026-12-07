# Every variable has a default, so `terraform apply` needs no arguments and no
# .tfvars file. Never commit a .tfvars file (.gitignore blocks them).

variable "image_tag" {
  description = <<-EOT
    The image tag the function is created from. It only matters when the
    function is created: after that, deploys point the function at new images
    and Terraform leaves the image alone (see lambda.tf).
  EOT
  type        = string
  default     = "latest"
}

variable "lambda_memory_mb" {
  description = <<-EOT
    Memory for the function. The server uses about 150 MB; the rest buys CPU,
    which Lambda gives in proportion to memory. Measured on the 24-hour view's
    read: 2.9 s at 256, 1.4 s at 512, 0.7 s at 1024, 0.45 s at 1769. Lambda
    bills memory times time, so each of those costs the same.
  EOT
  type        = number
  default     = 1024
}

variable "lambda_reserved_concurrency" {
  description = <<-EOT
    The most copies of the function that can run at once. It caps what a flood
    of requests can cost; requests over the cap get a 429. A cold page load
    makes about three requests at once.
  EOT
  type        = number
  default     = 5
}

variable "api_cache_seconds" {
  description = <<-EOT
    How long CloudFront keeps an /api response. The dashboard rounds `since`
    to 5 minutes, so one view's URL stays the same for 5 minutes and is read
    from DynamoDB once per this many seconds, however many people watch.
  EOT
  type        = number
  default     = 60
}

variable "hostname" {
  description = <<-EOT
    The replica's public hostname. Its certificate and the distribution's
    alias are built from it; its two DNS records are made by hand at
    Cloudflare (certificate.tf).
  EOT
  type        = string
  default     = "cloud.airmon.utoker.com"
}
