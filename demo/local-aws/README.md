# Winter Hacks local recording

Run from the repository root on Linux with Finch, Docker Engine, Docker Compose and AWS SAM CLI. The Lambda runs in SAM’s Docker container. WarmRoute publishes its isolated port on Docker’s bridge gateway so the Lambda can reach it. The existing Finch demo on port 18949 is independent.

## Finch: local rescue demo

Follow [Finch setup](../../docs/FINCH_SERVICE_TESTS.md#finch-no-aws-account-needed), or reuse the running container. Record `sudo finch ps` and [the demo](http://127.0.0.1:18949/demo) through handover.

## LocalStack: emulated S3

Current LocalStack for AWS requires a [workspace auth token](https://docs.localstack.cloud/aws/getting-started/auth-token/). Use an existing authorized token locally. The token is passed only to the emulator. The photo service uses dummy AWS keys and accepts only the S3 client bound to the emulator.

```bash
read -rsp 'Existing LocalStack token: ' LOCALSTACK_AUTH_TOKEN; echo
export LOCALSTACK_AUTH_TOKEN
recording=(docker compose -f demo/local-aws/compose.yaml)
"${recording[@]}" up -d --build --wait
"${recording[@]}" exec -T photo python /recording/photo_check.py
"${recording[@]}" exec -T emulator awslocal s3 ls s3://warmroute-synthetic-photos/demo/photos/
```

Record the terminal with the upload/read-back result and matching object key. The script opens a synthetic volunteer session, generates a PNG, attaches it to a rescue, checks the authorized and anonymous reads, and compares the emulator’s object bytes. The container’s temporary database is isolated. Stop only this Compose project:

```bash
"${recording[@]}" down -v
unset LOCALSTACK_AUTH_TOKEN
```

## AWS SAM CLI: local Lambda test

In terminal one, run from the worktree root. This starts the isolated app as a local Python process. Capture it as a **local SAM test**, separate from the Finch screen. Port 18958 must be free.

```bash
gateway=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
env -i PATH=/usr/bin:/bin HOME=/tmp DATA_DIR="$(mktemp -d)" DEMO_MODE=true \
  AWS_ENABLED=false DUSIB_ENABLED=false python3 run.py --host "$gateway" --port 18958
```

In terminal two, from the same checkout, run:

```bash
demo/local-aws/sam-check
```

Press Ctrl+C in terminal one to stop this instance. The two expected results are HTTP 200 for the working app and HTTP 404 for a deliberately missing path. The test injects inert AWS clients and does not send alerts or publish metrics.
