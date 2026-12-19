"""Run WarmRoute locally with FAKE AWS clients (tests/fakeaws.py). For testing only.

Nothing here reaches AWS and no AWS account is needed. Every AWS code path (routing,
S3 photos and archive, SNS, Polly, Rekognition) runs against in-memory fakes, and the
demo page labels the calls "fake". Use it to try the AWS features before deploying.

    DEMO_MODE=true PORT=8770 DATA_DIR=/tmp/wr-demo python scripts/dev_fake_aws.py
"""
from __future__ import annotations

import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tests.fakeaws import FakeAws  # noqa: E402
from warmroute.app import App  # noqa: E402
from warmroute.config import Settings  # noqa: E402
from warmroute.server import serve  # noqa: E402


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    s = Settings.from_env()
    s.aws_enabled = True
    s.photo_store, s.photo_bucket = "s3", s.photo_bucket or "fake-photos"
    s.archive_bucket = s.archive_bucket or "fake-archive"
    s.sns_alert_topic_arn = s.sns_alert_topic_arn or "arn:aws:sns:ap-south-1:000000000000:fake-alerts"
    s.sns_demo_topic_arn = s.sns_demo_topic_arn or "arn:aws:sns:ap-south-1:000000000000:fake-demo"
    s.sms_enabled = True
    s.polly_enabled = s.rekognition_enabled = True
    app = App(s, aws_factory=FakeAws())
    httpd = serve(app, s.host, s.port)
    print(f"WarmRoute with FAKE AWS clients on http://localhost:{s.port} (no real AWS calls)")
    token = app.bootstrap_token()
    if token:
        print(f"First run: create the administrator at http://localhost:{s.port}/app#/setup/{token}")
    if s.background_jobs:
        app.start_background()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        app.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
