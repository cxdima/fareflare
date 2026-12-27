variable "image_uri" {
  description = "Immutable ECR image URI with @sha256 digest; empty provisions storage/repository only."
  type        = string
  default     = ""
  validation {
    condition     = var.image_uri == "" || can(regex("^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com/.+@sha256:[a-f0-9]{64}$", var.image_uri))
    error_message = "Pin the worker image by its ECR sha256 digest."
  }
}

variable "schedule_enabled" {
  type    = bool
  default = false
}

variable "telegram_secret_arn" {
  description = "Optional secret with bot_token and tenant-to-chat recipients."
  type        = string
  default     = ""
}

variable "webhook_delivery_enabled" {
  description = "Send customer-verified webhooks. False preserves shadow/Telegram-only behavior."
  type        = bool
  default     = false
}

variable "worker_max_targets" {
  description = "Most flights one run checks at Google Flights; compatible ones reuse the browser. Those priced by Skiplagged's search do not count."
  type        = number
  default     = 1
  validation {
    condition     = var.worker_max_targets >= 1 && var.worker_max_targets <= 20 && floor(var.worker_max_targets) == var.worker_max_targets
    error_message = "worker_max_targets must be an integer between 1 and 20."
  }
}

variable "worker_schedule_minutes" {
  description = "Wake-up interval; only due targets launch Chrome. Flights keep the shortest check interval on a 1 minute schedule; on a 5 minute one, those priced by Skiplagged's search are checked every 10 minutes."
  type        = number
  default     = 1
  validation {
    condition     = contains([1, 5, 15], var.worker_schedule_minutes)
    error_message = "Use a 1, 5 or 15 minute worker schedule."
  }
}

variable "product_delivery_enabled" {
  description = "Enable customer Telegram/inbox and verified webhook delivery."
  type        = bool
  default     = false
}

variable "customer_telegram_secret_arn" {
  description = "Optional Telegram bot credentials for account connections and alerts."
  type        = string
  default     = ""
}

resource "aws_ecr_repository" "worker" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  lifecycle {
    prevent_destroy = true
  }
  image_scanning_configuration {
    scan_on_push = true
  }
  encryption_configuration {
    encryption_type = "AES256"
  }
}

variable "images_kept" {
  description = "Images kept in each repository, newest first; older ones are deleted. Every release pushes an image under a tag that is never reused, so the repositories otherwise grow without end. A release deploys the image it has just pushed, so the running image is always among those kept, and the others are what a rollback can return to."
  type        = number
  default     = 10
  validation {
    condition     = var.images_kept >= 3 && var.images_kept <= 100 && floor(var.images_kept) == var.images_kept
    error_message = "Keep between 3 and 100 images."
  }
}

locals {
  image_retention = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the newest images"
      selection = {
        tagStatus   = "any"
        countType   = "imageCountMoreThan"
        countNumber = var.images_kept
      }
      action = { type = "expire" }
    }]
  })
}

resource "aws_ecr_lifecycle_policy" "worker" {
  repository = aws_ecr_repository.worker.name
  policy     = local.image_retention
}

resource "aws_iam_role" "worker" {
  count = var.image_uri == "" ? 0 : 1
  name  = "${var.name}-worker"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "lambda.amazonaws.com" }, Action = "sts:AssumeRole" }]
  })
}

resource "aws_cloudwatch_log_group" "worker" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = 14
}

resource "aws_iam_role_policy" "worker" {
  count = var.image_uri == "" ? 0 : 1
  role  = aws_iam_role.worker[0].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:Query", "dynamodb:TransactWriteItems"]
        Resource = [aws_dynamodb_table.documents.arn, "${aws_dynamodb_table.documents.arn}/index/*"]
      },
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = ["${aws_cloudwatch_log_group.worker.arn}:*"]
      }
      ], var.telegram_secret_arn == "" ? [] : [{
        Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = [var.telegram_secret_arn]
        }], var.customer_telegram_secret_arn == "" ? [] : [{
        Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = [var.customer_telegram_secret_arn]
    }])
  })
}

resource "aws_lambda_function" "worker" {
  count                          = var.image_uri == "" ? 0 : 1
  function_name                  = var.name
  role                           = aws_iam_role.worker[0].arn
  package_type                   = "Image"
  image_uri                      = var.image_uri
  architectures                  = ["arm64"]
  memory_size                    = 2048
  timeout                        = 180
  reserved_concurrent_executions = 1
  lifecycle {
    prevent_destroy = true
  }
  ephemeral_storage {
    size = 512
  }
  environment {
    variables = {
      FAREFLARE_TABLE                        = aws_dynamodb_table.documents.name
      FAREFLARE_DELIVERY                     = var.product_delivery_enabled ? "product" : (var.webhook_delivery_enabled ? (var.telegram_secret_arn == "" ? "webhooks" : "routed") : (var.telegram_secret_arn == "" ? "shadow" : "telegram"))
      FAREFLARE_MAX_TARGETS                  = tostring(var.worker_max_targets)
      FAREFLARE_TELEGRAM_SECRET_ARN          = var.telegram_secret_arn
      FAREFLARE_CUSTOMER_TELEGRAM_SECRET_ARN = var.customer_telegram_secret_arn
      FAREFLARE_PUBLIC_URL                   = local.public_url
    }
  }
  depends_on = [aws_iam_role_policy.worker, aws_cloudwatch_log_group.worker]
}

resource "aws_lambda_function_event_invoke_config" "worker" {
  count                        = var.image_uri == "" ? 0 : 1
  function_name                = aws_lambda_function.worker[0].function_name
  maximum_retry_attempts       = 0
  maximum_event_age_in_seconds = 60
}

resource "aws_cloudwatch_event_rule" "worker" {
  count               = var.image_uri == "" ? 0 : 1
  name                = "${var.name}-schedule"
  schedule_expression = "rate(${var.worker_schedule_minutes} ${var.worker_schedule_minutes == 1 ? "minute" : "minutes"})"
  state               = var.schedule_enabled ? "ENABLED" : "DISABLED"
}

resource "aws_cloudwatch_event_target" "worker" {
  count = var.image_uri == "" ? 0 : 1
  rule  = aws_cloudwatch_event_rule.worker[0].name
  arn   = aws_lambda_function.worker[0].arn
  # The worker is told how often it runs, so each check goes to the run nearest its time.
  input = jsonencode({ source = "fareflare.scheduler", period_seconds = var.worker_schedule_minutes * 60 })
  retry_policy {
    maximum_event_age_in_seconds = 60
    maximum_retry_attempts       = 0
  }
}

resource "aws_lambda_permission" "schedule" {
  count         = var.image_uri == "" ? 0 : 1
  statement_id  = "AllowNextSchedule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.worker[0].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.worker[0].arn
}

resource "aws_cloudwatch_metric_alarm" "worker_errors" {
  count               = var.image_uri == "" ? 0 : 1
  alarm_name          = "${var.name}-errors"
  alarm_actions       = local.alarm_actions
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  dimensions = {
    FunctionName = aws_lambda_function.worker[0].function_name
  }
}

# A worker that has stopped running fails nothing, so no other alarm notices it. This one
# goes off after three periods of five missed runs each without a single one.
resource "aws_cloudwatch_metric_alarm" "worker_stopped" {
  count               = var.image_uri != "" && var.schedule_enabled ? 1 : 0
  alarm_name          = "${var.name}-stopped"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
  namespace           = "AWS/Lambda"
  metric_name         = "Invocations"
  statistic           = "Sum"
  period              = var.worker_schedule_minutes * 300
  evaluation_periods  = 3
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
  dimensions = {
    FunctionName = aws_lambda_function.worker[0].function_name
  }
}

output "repository_url" {
  value = aws_ecr_repository.worker.repository_url
}

resource "aws_cloudwatch_metric_alarm" "collection_failures" {
  count               = var.image_uri == "" ? 0 : 1
  alarm_name          = "${var.name}-collection-failures"
  namespace           = "Fareflare"
  metric_name         = "failed"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  dimensions = {
    ServiceName = var.name
  }
}
