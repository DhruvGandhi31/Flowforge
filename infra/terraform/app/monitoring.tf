# One alarm on run failures. Finalize ends the execution in a Fail state whenever the run is not
# succeeded, so failed and timed-out runs show up in the Step Functions execution metrics.

resource "aws_sns_topic" "alerts" {
  name = "${var.project}-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email" # AWS sends a confirmation email; alerts start after it is confirmed
  endpoint  = var.alert_email
}

resource "aws_cloudwatch_metric_alarm" "run_failures" {
  alarm_name          = "${var.project}-run-failures"
  alarm_description   = "At least one FlowForge run failed, timed out or was aborted in 5 minutes."
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  threshold           = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]

  metric_query {
    id          = "bad_runs"
    expression  = "failed + timed_out + aborted"
    label       = "Failed, timed-out or aborted runs"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = {
      failed    = "ExecutionsFailed"
      timed_out = "ExecutionsTimedOut"
      aborted   = "ExecutionsAborted"
    }
    content {
      id = metric_query.key
      metric {
        namespace   = "AWS/States"
        metric_name = metric_query.value
        period      = 300
        stat        = "Sum"
        dimensions = {
          StateMachineArn = aws_sfn_state_machine.runs.arn
        }
      }
    }
  }
}
