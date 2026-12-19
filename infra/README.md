# infra

Everything needed to run WarmRoute on AWS. The step-by-step guide for a first deployment is [docs/AWS_SETUP.md](../docs/AWS_SETUP.md).

| Path | What it is |
|---|---|
| `template.yaml` | One CloudFormation template for the whole stack (64 resources). Validated with `cfn-lint`. |
| `lambda/healthcheck.py` | The 5-minute health check. Also inlined in the template (`ZipFile`) so the console can deploy it without packaging; `tests/test_healthcheck_lambda.py` fails if the two differ. |
| `systemd/warmroute-backup.*` | The backup service and its 6-hour timer, installed on the instance by the template's user data. |

## Deploy

Console: **CloudFormation** → **Create stack** → **Upload a template file** → `infra/template.yaml`.

SAM CLI:

```bash
sam deploy --guided --template-file infra/template.yaml --stack-name warmroute --region ap-south-1 --capabilities CAPABILITY_IAM
```

Parameters: `RepoUrl`, `RepoBranch`, `AlertEmail`, `InstanceType` (`t4g.small` or `t3.small`), `CloudFrontPrefixListId` (look it up first, see the guide), and optional `DemoTextsEmail`, `EnableSms`, `DataVolumeSize`, `CacheStaticFiles`, `PriceClass`, `MetricsTransport`.

Outputs: the real and demo URLs, the Elastic IP, the instance ID, a Session Manager link, the three bucket names, both topic ARNs and the dashboard link.

## What it creates

- **EC2** (Amazon Linux 2023, IMDSv2 only), a 16 GiB root volume and a separate encrypted data volume at `/data` that survives instance replacement, an **Elastic IP**, an instance role with least privilege (same statements as `docs/aws/instance-role-policy.json`) plus `AmazonSSMManagedInstanceCore` for Session Manager.
- User data installs Docker and git, formats and mounts `/data` (only if it has no filesystem), clones `RepoUrl`, builds the image and runs two containers with `--restart always` and the `awslogs` log driver: **real** on 8080 (`/data/real`) and **demo** on 8081 (`/data/demo`, `DEMO_MODE=true`). It writes `/usr/local/bin/warmroute-run` for restarts and updates.
- **Security group**: TCP 8080 to 8081 from the CloudFront origin-facing prefix list only. No SSH.
- **Two CloudFront distributions** (real, demo): managed `CachingDisabled` and `AllViewer` policies, 60-second origin read timeout, redirect to HTTPS. With `CacheStaticFiles=true`, `/vendor/*` and `/fonts/*` use `CachingOptimized`.
- **S3**: photos (expire after 8 days), archive (DUSIB reports; spoken-alert cache expires after 30 days), backups (versioned, 30 days). All private, encrypted, TLS only. Archive and backup buckets are retained when the stack is deleted.
- **SNS**: the alert topic with an email subscription, and the demo topic.
- **Parameter Store**: every setting under `/warmroute/real/` and `/warmroute/demo/`, including the CloudFront URLs, and `/warmroute/health/state` for the health check.
- **Lambda + EventBridge Scheduler**: the health check every 5 minutes.
- **CloudWatch**: three log groups (30 days), a dashboard, alarms for the site being down, stale DUSIB data, escalations, routing fallbacks, and EC2 auto-recovery.
- **Data Lifecycle Manager**: daily snapshots at 02:00 IST, 7 kept.

## How the site learns its own URL

CloudFront points at the Elastic IP's public DNS name (`ec2-<ip>.<region>.compute.amazonaws.com`), which the template builds from the address. So the distributions do not depend on the instance, the template can write their URLs to Parameter Store first, and the instance starts with the right `PUBLIC_URL`. On a custom domain, change `PUBLIC_URL` and `DEMO_URL` in Parameter Store and run `sudo warmroute-run`.

## Not included on purpose

Cognito, DynamoDB, RDS, Step Functions, Bedrock, Amplify and ECS are not used: the app is one process with SQLite on EBS, which fits a city pilot. AWS WAF is optional hardening (see the guide, step 16).

## Checks run without an AWS account

```bash
cfn-lint --regions ap-south-1 us-east-1 -- infra/template.yaml
```

The user data and `warmroute-run` scripts were extracted from the template and checked with `bash -n`. Nothing here has been deployed to a real account; the guide's step 13 lists what to verify after the first deploy.
