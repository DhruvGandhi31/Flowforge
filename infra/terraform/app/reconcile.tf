# Reconciliation: an execution that is aborted, or hits the state machine timeout, never reaches
# its Finalize state. EventBridge reports how every execution ended; the worker then finalizes the
# run (a no-op if it is already terminal). The execution name is the run id.

resource "aws_cloudwatch_event_rule" "execution_ended_badly" {
  name        = "${var.project}-execution-ended-badly"
  description = "Close the run record of a failed, timed-out or aborted execution."
  event_pattern = jsonencode({
    source        = ["aws.states"]
    "detail-type" = ["Step Functions Execution Status Change"]
    detail = {
      stateMachineArn = [aws_sfn_state_machine.runs.arn]
      status          = ["FAILED", "TIMED_OUT", "ABORTED"]
    }
  })
}

resource "aws_cloudwatch_event_target" "finalize" {
  rule = aws_cloudwatch_event_rule.execution_ended_badly.name
  arn  = aws_lambda_function.worker.arn

  input_transformer {
    input_paths = {
      run_id = "$.detail.name"
      status = "$.detail.status"
    }
    input_template = "{\"action\":\"finalize\",\"run_id\":<run_id>,\"failure\":{\"Error\":<status>}}"
  }
}

resource "aws_lambda_permission" "reconcile" {
  statement_id  = "AllowExecutionStatusEvents"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.worker.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.execution_ended_badly.arn
}
