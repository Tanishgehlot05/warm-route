# WarmRoute: Finch and AWS service checks

Use synthetic data. The Finch run does not deploy the CloudFormation template. A Finch run proves local packaging and the
demo flow, not an AWS deployment.

## Finch, no AWS account needed

After installing [Finch for Ubuntu](https://runfinch.com/docs/managing-finch/linux/installation/#ubuntu),
run from this checkout. This uses a fresh anonymous data volume, never the real DB.
It binds only to loopback and avoids the usual 8080/8081 ports.

```bash
sudo systemctl start finch.service finch-buildkit.service
sudo finch build -t warmroute:finch-service-tests .
sudo finch run --rm --name warmroute-finch-demo \
  -p 127.0.0.1:18949:8080 -e DEMO_MODE=true \
  -e AWS_ENABLED=false -e DUSIB_ENABLED=false -e SMS_ENABLED=false \
  warmroute:finch-service-tests
```

In a second terminal: `curl -fsS http://127.0.0.1:18949/api/health`.
Open `http://127.0.0.1:18949/demo`, run the simulated decline, reroute, accept,
volunteer and handover steps, and show Finch alongside the browser in the recording.
The existing local test suite runs with `python3 -m unittest discover -s tests -t .`;
its AWS adapters are fake and don't prove cloud access.

## Live, without the CloudFormation stack

Use a temporary non-root AWS CLI profile (e.g. `aws login --profile warmroute-smoke`
with an authorized IAM identity). Never paste credentials into a terminal command,
chat, GitHub, or the container image. The preflight verifies the account through
STS before calling any metered services. It does not create AWS infrastructure,
write logs to CloudWatch, change billing, or send SMS.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# Needed when the profile uses the AWS CLI aws login credential provider:
.venv/bin/pip install "boto3[crt]==1.45.5"
.venv/bin/python scripts/smoke_aws_services.py --live --profile warmroute-smoke \
  --account YOUR_12_DIGIT_TEST_ACCOUNT --region ap-south-1
```

This checks real Polly synthesis, Amazon Location routing and both image label APIs.
To test S3, add `--test-bucket YOUR_DEDICATED_PRIVATE_TEST_BUCKET`: it uploads a
generated square under a unique test prefix, reads it back, and deletes it (including
the exact version when versioned). To test SNS, add `--test-topic YOUR_TEST_TOPIC_ARN`
only if its sole subscription is your own confirmed test inbox. It sends one
clearly labeled message; check the inbox independently. Neither optional check
creates resources. Do not use production buckets or topics.

A PASS in this script proves a service call works for the test identity, not the
app's EC2 role or a deployed workflow. For app-level evidence, repeat the synthetic
workflow with the approved AWS settings in an isolated environment and verify app
activity and actual outputs as described in [AWS_SETUP.md](AWS_SETUP.md#9-check-that-each-aws-feature-works).
Record untested or blocked calls separately. CloudFront, infrastructure, metrics,
and scheduled backups need a real deployment or separate authorized checks.
