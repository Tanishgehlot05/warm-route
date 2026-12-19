"""infra/lambda/healthcheck.py with fake CloudWatch, SNS and SSM clients and a local HTTP server."""
import importlib.util
import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_lambda():
    # The Lambda runtime ships boto3; here a stub stands in, since clients are injected.
    stubbed = False
    if "boto3" not in sys.modules:
        try:
            import boto3  # noqa: F401
        except ImportError:
            sys.modules["boto3"] = types.SimpleNamespace(client=lambda *a, **k: None)
            stubbed = True
    spec = importlib.util.spec_from_file_location("healthcheck", os.path.join(ROOT, "infra", "lambda", "healthcheck.py"))
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    finally:
        if stubbed:  # do not leave a fake boto3 behind for the other tests
            del sys.modules["boto3"]
    return mod


class Rec:
    def __init__(self):
        self.metrics, self.published, self.params = [], [], {}

    def put_metric_data(self, Namespace, MetricData):
        self.metrics.append((Namespace, MetricData))

    def publish(self, **kw):
        self.published.append(kw)

    def get_parameter(self, Name):
        return {"Parameter": {"Value": self.params.get(Name, "{}")}}

    def put_parameter(self, Name, Value, **kw):
        self.params[Name] = Value


class Handler(BaseHTTPRequestHandler):
    state = {"up": True, "stale": False}

    def do_GET(self):
        if not self.state["up"]:
            self.send_response(503); self.end_headers(); return
        body = {"ok": True} if self.path == "/api/health" else {
            "ok": True, "stale": self.state["stale"], "dusibAgeMinutes": 42, "routing": "aws-location", "environment": "real"}
        data = json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class HealthLambda(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.mod = load_lambda()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def run_once(self, rec):
        env = {"TARGETS": json.dumps({"real": self.base}), "ALERT_TOPIC_ARN": "arn:aws:sns:ap-south-1:000000000000:t",
               "STATE_PARAM": "/warmroute/health/state"}
        with mock.patch.dict(os.environ, env):
            return self.mod.handler({}, None, clients={"cloudwatch": rec, "sns": rec, "ssm": rec})

    def test_alerts_once_per_change_of_state(self):
        rec = Rec()
        Handler.state.update(up=True, stale=False)
        out = self.run_once(rec)
        self.assertTrue(out["results"]["real"]["up"])
        names = {m["MetricName"]: m["Value"] for m in rec.metrics[-1][1]}
        self.assertEqual(names, {"HealthOk": 1, "DusibAgeMinutes": 42.0})
        self.assertEqual(rec.published, [])
        Handler.state["up"] = False
        self.run_once(rec); self.run_once(rec)
        self.assertEqual(len(rec.published), 1)
        self.assertIn("not answering", rec.published[0]["Message"])
        self.assertEqual(rec.metrics[-1][1][0]["Value"], 0)
        Handler.state.update(up=True, stale=True)
        self.run_once(rec)
        self.assertIn("stale", rec.published[-1]["Message"])
        Handler.state["stale"] = False
        self.run_once(rec)
        self.assertIn("healthy again", rec.published[-1]["Message"])
        self.assertEqual(len(rec.published), 3)


class InlineCopy(unittest.TestCase):
    def test_template_inlines_the_same_code(self):
        """infra/template.yaml carries the Lambda inline (ZipFile) so the console can deploy it."""
        import textwrap
        with open(os.path.join(ROOT, "infra", "template.yaml"), encoding="utf-8") as f:
            t = f.read()
        start = t.index("        ZipFile: |\n") + len("        ZipFile: |\n")
        end = t.index("\n  SchedulerRole:", start)
        inline = textwrap.dedent(t[start:end]).strip() + "\n"
        with open(os.path.join(ROOT, "infra", "lambda", "healthcheck.py"), encoding="utf-8") as f:
            self.assertEqual(inline, f.read())
        self.assertLess(len(inline), 4096)   # CloudFormation's limit for inline Lambda code


if __name__ == "__main__":
    unittest.main()
