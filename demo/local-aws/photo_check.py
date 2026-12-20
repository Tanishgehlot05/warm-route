"""Run inside the isolated photo service."""
import json
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from photo_app import BUCKET, s3
from scripts.smoke_aws_services import synthetic_png


def request(path, payload=None, token=""):
    headers = {"X-Requested-With": "WarmRoute", "X-WarmRoute-Session": token}
    if isinstance(payload, dict):
        payload = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    elif payload is not None:
        headers["Content-Type"] = "image/png"
    with urlopen(Request("http://127.0.0.1:8080/api/" + path, payload, headers), timeout=12) as response:
        data = response.read()
        return json.loads(data) if response.headers.get_content_type() == "application/json" else data


print("LocalStack: emulated S3", flush=True)
token = request("demo/session", {"who": "helper1"})["token"]
png = synthetic_png()
photo = request("uploads", png, token)["photoId"]
rescue = request("requests", {"pickup": {"lat": 28.6509, "lng": 77.2125, "source": "gps", "accuracy": 12},
                            "party": {"men": 1}, "photoConsent": True, "photoId": photo}, token)
path = "requests/" + rescue["id"] + "/photo"
if request(path, token=token) != png:
    raise SystemExit("FAIL: WarmRoute returned different bytes")
try:
    request(path)
except HTTPError as error:
    if error.code not in (401, 403, 404):
        raise
else:
    raise SystemExit("FAIL: unauthenticated photo read succeeded")
key = "demo/photos/" + photo
with s3.get_object(Bucket=BUCKET, Key=key)["Body"] as stream:
    if stream.read() != png:
        raise SystemExit("FAIL: LocalStack returned different bytes")
print("PASS: signed-in upload and read-back, anonymous read denied, bytes matched at", BUCKET, key)
