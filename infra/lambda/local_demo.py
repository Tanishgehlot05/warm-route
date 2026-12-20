"""SAM-only entry point. The production handler and its networking checks are reused."""
import healthcheck


class DiscardMetrics:
    def put_metric_data(self, **kwargs):
        pass


def handler(event, context):
    # Sentinels make any accidental SNS or Parameter Store operation fail locally.
    return healthcheck.handler(event, context, clients={
        "cloudwatch": DiscardMetrics(), "sns": object(), "ssm": object(),
    })
