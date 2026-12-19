"""In-memory stand-ins for the boto3 clients WarmRoute uses. No network, no AWS account.

    fake = FakeAws()
    app = App(settings, aws_factory=fake)      # every awsx.client(...) comes from here
    fake.fail["geo-routes"] = "AccessDeniedException"   # make a service fail
    fake.calls                                  # [(service, operation, kwargs), ...]

The factory carries fake = True, so the demo's AWS strip labels these calls as a
local test, never as real AWS.
"""
from __future__ import annotations

import io
import math
import struct
import wave


class FakeClientError(Exception):
    def __init__(self, code: str, operation: str = ""):
        super().__init__(f"An error occurred ({code}) when calling the {operation} operation: fake")
        self.response = {"Error": {"Code": code, "Message": "fake failure"}}


class FakeTimeout(Exception):
    """Named like botocore's ReadTimeoutError so awsx reports 'Timeout'."""


FakeTimeout.__name__ = "ReadTimeoutError"


def _hav(a, b) -> float:
    p = math.pi / 180
    h = math.sin((b[1] - a[1]) * p / 2) ** 2 + math.cos(a[1] * p) * math.cos(b[1] * p) * math.sin((b[0] - a[0]) * p / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def tiny_wav(ms: int = 250) -> bytes:
    rate = 8000
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(6000 * math.sin(2 * math.pi * 660 * i / rate)))
                               for i in range(rate * ms // 1000)))
    return buf.getvalue()


class _Body:
    def __init__(self, data: bytes):
        self._d = data

    def read(self) -> bytes:
        return self._d


class _Client:
    def __init__(self, fake: "FakeAws", service: str):
        self.fake, self.service = fake, service

    def __getattr__(self, op):
        fn = getattr(self.fake, f"_{self.service.replace('-', '_')}__{op}", None)
        if fn is None:
            raise AttributeError(op)

        def call(**kw):
            self.fake.calls.append((self.service, op, kw))
            err = self.fake.fail.get(self.service) or self.fake.fail.get(f"{self.service}.{op}")
            if err == "Timeout":
                raise FakeTimeout("Read timeout on endpoint URL")
            if err:
                raise FakeClientError(err, op)
            return fn(**kw)
        return call


class FakeAws:
    fake = True

    def __init__(self):
        self.calls: list = []
        self.fail: dict = {}
        self.s3: dict = {}
        self.params: dict = {}
        self.moderation: list = []
        self.labels: list = [{"Name": "Person", "Confidence": 98.0}]
        self.voices = [{"Id": "Kajal", "LanguageCode": "en-IN", "AdditionalLanguageCodes": ["hi-IN"],
                        "SupportedEngines": ["neural"]},
                       {"Id": "Aditi", "LanguageCode": "hi-IN", "SupportedEngines": ["standard"]}]
        self.no_route = set()        # destinations [lng, lat] tuples with no road route
        self.speed_mps = 7.0

    def __call__(self, service: str, region: str):
        return _Client(self, service)

    def ops(self, service: str | None = None) -> list:
        return [op for s, op, _ in self.calls if service is None or s == service]

    # ---------------------------------------------------------- geo-routes
    def _geo_routes__calculate_route_matrix(self, Origins, Destinations, TravelMode="Car", RoutingBoundary=None, **kw):
        row = []
        o = Origins[0]["Position"]
        for d in Destinations:
            p = d["Position"]
            if tuple(p) in self.no_route:
                row.append({"Distance": 0, "Duration": 0, "Error": "NoRoute"})
                continue
            m = _hav(o, p) * 1.3
            row.append({"Distance": int(m), "Duration": int(m / self.speed_mps)})
        return {"RouteMatrix": [row], "ErrorCount": 0, "PricingBucket": "Fake", "RoutingBoundary": RoutingBoundary or {}}

    def _geo_routes__calculate_routes(self, Origin, Destination, TravelMode="Car", **kw):
        (x0, y0), (x1, y1) = Origin, Destination
        # An L-shaped "road": along the longitude first, then the latitude, in small steps.
        pts = [[x0 + (x1 - x0) * i / 10, y0] for i in range(11)] + [[x1, y0 + (y1 - y0) * i / 10] for i in range(1, 11)]
        dist = int(sum(_hav(pts[i], pts[i + 1]) for i in range(len(pts) - 1)))
        steps = [{"Type": "Depart", "Duration": 0, "Distance": 0, "GeometryOffset": 0,
                  "Instruction": "Head east" if x1 > x0 else "Head west"},
                 {"Type": "Turn", "Duration": int(dist / 2 / self.speed_mps), "Distance": dist // 2, "GeometryOffset": 10,
                  "TurnStepDetails": {"Intersection": [], "SteeringDirection": "Left" if y1 > y0 else "Right"},
                  "NextRoad": {"RoadName": [{"Value": "Fake Marg"}], "RouteNumber": [], "Towards": []}},
                 {"Type": "Arrive", "Duration": 0, "Distance": 0, "GeometryOffset": 20}]
        key = "PedestrianLegDetails" if TravelMode == "Pedestrian" else "VehicleLegDetails"
        return {"Routes": [{"Legs": [{"Geometry": {"LineString": pts}, "TravelMode": TravelMode, "Type": "Vehicle",
                                       key: {"TravelSteps": steps}}],
                            "Summary": {"Distance": dist, "Duration": int(dist / self.speed_mps)}}],
                "LegGeometryFormat": "Simple", "PricingBucket": "Fake", "Notices": []}

    # ---------------------------------------------------------- cloudwatch
    def _cloudwatch__put_metric_data(self, Namespace, MetricData):
        return {}

    # ---------------------------------------------------------- s3
    def _s3__put_object(self, Bucket, Key, Body, **kw):
        self.s3[(Bucket, Key)] = {"Body": bytes(Body), "kw": kw}
        return {"ETag": '"fake"'}

    def _s3__get_object(self, Bucket, Key, **kw):
        if (Bucket, Key) not in self.s3:
            raise FakeClientError("NoSuchKey", "GetObject")
        return {"Body": _Body(self.s3[(Bucket, Key)]["Body"])}

    def _s3__delete_object(self, Bucket, Key, **kw):
        self.s3.pop((Bucket, Key), None)
        return {}

    def _s3__list_objects_v2(self, Bucket, Prefix="", **kw):
        keys = sorted(k for b, k in self.s3 if b == Bucket and k.startswith(Prefix))
        return {"Contents": [{"Key": k} for k in keys], "IsTruncated": False}

    # ---------------------------------------------------------- sns
    def _sns__publish(self, **kw):
        return {"MessageId": f"fake-{len(self.calls)}"}

    # ---------------------------------------------------------- polly
    def _polly__describe_voices(self, LanguageCode=None, **kw):
        return {"Voices": [v for v in self.voices if LanguageCode in ([v["LanguageCode"]] + v.get("AdditionalLanguageCodes", []))]}

    def _polly__synthesize_speech(self, Text, VoiceId, **kw):
        return {"AudioStream": _Body(tiny_wav()), "ContentType": "audio/mpeg"}

    # ---------------------------------------------------------- rekognition
    def _rekognition__detect_moderation_labels(self, Image, **kw):
        return {"ModerationLabels": list(self.moderation), "ModerationModelVersion": "fake"}

    def _rekognition__detect_labels(self, Image, **kw):
        return {"Labels": list(self.labels)}

    # ---------------------------------------------------------- ssm
    def _ssm__get_parameters_by_path(self, Path, **kw):
        return {"Parameters": [{"Name": k, "Value": v} for k, v in self.params.items() if k.startswith(Path)]}
