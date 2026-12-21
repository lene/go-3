locals {
  required_tags = {
    Project     = "go3d"
    Environment = var.environment
    Phase       = "lambda-migration"
  }

  common_tags = merge(var.tags, local.required_tags)

  # appended to names that are fixed per account, so a staging stack does not collide with prod
  name_suffix = var.environment == "prod" ? "" : "-${var.environment}"

  alarm_email_set = var.alarm_email != null ? length(trimspace(var.alarm_email)) > 0 : false

  alarm_actions = concat(var.alarm_actions, aws_sns_topic.alarms[*].arn)
  # billing metrics exist only in us-east-1, and an alarm can only notify a topic in its region
  billing_alarm_actions = concat(var.alarm_actions, aws_sns_topic.billing_alarms[*].arn)

  archive_bucket_name = coalesce(
    var.archive_bucket_name,
    join("-", [
      "go3d-game-archives", data.aws_caller_identity.current.account_id,
      "${var.aws_region}${local.name_suffix}"
    ])
  )

  # promoted model generations and match logs of the AlphaZero engine (docs/model-contract.md)
  model_bucket_name = join("-", [
    "go3d-models", data.aws_caller_identity.current.account_id,
    "${var.aws_region}${local.name_suffix}"
  ])

  read_routes = toset([
    "GET /health",
    "GET /status/{gameId}",
    "GET /status/{gameId}/{moveCount}",
    "GET /archived/{gameId}",
    "GET /openGames",
  ])

  write_routes = toset([
    "GET /new/{size}",
    "GET /register/{gameId}/{color}",
    "GET /set/{gameId}/{x}/{y}/{z}",
    "GET /pass/{gameId}",
  ])

  api_routes = (
    var.enable_write_routes ? setunion(local.read_routes, local.write_routes) : local.read_routes
  )

  api_error_alarms = {
    "4xx" = {
      threshold   = var.api_4xx_alarm_threshold
      description = "HTTP API client errors for go3d read-only routes"
    }
    "5xx" = {
      threshold   = var.api_5xx_alarm_threshold
      description = "HTTP API server errors for go3d read-only routes"
    }
  }

  # Every status request and every write reads the players of the game with a Query.
  dynamodb_read_operations = {
    active_games_get_item = {
      table_name = aws_dynamodb_table.active_games.name
      operation  = "GetItem"
    }
    players_scan = {
      table_name = aws_dynamodb_table.players.name
      operation  = "Scan"
    }
    players_query = {
      table_name = aws_dynamodb_table.players.name
      operation  = "Query"
    }
  }

  # Moves, registrations and the completion of a game are conditional puts and transactions.
  dynamodb_write_operations = {
    active_games_put_item = {
      table_name = aws_dynamodb_table.active_games.name
      operation  = "PutItem"
    }
    active_games_update_item = {
      table_name = aws_dynamodb_table.active_games.name
      operation  = "UpdateItem"
    }
    active_games_transact_write_items = {
      table_name = aws_dynamodb_table.active_games.name
      operation  = "TransactWriteItems"
    }
    players_put_item = {
      table_name = aws_dynamodb_table.players.name
      operation  = "PutItem"
    }
    players_update_item = {
      table_name = aws_dynamodb_table.players.name
      operation  = "UpdateItem"
    }
    players_transact_write_items = {
      table_name = aws_dynamodb_table.players.name
      operation  = "TransactWriteItems"
    }
  }

  dynamodb_alarm_operations = merge(
    local.dynamodb_read_operations,
    var.enable_write_routes ? local.dynamodb_write_operations : {}
  )

  archive_recovery_function_name = "${var.lambda_function_name}-archive-recovery"

  # custom namespace of the metric that counts failed archives; the staging stack has its own
  archive_metric_namespace = "go3d${local.name_suffix}"
}

data "aws_caller_identity" "current" {}

resource "aws_dynamodb_table" "active_games" {
  name         = var.active_games_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "gameId"

  attribute {
    name = "gameId"
    type = "S"
  }

  ttl {
    attribute_name = "expiresAt"
    enabled        = true
  }

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = {
    Name = var.active_games_table_name
  }
}

resource "aws_dynamodb_table" "players" {
  name         = var.players_table_name
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "gameId"
  range_key    = "color"

  attribute {
    name = "gameId"
    type = "S"
  }

  attribute {
    name = "color"
    type = "S"
  }

  ttl {
    attribute_name = "expiresAt"
    enabled        = true
  }

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = {
    Name = var.players_table_name
  }
}

# No access logging: private bucket of finished games; a log bucket is not worth the cost.
resource "aws_s3_bucket" "archive" { # NOSONAR
  bucket        = local.archive_bucket_name
  force_destroy = var.archive_force_destroy

  tags = {
    Name = local.archive_bucket_name
  }
}

resource "aws_s3_bucket_ownership_controls" "archive" {
  bucket = aws_s3_bucket.archive.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "archive" {
  bucket = aws_s3_bucket.archive.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

data "aws_iam_policy_document" "archive_tls_only" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.archive.arn,
      "${aws_s3_bucket.archive.arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "archive_tls_only" {
  bucket = aws_s3_bucket.archive.id
  policy = data.aws_iam_policy_document.archive_tls_only.json

  depends_on = [aws_s3_bucket_public_access_block.archive]
}

resource "aws_s3_bucket_versioning" "archive" {
  bucket = aws_s3_bucket.archive.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "archive" {
  bucket = aws_s3_bucket.archive.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }

    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "archive" {
  bucket = aws_s3_bucket.archive.id

  rule {
    id     = "archives-transition"
    status = "Enabled"

    filter {
      prefix = "archives/"
    }

    transition {
      days          = 30
      storage_class = "STANDARD_IA"
    }

    transition {
      days          = 365
      storage_class = "DEEP_ARCHIVE"
    }

    noncurrent_version_transition {
      noncurrent_days = 30
      storage_class   = "GLACIER"
    }
  }

  rule {
    id     = "lambda-jar-old-versions"
    status = "Enabled"

    filter {
      prefix = "lambda/"
    }

    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }

  depends_on = [aws_s3_bucket_versioning.archive]
}

# The promoted model generations (<size>/<g>/) and match logs (<size>/matches.jsonl) that
# go3d.engine.PublishModels uploads. Private like the archive; the old versions of a replaced
# match log expire after 30 days. No access logging, as for the archive.
resource "aws_s3_bucket" "models" { # NOSONAR
  bucket        = local.model_bucket_name
  force_destroy = var.archive_force_destroy

  tags = {
    Name = local.model_bucket_name
  }
}

resource "aws_s3_bucket_ownership_controls" "models" {
  bucket = aws_s3_bucket.models.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "models" {
  bucket = aws_s3_bucket.models.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

data "aws_iam_policy_document" "models_tls_only" {
  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.models.arn,
      "${aws_s3_bucket.models.arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "models_tls_only" {
  bucket = aws_s3_bucket.models.id
  policy = data.aws_iam_policy_document.models_tls_only.json

  depends_on = [aws_s3_bucket_public_access_block.models]
}

resource "aws_s3_bucket_versioning" "models" {
  bucket = aws_s3_bucket.models.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "models" {
  bucket = aws_s3_bucket.models.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }

    bucket_key_enabled = true
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "models" {
  bucket = aws_s3_bucket.models.id

  rule {
    id     = "old-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 30
    }
  }

  # the staged engine of a commit, 454 MB, which the training hosts keep for the next host of the
  # commit (cloud_bootstrap.sh); a later commit builds its own
  rule {
    id     = "training-engines"
    status = "Enabled"

    filter {
      prefix = "training/engine/"
    }

    expiration {
      days = 7
    }

    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  depends_on = [aws_s3_bucket_versioning.models]
}

data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "lambda_readonly" {
  name               = var.lambda_role_name
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  description        = "Read-only Lambda role for go3d status, openGames, and health endpoints"

  tags = {
    Name = var.lambda_role_name
  }
}

resource "aws_iam_role_policy_attachment" "lambda_basic_execution" {
  role       = aws_iam_role.lambda_readonly.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "lambda_read" {
  statement {
    sid = "DynamoDBReadOnly"

    actions = [
      "dynamodb:BatchGetItem",
      "dynamodb:DescribeTable",
      "dynamodb:GetItem",
      "dynamodb:Query",
      "dynamodb:Scan",
    ]

    resources = [
      aws_dynamodb_table.active_games.arn,
      aws_dynamodb_table.players.arn,
    ]
  }

  statement {
    sid = "S3ReadOnly"

    actions = [
      "s3:GetBucketLocation",
      "s3:ListBucket",
    ]

    resources = [aws_s3_bucket.archive.arn]
  }

  statement {
    sid = "S3ObjectReadOnly"

    actions = ["s3:GetObject"]

    resources = ["${aws_s3_bucket.archive.arn}/*"]
  }

  # Without ListBucket, HeadObject on a missing archive returns 403 instead of 404, and
  # /archived/{gameId} could not tell a missing archive from a real error.
  statement {
    sid = "S3ListArchive"

    actions = ["s3:ListBucket"]

    resources = [aws_s3_bucket.archive.arn]
  }
}

resource "aws_iam_role_policy" "lambda_read" {
  name   = "go3d-lambda-readonly"
  role   = aws_iam_role.lambda_readonly.id
  policy = data.aws_iam_policy_document.lambda_read.json
}

# Writes of the game service (GameService, DynamoDBGameStore, S3GameArchive): conditional puts
# and updates, the completion transaction, and archive uploads.
data "aws_iam_policy_document" "lambda_write" {
  statement {
    sid = "DynamoDBWrite"

    actions = [
      "dynamodb:ConditionCheckItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
    ]

    resources = [
      aws_dynamodb_table.active_games.arn,
      aws_dynamodb_table.players.arn,
    ]
  }

  statement {
    sid = "S3ArchiveWrite"

    actions = ["s3:PutObject"]

    resources = ["${aws_s3_bucket.archive.arn}/archives/*"]
  }
}

resource "aws_iam_role_policy" "lambda_write" {
  count = var.enable_write_routes ? 1 : 0

  name   = "go3d-lambda-write"
  role   = aws_iam_role.lambda_readonly.id
  policy = data.aws_iam_policy_document.lambda_write.json
}

resource "aws_cloudwatch_log_group" "lambda" {
  name              = "/aws/lambda/${var.lambda_function_name}"
  retention_in_days = var.log_retention_days

  tags = {
    Name = "/aws/lambda/${var.lambda_function_name}"
  }
}

# The assembly jar exceeds the 70 MB limit of a direct CreateFunction upload, so it goes via S3.
resource "aws_s3_object" "lambda_jar" {
  bucket      = aws_s3_bucket.archive.id
  key         = "lambda/${var.lambda_function_name}.jar"
  source      = var.lambda_jar_path
  source_hash = filemd5(var.lambda_jar_path)

  # a build artifact, not data: delete all its versions so the bucket can be removed
  force_destroy = true

  depends_on = [aws_s3_bucket_versioning.archive]
}

resource "aws_lambda_function" "read" {
  function_name     = var.lambda_function_name
  role              = aws_iam_role.lambda_readonly.arn
  runtime           = var.lambda_runtime
  handler           = var.lambda_handler
  s3_bucket         = aws_s3_object.lambda_jar.bucket
  s3_key            = aws_s3_object.lambda_jar.key
  s3_object_version = aws_s3_object.lambda_jar.version_id
  source_code_hash  = filebase64sha256(var.lambda_jar_path)
  memory_size       = var.lambda_memory_mb
  timeout           = var.lambda_timeout_seconds

  environment {
    variables = {
      DYNAMODB_GAMES_TABLE   = aws_dynamodb_table.active_games.name
      DYNAMODB_PLAYERS_TABLE = aws_dynamodb_table.players.name
      S3_ARCHIVE_BUCKET      = aws_s3_bucket.archive.bucket
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.lambda,
    aws_iam_role_policy.lambda_read,
    aws_iam_role_policy.lambda_write,
    aws_iam_role_policy_attachment.lambda_basic_execution,
  ]

  tags = {
    Name = var.lambda_function_name
  }
}

# Manual job (aws lambda invoke) that archives finished games whose archive failed at the end of
# the game. Same JAR, role and environment as the API function; it exists only where the API can
# write, because without write routes no game finishes.
resource "aws_cloudwatch_log_group" "archive_recovery" {
  count = var.enable_write_routes ? 1 : 0

  name              = "/aws/lambda/${local.archive_recovery_function_name}"
  retention_in_days = var.log_retention_days

  tags = {
    Name = "/aws/lambda/${local.archive_recovery_function_name}"
  }
}

resource "aws_lambda_function" "archive_recovery" {
  count = var.enable_write_routes ? 1 : 0

  function_name     = local.archive_recovery_function_name
  role              = aws_iam_role.lambda_readonly.arn
  runtime           = var.lambda_runtime
  handler           = var.lambda_archive_recovery_handler
  s3_bucket         = aws_s3_object.lambda_jar.bucket
  s3_key            = aws_s3_object.lambda_jar.key
  s3_object_version = aws_s3_object.lambda_jar.version_id
  source_code_hash  = filebase64sha256(var.lambda_jar_path)
  memory_size       = var.lambda_memory_mb
  timeout           = var.archive_recovery_timeout_seconds

  environment {
    variables = {
      DYNAMODB_GAMES_TABLE   = aws_dynamodb_table.active_games.name
      DYNAMODB_PLAYERS_TABLE = aws_dynamodb_table.players.name
      S3_ARCHIVE_BUCKET      = aws_s3_bucket.archive.bucket
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.archive_recovery,
    aws_iam_role_policy.lambda_read,
    aws_iam_role_policy.lambda_write,
    aws_iam_role_policy_attachment.lambda_basic_execution,
  ]

  tags = {
    Name = local.archive_recovery_function_name
  }
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/apigateway/${var.api_name}"
  retention_in_days = var.log_retention_days

  tags = {
    Name = "/aws/apigateway/${var.api_name}"
  }
}

resource "aws_apigatewayv2_api" "read" {
  name          = var.api_name
  protocol_type = "HTTP"

  tags = {
    Name = var.api_name
  }
}

resource "aws_apigatewayv2_integration" "read_lambda" {
  api_id                 = aws_apigatewayv2_api.read.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.read.invoke_arn
  integration_method     = "POST"
  payload_format_version = "1.0"
  timeout_milliseconds   = 30000
}

resource "aws_apigatewayv2_route" "read" {
  for_each = local.api_routes

  api_id    = aws_apigatewayv2_api.read.id
  route_key = each.value
  target    = "integrations/${aws_apigatewayv2_integration.read_lambda.id}"
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.read.id
  name        = "$default"
  auto_deploy = true

  # Throttling at the API replaces the per-IP RateLimiter of the http4s server, which Lambda
  # cannot use because its state is per instance.
  default_route_settings {
    throttling_burst_limit = var.api_throttling_burst_limit
    throttling_rate_limit  = var.api_throttling_rate_limit
  }

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api.arn
    format = jsonencode({
      error              = "$context.error.message"
      integrationError   = "$context.integrationErrorMessage"
      integrationLatency = "$context.integrationLatency"
      ip                 = "$context.identity.sourceIp"
      protocol           = "$context.protocol"
      requestId          = "$context.requestId"
      requestTime        = "$context.requestTime"
      routeKey           = "$context.routeKey"
      status             = "$context.status"
    })
  }

  tags = {
    Name = "${var.api_name}-default"
  }
}

resource "aws_lambda_permission" "api_gateway" {
  statement_id  = "AllowExecutionFromAPIGateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.read.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.read.execution_arn}/*/*"
}

# Unencrypted topics: CloudWatch alarms cannot publish to topics using the AWS managed SNS key.
resource "aws_sns_topic" "alarms" { # NOSONAR
  count = local.alarm_email_set ? 1 : 0
  name  = "go3d-alarms${local.name_suffix}"
}

resource "aws_sns_topic_subscription" "alarms_email" {
  count     = local.alarm_email_set ? 1 : 0
  topic_arn = aws_sns_topic.alarms[0].arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

resource "aws_sns_topic" "billing_alarms" { # NOSONAR
  count    = local.alarm_email_set && var.billing_alarm_enabled ? 1 : 0
  provider = aws.billing
  name     = "go3d-billing-alarms${local.name_suffix}"
}

resource "aws_sns_topic_subscription" "billing_alarms_email" {
  count     = local.alarm_email_set && var.billing_alarm_enabled ? 1 : 0
  provider  = aws.billing
  topic_arn = aws_sns_topic.billing_alarms[0].arn
  protocol  = "email"
  endpoint  = var.alarm_email
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name          = "${var.lambda_function_name}-errors"
  alarm_description   = "Lambda errors for ${var.lambda_function_name}"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = var.lambda_error_alarm_threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.read.function_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = {
    Name = "${var.lambda_function_name}-errors"
  }
}

# A failed archive does not fail the request, so neither the Lambda nor the API alarms fire. The
# game service logs a line with this marker (GameService.ArchiveFailedMarker) instead; the filter
# counts it. A finished game without an archive expires after 30 days, so run the recovery job.
resource "aws_cloudwatch_log_metric_filter" "archive_failures" {
  name           = "${var.lambda_function_name}-archive-failures"
  log_group_name = aws_cloudwatch_log_group.lambda.name
  pattern        = "\"ARCHIVE_FAILED\""

  metric_transformation {
    name      = "ArchiveFailures"
    namespace = local.archive_metric_namespace
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "archive_failures" {
  alarm_name          = "${var.lambda_function_name}-archive-failures"
  alarm_description   = "Finished go3d games that could not be archived to S3; run the archive recovery job"
  namespace           = local.archive_metric_namespace
  metric_name         = aws_cloudwatch_log_metric_filter.archive_failures.metric_transformation[0].name
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = var.archive_failure_alarm_threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  # no ok_actions: the alarm clears after a quiet period, not when the game is archived
  alarm_actions = local.alarm_actions

  tags = {
    Name = "${var.lambda_function_name}-archive-failures"
  }
}

resource "aws_cloudwatch_metric_alarm" "lambda_init_duration" {
  count = var.lambda_insights_init_duration_alarm_enabled ? 1 : 0

  alarm_name          = "${var.lambda_function_name}-init-duration-p95"
  alarm_description   = "Lambda Insights init_duration p95 for ${var.lambda_function_name}"
  namespace           = "LambdaInsights"
  metric_name         = "init_duration"
  extended_statistic  = "p95"
  period              = 3600
  evaluation_periods  = 3
  datapoints_to_alarm = 1
  threshold           = var.lambda_init_duration_alarm_threshold_ms
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  unit                = "Milliseconds"

  dimensions = {
    function_name = aws_lambda_function.read.function_name
    version       = var.lambda_insights_function_version_dimension
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = {
    Name = "${var.lambda_function_name}-init-duration-p95"
  }
}

resource "aws_cloudwatch_metric_alarm" "api_errors" {
  for_each = local.api_error_alarms

  alarm_name          = "${var.api_name}-api-${each.key}"
  alarm_description   = each.value.description
  namespace           = "AWS/ApiGateway"
  metric_name         = each.key
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = each.value.threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    ApiId = aws_apigatewayv2_api.read.id
    Stage = aws_apigatewayv2_stage.default.name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = {
    Name = "${var.api_name}-api-${each.key}"
  }
}

resource "aws_cloudwatch_metric_alarm" "dynamodb_throttles" {
  for_each = local.dynamodb_alarm_operations

  alarm_name          = "go3d-dynamodb-${replace(each.key, "_", "-")}-throttles${local.name_suffix}"
  alarm_description   = "DynamoDB throttled requests for ${each.value.table_name} ${each.value.operation}"
  namespace           = "AWS/DynamoDB"
  metric_name         = "ThrottledRequests"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = var.dynamodb_alarm_threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    Operation = each.value.operation
    TableName = each.value.table_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = {
    Name = "go3d-dynamodb-${replace(each.key, "_", "-")}-throttles${local.name_suffix}"
  }
}

resource "aws_cloudwatch_metric_alarm" "dynamodb_system_errors" {
  for_each = local.dynamodb_alarm_operations

  alarm_name = (
    "go3d-dynamodb-${replace(each.key, "_", "-")}-system-errors${local.name_suffix}"
  )
  alarm_description   = "DynamoDB system errors for ${each.value.table_name} ${each.value.operation}"
  namespace           = "AWS/DynamoDB"
  metric_name         = "SystemErrors"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = var.dynamodb_alarm_threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    Operation = each.value.operation
    TableName = each.value.table_name
  }

  alarm_actions = local.alarm_actions
  ok_actions    = local.alarm_actions

  tags = {
    Name = "go3d-dynamodb-${replace(each.key, "_", "-")}-system-errors${local.name_suffix}"
  }
}

resource "aws_cloudwatch_metric_alarm" "monthly_cost" {
  count    = var.billing_alarm_enabled ? 1 : 0
  provider = aws.billing

  alarm_name          = "go3d-account-monthly-cost"
  alarm_description   = "Account-level estimated monthly AWS spend"
  namespace           = "AWS/Billing"
  metric_name         = "EstimatedCharges"
  statistic           = "Maximum"
  period              = 21600
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = var.billing_alarm_threshold_usd
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    Currency = var.billing_currency
  }

  alarm_actions = local.billing_alarm_actions
  ok_actions    = local.billing_alarm_actions

  tags = {
    Name = "go3d-account-monthly-cost"
  }
}

resource "aws_cloudwatch_query_definition" "lambda_baseline" {
  name = "go3d/read/lambda-baseline${local.name_suffix}"

  log_group_names = [
    aws_cloudwatch_log_group.lambda.name,
  ]

  query_string = <<-EOT
    filter @type = "REPORT"
    | stats
        pct(@duration, 50) as duration_p50_ms,
        pct(@duration, 95) as duration_p95_ms,
        pct(@duration, 99) as duration_p99_ms,
        max(@duration) as duration_max_ms,
        pct(@initDuration, 50) as init_p50_ms,
        pct(@initDuration, 95) as init_p95_ms,
        pct(@initDuration, 99) as init_p99_ms,
        max(@initDuration) as init_max_ms,
        count(*) as invocation_reports
  EOT
}

# Over the JSON access line that LambdaHandler logs per invocation (go3d.server.AccessLog): route
# template, status, durationMs, coldStart and the source IP.
resource "aws_cloudwatch_query_definition" "route_latency" {
  name = "go3d/read/route-latency${local.name_suffix}"

  log_group_names = [
    aws_cloudwatch_log_group.lambda.name,
  ]

  query_string = <<-EOT
    filter ispresent(route) and ispresent(durationMs)
    | stats
        pct(durationMs, 50) as duration_p50_ms,
        pct(durationMs, 95) as duration_p95_ms,
        max(durationMs) as duration_max_ms,
        count(*) as requests
      by route
    | sort requests desc
  EOT
}

resource "aws_cloudwatch_query_definition" "route_errors" {
  name = "go3d/read/route-errors${local.name_suffix}"

  log_group_names = [
    aws_cloudwatch_log_group.lambda.name,
  ]

  query_string = <<-EOT
    filter ispresent(route) and status >= 400
    | stats count(*) as errors by route, status
    | sort errors desc
  EOT
}

# One page for the monitoring gates: API errors and latency, Lambda errors and duration,
# DynamoDB throttles, system errors and latency, failed archives and (production) account spend.
resource "aws_cloudwatch_dashboard" "go3d" {
  dashboard_name = "go3d${local.name_suffix}"

  dashboard_body = jsonencode({
    widgets = concat(
      [
        {
          type   = "metric"
          x      = 0
          y      = 0
          width  = 12
          height = 6
          properties = {
            title  = "API requests and errors"
            region = var.aws_region
            view   = "timeSeries"
            stat   = "Sum"
            period = 300
            metrics = [
              for metric in ["Count", "4xx", "5xx"] :
              ["AWS/ApiGateway", metric, "ApiId", aws_apigatewayv2_api.read.id, "Stage", aws_apigatewayv2_stage.default.name]
            ]
          }
        },
        {
          type   = "metric"
          x      = 12
          y      = 0
          width  = 12
          height = 6
          properties = {
            title  = "API latency (ms)"
            region = var.aws_region
            view   = "timeSeries"
            period = 300
            metrics = [
              for metric, stat in { Latency = "p95", IntegrationLatency = "p95" } :
              ["AWS/ApiGateway", metric, "ApiId", aws_apigatewayv2_api.read.id, "Stage", aws_apigatewayv2_stage.default.name, { stat = stat, label = "${metric} ${stat}" }]
            ]
          }
        },
        {
          type   = "metric"
          x      = 0
          y      = 6
          width  = 12
          height = 6
          properties = {
            title  = "Lambda invocations, errors and throttles"
            region = var.aws_region
            view   = "timeSeries"
            stat   = "Sum"
            period = 300
            metrics = concat(
              [
                for metric in ["Invocations", "Errors", "Throttles"] :
                ["AWS/Lambda", metric, "FunctionName", aws_lambda_function.read.function_name]
              ],
              [
                for name in aws_lambda_function.archive_recovery[*].function_name :
                ["AWS/Lambda", "Errors", "FunctionName", name, { label = "archive recovery errors" }]
              ]
            )
          }
        },
        {
          type   = "metric"
          x      = 12
          y      = 6
          width  = 12
          height = 6
          properties = {
            title  = "Lambda duration (ms)"
            region = var.aws_region
            view   = "timeSeries"
            period = 300
            metrics = [
              for stat in ["p50", "p95", "p99"] :
              ["AWS/Lambda", "Duration", "FunctionName", aws_lambda_function.read.function_name, { stat = stat, label = stat }]
            ]
          }
        },
        {
          type   = "metric"
          x      = 0
          y      = 12
          width  = 8
          height = 6
          properties = {
            title  = "DynamoDB throttled requests"
            region = var.aws_region
            view   = "timeSeries"
            stat   = "Sum"
            period = 300
            metrics = [
              for operation in values(local.dynamodb_alarm_operations) :
              ["AWS/DynamoDB", "ThrottledRequests", "TableName", operation.table_name, "Operation", operation.operation]
            ]
          }
        },
        {
          type   = "metric"
          x      = 8
          y      = 12
          width  = 8
          height = 6
          properties = {
            title  = "DynamoDB system errors"
            region = var.aws_region
            view   = "timeSeries"
            stat   = "Sum"
            period = 300
            metrics = [
              for operation in values(local.dynamodb_alarm_operations) :
              ["AWS/DynamoDB", "SystemErrors", "TableName", operation.table_name, "Operation", operation.operation]
            ]
          }
        },
        {
          type   = "metric"
          x      = 16
          y      = 12
          width  = 8
          height = 6
          properties = {
            title  = "DynamoDB request latency p95 (ms)"
            region = var.aws_region
            view   = "timeSeries"
            stat   = "p95"
            period = 300
            metrics = [
              for operation in values(local.dynamodb_alarm_operations) :
              ["AWS/DynamoDB", "SuccessfulRequestLatency", "TableName", operation.table_name, "Operation", operation.operation]
            ]
          }
        },
        {
          type   = "metric"
          x      = 0
          y      = 18
          width  = 12
          height = 6
          properties = {
            title   = "Failed archives of finished games"
            region  = var.aws_region
            view    = "timeSeries"
            stat    = "Sum"
            period  = 300
            metrics = [[local.archive_metric_namespace, aws_cloudwatch_log_metric_filter.archive_failures.metric_transformation[0].name]]
          }
        },
      ],
      # billing metrics exist only in us-east-1 and only for the account, so staging leaves them out
      var.billing_alarm_enabled ? [
        {
          type   = "metric"
          x      = 12
          y      = 18
          width  = 12
          height = 6
          properties = {
            title   = "Account estimated charges (${var.billing_currency})"
            region  = "us-east-1"
            view    = "timeSeries"
            stat    = "Maximum"
            period  = 21600
            metrics = [["AWS/Billing", "EstimatedCharges", "Currency", var.billing_currency]]
          }
        },
      ] : []
    )
  })
}
