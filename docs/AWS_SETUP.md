# Put WarmRoute on AWS

This guide is for someone who has never deployed anything on AWS. It takes about an hour, most of it waiting.
When you finish, you will have:

- the real site at `https://<something>.cloudfront.net`
- the demo at `https://<something-else>.cloudfront.net/demo`
- an email to you when the site goes down, the DUSIB data goes stale, or rescues get escalated

Everything is created by one CloudFormation template, [`infra/template.yaml`](../infra/template.yaml), so you can delete it all in one step at the end.

Work in the **Asia Pacific (Mumbai) `ap-south-1`** region throughout. Commands are for the AWS CLI. Every command also has a console route described next to it.

> **Before you start:** none of this was run against a real AWS account while it was written. The template passes `cfn-lint`, and the app was tested against fake AWS clients. Step 13 lists what to check on the account, in order.

## What it costs

These are rough estimates for `ap-south-1`. Check them in the [AWS Pricing Calculator](https://calculator.aws/) before you start, because prices change.

| Item | About, per month |
|---|---|
| EC2 `t4g.small`, running all month | $10 to $13 |
| EBS: 16 GiB root + 20 GiB data (gp3), plus 7 daily snapshots | $3 to $5 |
| Public IPv4 address (the Elastic IP) | about $3.60 |
| CloudWatch: about 25 custom metrics, 1 dashboard, 5 alarms, logs | $5 to $10 |
| CloudFront, S3, Lambda, Scheduler, Parameter Store, SNS email | usually inside the free allowances at pilot traffic |
| Amazon Location routes, Polly, Rekognition | cents for a demo; they scale with use |
| SMS to Indian numbers (only if you turn SMS on) | charged per message |

Expect **$25 to $40 a month** with the instance running all the time. Stopping the instance saves the EC2 part but the site goes offline.

## 1. Create the account and a budget alert

1. Go to <https://aws.amazon.com/> and create an account (it needs a card). Sign in as the **root user** (the email you signed up with).
2. Turn on multi-factor authentication for the root user: account menu (top right) → **Security credentials** → **Assign MFA device**.
3. Set a budget alert of **$10**: search for **Budgets** → **Create budget** → **Use a template** → **Monthly cost budget**. Amount: `10`. Email: yours. Create.
   This stack costs more than $10 a month, so the alert is an early warning. It will fire within the first few weeks. Make a second budget at `40` so that you hear about anything unexpected.
4. Never create access keys for the root user.

## 2. Create an admin user for everyday work

1. Search for **IAM Identity Center** → **Enable**. (If your account belongs to an organization that already uses it, ask its admin.)
2. **Users** → **Add user**. Use your own name and email. Finish, then open the invitation email and set a password.
3. **Permission sets** → **Create permission set** → **Predefined** → `AdministratorAccess`.
4. **AWS accounts** → select your account → **Assign users or groups** → your user → the permission set.
5. Sign out of root. From now on sign in through the **AWS access portal URL** that Identity Center shows on its dashboard.

For the CLI on your computer:

```bash
aws configure sso
```

Answer with the access portal URL and region `ap-south-1`, and name the profile `warmroute`. Then:

```bash
export AWS_PROFILE=warmroute AWS_REGION=ap-south-1
```

```bash
aws sts get-caller-identity
```

If you would rather not install the CLI, open **CloudShell** (the `>_` icon in the console's top bar) in `ap-south-1`. It is already signed in as you.

## 3. Check what the template expects in this region

**A default VPC.** New accounts have one in every region. Check:

```bash
aws ec2 describe-vpcs --filters Name=is-default,Values=true --query "Vpcs[].VpcId"
```

If the list is empty: **VPC** console → **Your VPCs** → **Actions** → **Create default VPC**.

**The CloudFront prefix list ID.** The instance accepts traffic only from CloudFront, and the template needs the ID of the list of CloudFront's addresses in your region:

```bash
aws ec2 describe-managed-prefix-lists --filters Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing --query "PrefixLists[0].PrefixListId" --output text
```

It prints something like `pl-xxxxxxxx`. Keep it for step 5. (Console: **VPC** → **Managed prefix lists**, search `cloudfront`.)

The template opens ports 8080 to 8081 in **one** rule. A rule that references this prefix list counts as many rules against the security group's limit of 60, so do not add a second CloudFront rule.

**Hindi voices in Polly:**

```bash
aws polly describe-voices --language-code hi-IN --query "Voices[].[Id,SupportedEngines]"
```

WarmRoute asks for `Kajal` with the `neural` engine. At first use it checks this list itself and picks another Hindi voice (for example `Aditi`, standard engine) if Kajal is not offered.

**Amazon Location routes in Delhi** (two points in central Delhi):

```bash
aws geo-routes calculate-routes --origin 77.2090 28.6139 --destination 77.2310 28.6129 --travel-mode Car --query "Routes[0].Summary"
```

A distance and duration mean routing works here. If you get an error, keep going: WarmRoute falls back to Google (if you add a key) or to straight-line distance, and says so on screen.

## 4. Check the code the server will run

The instance clones the repository and builds it. The template's default is `https://github.com/Tanishgehlot05/warm-route.git`, branch `main`.

- The repository must be **public**, or the clone fails. (A private repository needs a deploy key, which this template does not set up.)
- The `aws-integration` work must be merged into the branch you deploy. If you deploy before it is merged, set **RepoBranch** to `aws-integration`.

## 5. Deploy the stack

### From the console

1. Search for **CloudFormation** → **Create stack** → **With new resources**.
2. **Upload a template file** → choose `infra/template.yaml` → **Next**.
3. Stack name: `warmroute`. Fill in the parameters:

   | Parameter | Value |
   |---|---|
   | RepoUrl, RepoBranch | see step 4 |
   | AlertEmail | the address that should get alerts |
   | DemoTextsEmail | optional: an address that receives the demo's "texts" as email |
   | EnableSms | `false` for now (step 10) |
   | InstanceType | `t4g.small` (ARM, cheaper) or `t3.small` |
   | DataVolumeSize | `20` |
   | CloudFrontPrefixListId | the `pl-...` from step 3 |
   | CacheStaticFiles | `true` |
   | PriceClass | `PriceClass_200` (includes India) |
   | MetricsTransport | `emf` (step 13 says when to change it) |

4. **Next** → leave the defaults → tick **I acknowledge that AWS CloudFormation might create IAM resources** → **Submit**.

### Or with the SAM CLI

```bash
sam deploy --guided --template-file infra/template.yaml --stack-name warmroute --region ap-south-1 --capabilities CAPABILITY_IAM
```

It asks for the same parameters. Say `Y` to saving the answers so that later updates are just `sam deploy`.

### While it runs (15 to 25 minutes)

The two CloudFront distributions take the longest. The instance waits for them, because it is told their addresses before it starts. When the status is **CREATE_COMPLETE**, open the **Outputs** tab: it has `RealSiteUrl`, `DemoUrl`, the bucket names, the topic ARNs and links to the dashboard and Session Manager.

The instance needs another 3 to 5 minutes after that to install Docker, clone and build. Until then CloudFront answers `502`.

If the stack fails, the **Events** tab shows the first resource that failed, with the reason. Fix it, delete the failed stack (step 15) and create it again.

## 6. Confirm the alert email

AWS sends **"AWS Notification - Subscription Confirmation"** to AlertEmail (and to DemoTextsEmail if you set it). Click **Confirm subscription**. Without that, no alert reaches you.

## 7. Open the site and create the administrator

1. Open `RealSiteUrl`. The landing page should show last night's DUSIB count.
2. The first start prints a one-time link to create the DUSIB administrator account. To read it, open the **SessionManager** link from the Outputs (or **EC2** → the instance → **Connect** → **Session Manager** → **Connect**) and run:

   ```bash
   sudo docker logs warmroute-real 2>&1 | grep -i setup
   ```

   The logs also go to CloudWatch: **CloudWatch** → **Log groups** → `/warmroute/warmroute/real`.
3. Open the link and create the administrator. Then follow "Roles and first-time setup" in the README.

There is no SSH. Port 22 is closed, and Session Manager is the way in.

## 8. Settings live in Parameter Store

The containers start with only `AWS_ENABLED`, `AWS_REGION` and `SSM_PREFIX`. Everything else comes from **Systems Manager** → **Parameter Store**, under `/warmroute/real/` and `/warmroute/demo/`. The template creates these:

| Name | Real | Demo |
|---|---|---|
| `PUBLIC_URL` | the real CloudFront URL | the demo CloudFront URL |
| `DEMO_URL` | the demo URL + `/demo` | same |
| `TRUST_PROXY` | `true` | `true` |
| `ROUTING_PROVIDER` | `auto` | `auto` |
| `PHOTO_STORE`, `PHOTO_BUCKET` | `s3`, the photo bucket | same bucket, `demo/photos/` prefix |
| `ARCHIVE_BUCKET` | the archive bucket | same |
| `BACKUP_BUCKET` | the backup bucket | (not set) |
| `SNS_ALERT_TOPIC_ARN` | the alert topic | (not set) |
| `SNS_DEMO_TOPIC_ARN` | (not set) | the demo topic |
| `SMS_ENABLED` | the EnableSms parameter | `true` (demo texts go to the demo topic, never to a user's phone) |
| `POLLY_ENABLED`, `REKOGNITION_ENABLED`, `EMF_METRICS` | `true` | `true` |
| `METRICS_TRANSPORT` | the MetricsTransport parameter | same |
| `LOG_FORMAT` | `json` | `json` |
| `DEMO_ARCHIVE_NIGHT` | (not set) | `latest` |

To change a setting: edit the parameter in the console, then restart the containers from a Session Manager shell:

```bash
sudo warmroute-run
```

A real environment variable always wins over a parameter. `warmroute-run --update` pulls the newest code from the branch first, rebuilds and restarts both containers.

**Optional Google key.** To use Google as a second routing provider after Amazon Location, create a **SecureString** parameter `/warmroute/real/GOOGLE_MAPS_API_KEY` with the key as its value (console: **Create parameter** → Type **SecureString**). Never put it in the template, a file or a chat. Then run `sudo warmroute-run`.

### About the site's own address

The app needs to know its public address (`PUBLIC_URL`) for invite links, secure cookies and the links in texts. The CloudFront address only exists once CloudFront has been created, and CloudFront needs the server's address as its origin. The template solves this by pointing CloudFront at the Elastic IP's public DNS name, which is known before the instance exists, and by writing the CloudFront URLs into Parameter Store before the instance starts. You do not need to do anything.

If you later put the site on your own domain (a CloudFront alternate domain name with an ACM certificate in `us-east-1`), update `PUBLIC_URL` and `DEMO_URL` in Parameter Store and run `sudo warmroute-run`.

## 9. Check that each AWS feature works

Use the demo first: its **AWS activity** strip shows every AWS call as it happens, newest first.

1. Open `DemoUrl` and press **Start the demo**. The strip should say "No AWS calls yet", then list calls with the region `ap-south-1`. If it says "AWS not configured on this machine", the container did not get `AWS_ENABLED=true`.
2. Run the five demo steps. You should see:
   - **Amazon Location Service**: CalculateRouteMatrix when Helper 1 reports, CalculateRoutes for the route line
   - **Amazon Polly**: SynthesizeSpeech when the operator and Helper 2 are alerted (the alert is spoken in Hindi after the chime)
   - **Amazon SNS**: Publish for the demo text (only when an operator or Helper 2 has ticked **Also text me for urgent requests** in Profile) (to the demo topic, or to your DemoTextsEmail)
   - **Amazon S3**: PutObject if you attach a photo; GetObject/ListObjectsV2 for the archived DUSIB night after Reset
   - **Amazon Rekognition**: DetectModerationLabels and DetectLabels for a photo
3. A line tagged **failed** names the error code (for example `AccessDeniedException`). The rescue still continues: routing falls back to straight-line distance and alerts fall back to a beep.
4. **Reset demo** clears the strip.

On the real site, the request sheet says which routing provider ranked the shelters ("Routes: Amazon Location Service").

Demo limits: 20 SNS messages and 40 Polly requests an hour. After that the strip shows "skipped" and the demo uses beeps.

## 10. SMS (optional, read all of this first)

Texts are a backup to the app, never the only alert. They go only to operators and ride-giving helpers who tick **Also text me for urgent requests** in Profile, at most 6 per person an hour and 100 a day in total.

Three things stand between you and working texts to Indian numbers:

1. **The SMS sandbox.** New accounts can only text phone numbers they have verified. **SNS** → **Text messaging (SMS)** → **Sandbox destination phone numbers** → add and verify a number. To text anyone, choose **Exit SMS sandbox** and submit the request (AWS asks how you collect consent and what you send).
2. **DLT registration (India).** Indian carriers block SMS whose sender and template are not registered on a DLT platform (TRAI rules). Register your organization (entity) and the two message templates. The texts WarmRoute sends are in `warmroute/alerts.py` (`SMS_TEXT`); the registered template must match them, with `{url}` as the variable. Then add these parameters under `/warmroute/real/`:
   - `SMS_DLT_ENTITY_ID`
   - `SMS_DLT_TEMPLATE_OPERATOR` (the "new rescue request" text)
   - `SMS_DLT_TEMPLATE_HELPER` (the "needs a ride" text)
   - `SMS_SENDER_ID` (your registered header, if you have one)
3. **Spending limit.** **SNS** → **Text messaging (SMS)** → **Edit** account spend limit. The default is low (often $1 a month). Raise it to what you are willing to spend.

Then set `SMS_ENABLED=true` (update the stack with **EnableSms** = `true`, which also grants the instance permission to text phone numbers) and run `sudo warmroute-run`.

For a demo, `DEMO_SMS_SINK` under `/warmroute/demo/` (a comma-separated list of your own verified numbers, with `+91`) sends the demo's texts there, prefixed `[demo]`. Without it, demo texts go to the demo topic.

## 11. Backups and recovery

Three layers, all automatic:

- **SQLite backups to S3 every 6 hours** (`scripts/backup.sh`, run by a systemd timer): `backups/real/` and `backups/demo/` in the backup bucket, kept 30 days. Check with:

  ```bash
  sudo systemctl list-timers warmroute-backup.timer
  ```

  ```bash
  sudo systemctl start warmroute-backup.service && sudo journalctl -u warmroute-backup.service -n 20
  ```

- **EBS snapshots** of both volumes every day at 02:00 IST, keeping 7 (Data Lifecycle Manager).
- **The DUSIB archive**: every report the real site reads is saved raw under `archive/dusib/`. If a live read fails, the site loads the newest archived copy and still marks the data as not live. To look at the archive:

  ```bash
  sudo docker exec warmroute-real python scripts/replay_from_archive.py --list
  ```

To restore a database backup: download the `.db.gz`, stop the container (`sudo docker stop warmroute-real`), unzip it over `/data/real/warmroute.db`, delete `/data/real/warmroute.db-wal` and `-shm` if they exist, and run `sudo warmroute-run`.

## 12. Monitoring

- **Dashboard**: the `DashboardUrl` output. Health check results, DUSIB data age, rescues, time until a shelter accepts, routing fallbacks, failed AWS calls by service, CPU.
- **Health check**: a Lambda function runs every 5 minutes from outside the server, loads `/api/health` and `/api/status` on both sites through CloudFront, and emails you once when a site goes down, when data goes stale, and when it recovers.
- **Alarms** (emailed): real site down for 10 minutes, DUSIB data older than 3 hours, 3 or more escalations in an hour, more than 10 routing fallbacks in 15 minutes. A failed system status check makes EC2 move the instance to healthy hardware.
- **The app's own alerts** (emailed): an escalated rescue (shelter codes and counts only, never names or locations), DUSIB data stale for over 3 hours, routing on fallback for over 10 minutes, and when each of those recovers.

## 13. What to check on the account

These could not be checked without an account. Go through them once after the first deploy:

1. **Metrics appear.** After a demo run, open **CloudWatch** → **Metrics** → **All metrics** → `WarmRoute`. If `RescuesCreated` and friends are missing after 10 minutes (the Lambda's `HealthOk` will be there), the log driver is not turning the metric lines into metrics. Update the stack with **MetricsTransport** = `api` and run `sudo warmroute-run`. The app then sends one PutMetricData call a minute instead.
2. **Routing in Delhi**: step 3's command, and "Routes: Amazon Location Service" on the request sheet.
3. **The Hindi voice**: the demo's spoken alert, and which voice the strip names.
4. **Live updates through CloudFront**: during the demo, the operator phone should update without a reload. (The server sends a keep-alive every 20 seconds, inside CloudFront's 60-second limit.)
5. **Instance permissions**: no `AccessDenied` lines in the strip or in the log groups.
6. **Backups**: one file in the backup bucket after the first 15 minutes.
7. **Snapshots**: **EC2** → **Snapshots** the next morning.
8. **The health check**: **Lambda** → `warmroute-healthcheck` → **Monitor**, one run every 5 minutes, no errors.

## 14. Updating the code

From a Session Manager shell:

```bash
sudo warmroute-run --update
```

To change the template (for example the instance type), edit the parameters with **CloudFormation** → the stack → **Update** → **Use existing template**, or run `sam deploy` again. Changing the instance type stops and starts the instance; the data volume and its contents stay.

## 15. Tearing it all down

1. Empty the photo bucket (**S3** → the bucket → **Empty**). The archive and backup buckets are kept on purpose when the stack is deleted, so the data survives a mistake.
2. **CloudFormation** → the stack → **Delete**. This takes 10 to 20 minutes because of CloudFront.
3. Delete what the stack keeps by design, when you are sure:
   - the archive and backup buckets (empty them first)
   - the **data volume**: **EC2** → **Volumes**, the 20 GiB volume in state *available*
   - the **snapshots**: **EC2** → **Snapshots**
   - any parameter you added by hand, such as the Google key
4. Check **Billing** → **Bills** a day later to see that nothing is still running.

## 16. Optional hardening

- **AWS WAF** on both distributions (rate-based rule, AWS managed common rule set). It adds about $5 a month plus requests per distribution. It is not in the template.
- **Origin protection**: CloudFront talks to the instance over plain HTTP inside AWS's network, and the security group admits only CloudFront. Any CloudFront distribution can still reach it. To lock it to yours, add a secret custom origin header in CloudFront and have a reverse proxy check it.
- **Your own domain** with an ACM certificate (see step 8).
- **IAM Access Analyzer** to review the instance role against what it actually uses after a week.

## What runs where

| Service | What it does here |
|---|---|
| EC2 + EBS | one instance, two Docker containers (real on 8080, demo on 8081), SQLite on the `/data` volume |
| CloudFront | HTTPS for both sites; nothing dynamic is cached |
| Amazon Location Service | road distance and time to shelters, route lines, turn-by-turn directions |
| S3 | private rescue photos (deleted after 8 days), the DUSIB archive, spoken-alert cache, database backups |
| SNS | email alerts to you, optional SMS to opted-in people, demo texts |
| Polly | spoken Hindi alerts for operators and ride-giving helpers |
| Rekognition | blocks explicit or violent photos; asks before sending a photo with no person in it |
| CloudWatch | logs, metrics, dashboard, alarms |
| Lambda + EventBridge Scheduler | the 5-minute outside health check |
| Systems Manager | Parameter Store settings, Session Manager shell |
| Data Lifecycle Manager | daily EBS snapshots |

The least-privilege policy the instance uses is in [`docs/aws/instance-role-policy.json`](aws/instance-role-policy.json) (the template creates the same statements).
