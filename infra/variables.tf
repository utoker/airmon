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
  description = "Memory for the function. Lambda gives CPU in proportion to it."
  type        = number
  default     = 512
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

variable "alarm_email" {
  description = <<-EOT
    Where the alarm sends email. Empty means the alarm only shows in the
    console. Pass it on the command line or as TF_VAR_alarm_email; AWS then
    sends a confirmation link that has to be clicked once.
  EOT
  type        = string
  default     = ""
}
