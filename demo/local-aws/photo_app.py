"""Isolated demo process. Only the local S3 client is available."""
import boto3
from botocore.config import Config
from warmroute.app import App
from warmroute.config import Settings
from warmroute.photos import S3Blobs
from warmroute.server import serve

BUCKET = "warmroute-synthetic-photos"
s3 = boto3.client("s3", endpoint_url="http://emulator:4566", region_name="us-east-1",
                  aws_access_key_id="test", aws_secret_access_key="test",
                  config=Config(s3={"addressing_style": "path"}))


def only_s3(service, region):
    if service != "s3":
        raise RuntimeError(f"Disabled in photo demo: {service}")
    return s3


if __name__ == "__main__":
    s3.create_bucket(Bucket=BUCKET)
    s3.put_public_access_block(Bucket=BUCKET, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True,
        "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
    })
    settings = Settings(data_dir="/data", demo_mode=True, aws_enabled=True, photo_store="s3",
                        photo_bucket=BUCKET, routing_provider="none", dusib_enabled=False)
    app = App(settings, aws_factory=only_s3)
    if not isinstance(app.photos.blobs, S3Blobs):
        raise RuntimeError("S3 required; refusing local photo storage")
    serve(app, "0.0.0.0", 8080).serve_forever()
