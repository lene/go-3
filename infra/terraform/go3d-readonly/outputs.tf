output "api_base_url" {
  description = "Base invoke URL for the read-only HTTP API."
  value       = aws_apigatewayv2_stage.default.invoke_url
}

output "api_id" {
  description = "API Gateway HTTP API ID."
  value       = aws_apigatewayv2_api.read.id
}

output "lambda_function_arn" {
  description = "ARN of the read-only Lambda function."
  value       = aws_lambda_function.read.arn
}

output "lambda_function_name" {
  description = "Name of the read-only Lambda function."
  value       = aws_lambda_function.read.function_name
}

output "active_games_table_name" {
  description = "DynamoDB active games table name."
  value       = aws_dynamodb_table.active_games.name
}

output "players_table_name" {
  description = "DynamoDB players table name."
  value       = aws_dynamodb_table.players.name
}

output "archive_bucket_name" {
  description = "S3 archive bucket name."
  value       = aws_s3_bucket.archive.bucket
}

output "model_bucket_name" {
  description = "S3 bucket of the promoted model generations and match logs."
  value       = aws_s3_bucket.models.bucket
}

output "status_bucket_name" {
  description = "S3 bucket of the public training status page, public-read under status/."
  value       = aws_s3_bucket.status.bucket
}

output "status_page_url" {
  description = "HTTPS URL of the public training status page."
  value       = "https://${aws_s3_bucket.status.bucket_regional_domain_name}/${aws_s3_object.status_page.key}"
}

output "training_instance_profile_name" {
  description = "Instance profile of the cloud-run training hosts."
  value       = aws_iam_instance_profile.training.name
}

output "training_terminate_role_arn" {
  description = "Role that the termination schedule of each cloud-run training host assumes."
  value       = aws_iam_role.training_terminate.arn
}

output "training_limit_parameter_names" {
  description = "SSM parameters of the cloud-run cost limits in USD: per run and per month."
  value = {
    run   = aws_ssm_parameter.training_run_limit.name
    month = aws_ssm_parameter.training_month_limit.name
  }
}

output "lambda_log_group_name" {
  description = "CloudWatch log group for the read-only Lambda function."
  value       = aws_cloudwatch_log_group.lambda.name
}

output "api_log_group_name" {
  description = "CloudWatch log group for HTTP API access logs."
  value       = aws_cloudwatch_log_group.api.name
}

output "lambda_baseline_query_name" {
  description = "CloudWatch Logs Insights query definition for Lambda baseline metrics."
  value       = aws_cloudwatch_query_definition.lambda_baseline.name
}

output "route_query_names" {
  description = "CloudWatch Logs Insights query definitions for per-route latency and errors."
  value = [
    aws_cloudwatch_query_definition.route_latency.name,
    aws_cloudwatch_query_definition.route_errors.name,
  ]
}

output "archive_recovery_function_name" {
  description = "Lambda function of the manual archive recovery job; null unless write routes are enabled."
  value       = one(aws_lambda_function.archive_recovery[*].function_name)
}

output "dashboard_name" {
  description = "CloudWatch dashboard of the go3d stack."
  value       = aws_cloudwatch_dashboard.go3d.dashboard_name
}

output "alarm_names" {
  description = "CloudWatch alarm names managed by this stack."
  value = concat(
    [aws_cloudwatch_metric_alarm.lambda_errors.alarm_name],
    [aws_cloudwatch_metric_alarm.archive_failures.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.api_errors : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.dynamodb_throttles : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.dynamodb_system_errors : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.lambda_init_duration : alarm.alarm_name],
    [for alarm in aws_cloudwatch_metric_alarm.monthly_cost : alarm.alarm_name],
  )
}
