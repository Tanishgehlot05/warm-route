"""Opt-in live AWS preflight for synthetic WarmRoute demo calls."""
from __future__ import annotations

import argparse
import os
import struct
import uuid
import zlib
from contextlib import closing
from urllib.parse import urlsplit


def synthetic_png():
    """A generated orange square: no people, EXIF, or source files."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    width = height = 96
    raw = (b"\x00" + b"\xff\xad\x50" * width) * height
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def s3_roundtrip(client, bucket, owner, png, run_id):
    key = "warmroute-smoke/" + run_id + ".png"
    params = dict(Bucket=bucket, Key=key, ExpectedBucketOwner=owner)
    write = client.put_object(**params, Body=png, ContentType="image/png", IfNoneMatch="*")
    version = write.get("VersionId")
    try:
        with closing(client.get_object(**params)["Body"]) as stream:
            if stream.read() != png:
                raise ValueError("S3 read-back mismatch")
    finally:
        client.delete_object(**params, **({"VersionId": version} if version and version != "null" else {}))
    return "synthetic object matched and was deleted"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="allow real, metered service calls")
    parser.add_argument("--profile", required=True, help="local temporary AWS CLI profile (no static keys)")
    parser.add_argument("--account", required=True, help="expected 12-digit account ID; never printed")
    parser.add_argument("--region", default="ap-south-1")
    parser.add_argument("--test-bucket", help="dedicated private test bucket; no bucket is created")
    parser.add_argument("--test-topic", help="dedicated SNS topic ARN with only your test inbox subscribed; sends one test")
    parser.add_argument("--location-region", help="override routes Region if needed")
    args = parser.parse_args()
    if len(args.account) != 12 or not args.account.isascii() or not args.account.isdigit():
        parser.error("--account must be a 12-digit AWS account ID")
    if args.test_topic:
        fields = args.test_topic.split(":", 5)
        if len(fields) != 6 or fields[:4] != ["arn", "aws", "sns", args.region] or fields[4] != args.account:
            parser.error("SNS test topic must belong to the specified account and region")
    os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    try:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import ClientError
    except ImportError:
        parser.exit(2, "Install the pinned requirements before live testing.\n")
    config = Config(connect_timeout=4, read_timeout=10, retries={"total_max_attempts": 1})
    session = boto3.Session(profile_name=args.profile)
    def client(service, region=args.region):
        instance = session.client(service, region_name=region, config=config)
        endpoint = urlsplit(instance.meta.endpoint_url)
        if endpoint.scheme != "https" or not (endpoint.hostname or "").endswith(".amazonaws.com"):
            raise ValueError("Expected an AWS HTTPS endpoint")
        return instance
    def error_code(exc):
        return str(exc.response.get("Error", {}).get("Code", "Unknown")) if isinstance(exc, ClientError) else type(exc).__name__
    try:
        principal = client("sts").get_caller_identity()
    except Exception as exc:
        parser.exit(2, f"BLOCKED STS: {error_code(exc)}; no service tests ran.\n")
    if principal["Account"] != args.account or principal.get("Arn", "").endswith(":root"):
        parser.exit(2, "BLOCKED: wrong account or root identity; use a non-root test role.\n")
    print("PASS STS: expected account, non-root role or user")
    run_id = uuid.uuid4().hex
    png = synthetic_png()
    failed = []
    def check(name, test):
        try:
            print(f"PASS {name}: {test()}")
        except Exception as exc:
            failed.append(name)
            print(f"FAIL {name}: {error_code(exc)}")
    def polly():
        result = client("polly").synthesize_speech(Text="आश्रय के लिए एक परीक्षण सूचना।",
                                                   OutputFormat="mp3", VoiceId="Aditi", Engine="standard")
        with closing(result["AudioStream"]) as audio:
            if not audio.read(256):
                raise ValueError("Empty Polly audio")
        return "real Hindi audio returned (Aditi)"
    def routes():
        result = client("geo-routes", args.location_region or args.region).calculate_routes(
            Origin=[77.2090, 28.6139], Destination=[77.2310, 28.6129], TravelMode="Car")
        if not result.get("Routes"):
            raise ValueError("Routes empty")
        return "sample Delhi road route returned"
    def vision():
        c = client("rekognition")
        a = c.detect_labels(Image={"Bytes": png}, MaxLabels=5)
        b = c.detect_moderation_labels(Image={"Bytes": png})
        if "Labels" not in a or "ModerationLabels" not in b:
            raise ValueError("Missing label results")
        return "label and moderation APIs returned results"
    check("Polly", polly)
    check("Amazon Location", routes)
    check("Rekognition", vision)
    if args.test_bucket:
        check("S3", lambda: s3_roundtrip(client("s3"), args.test_bucket, args.account, png, run_id))
    else:
        print("SKIP S3: no dedicated test bucket supplied")
    if args.test_topic:
        def sns():
            response = client("sns").publish(TopicArn=args.test_topic, Subject="WarmRoute smoke test",
                                              Message="Synthetic WarmRoute test " + run_id)
            if not response.get("MessageId"):
                raise ValueError("No SNS message ID")
            return "publish accepted; confirm inbox delivery separately"
        check("SNS", sns)
    else:
        print("SKIP SNS: no dedicated verified test topic supplied")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
