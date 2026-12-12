"""Tests for the manual Grok webhook test workflow.

The workflow file is the artifact under test. Every behavioural test executes
the exact `run` script GitHub Actions would execute, against a throwaway
self-signed HTTPS server on 127.0.0.1, so no real network call and no GitHub
call is made and no secret is needed.
"""

import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
WORKFLOW = ROOT / ".github" / "workflows" / "grok-webhook-test.yml"
DOCS = ROOT / ".github" / "grok-webhook-test.md"

KEY = "test-webhook-key-2f8c1d"
RUN_ID = "1234567890"
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


class _Handler(BaseHTTPRequestHandler):
    """Records every POST and answers with the currently configured response."""

    response = {"status": 204}
    captured = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        type(self).captured.append(
            {
                "path": self.path,
                "headers": {name.lower(): value for name, value in self.headers.items()},
                "body": self.rfile.read(length),
            }
        )
        spec = type(self).response
        if spec.get("hang_seconds"):
            time.sleep(spec["hang_seconds"])
            return
        try:
            self.send_response(spec["status"])
            for name, value in (spec.get("headers") or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except OSError:
            pass

    def log_message(self, *args):
        pass


def _load_workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow):
    # PyYAML resolves the unquoted `on:` key to the boolean True.
    for key, value in workflow.items():
        if key is True or key == "on":
            return value
    raise AssertionError("workflow has no trigger section")


def _run_scripts(workflow):
    scripts = []
    for job in workflow["jobs"].values():
        for step in job.get("steps") or []:
            if "run" in step:
                scripts.append(step["run"])
    return scripts


def _only_job(workflow):
    jobs = workflow["jobs"]
    if len(jobs) != 1:
        raise AssertionError("expected exactly one job, found %d" % len(jobs))
    return next(iter(jobs.values()))


def _fields(stdout):
    fields = {}
    for line in stdout.splitlines():
        if "=" in line:
            name, value = line.split("=", 1)
            fields[name] = value
    return fields


def _utc(stamp):
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


class WorkflowDefinitionTests(unittest.TestCase):
    """How the workflow is wired: manual only, no repository access, one step."""

    def test_manual_dispatch_only_and_no_inputs(self):
        triggers = _triggers(_load_workflow())
        self.assertEqual(set(triggers), {"workflow_dispatch"})
        self.assertIn(triggers["workflow_dispatch"], (None, {}))

    def test_no_repository_access_and_a_single_step(self):
        workflow = _load_workflow()
        self.assertEqual(workflow.get("permissions"), {})
        job = _only_job(workflow)
        self.assertEqual(len(job["steps"]), 1)
        for step in job["steps"]:
            self.assertNotIn("uses", step)
        self.assertNotIn("actions/", WORKFLOW.read_text(encoding="utf-8"))

    def test_job_timeout_is_bounded(self):
        timeout = _only_job(_load_workflow())["timeout-minutes"]
        self.assertIsInstance(timeout, int)
        self.assertGreaterEqual(timeout, 1)
        self.assertLessEqual(timeout, 10)

    def test_webhook_url_and_key_come_from_secrets(self):
        env = _only_job(_load_workflow())["steps"][0]["env"]
        self.assertEqual(env["GROK_WEBHOOK_URL"], "${{ secrets.GROK_WEBHOOK_URL }}")
        self.assertEqual(env["GROK_WEBHOOK_KEY"], "${{ secrets.GROK_WEBHOOK_KEY }}")

    def test_setup_docs_exist(self):
        text = DOCS.read_text(encoding="utf-8")
        for needle in ("GROK_WEBHOOK_URL", "GROK_WEBHOOK_KEY", "workflow_dispatch", "2xx", "event_id"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)


class _WorkflowRunner(unittest.TestCase):
    """Shared harness: runs the workflow's one `run` script with mocked env."""

    @classmethod
    def setUpClass(cls):
        scripts = _run_scripts(_load_workflow())
        if len(scripts) != 1:
            raise AssertionError("expected one run script, found %d" % len(scripts))
        cls.script = scripts[0]
        cls.scratch = Path(tempfile.mkdtemp(prefix="grok-webhook-test-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.scratch, ignore_errors=True)

    def setUp(self):
        self.summary = self.scratch / ("summary-%s.md" % self.id().rsplit(".", 1)[-1])
        self.summary.write_text("", encoding="utf-8")

    def run_script(self, url, key=KEY, run_id=RUN_ID, env=None):
        environment = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.scratch),
            "GROK_WEBHOOK_URL": url,
            "GROK_WEBHOOK_KEY": key,
            "GITHUB_RUN_ID": run_id,
            "GITHUB_STEP_SUMMARY": str(self.summary),
        }
        environment.update(env or {})
        started = time.monotonic()
        result = subprocess.run(
            ["bash", "-c", self.script],
            cwd=str(self.scratch),
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
        )
        result.elapsed = time.monotonic() - started
        return result


class _HttpsRunner(_WorkflowRunner):
    """Adds a local self-signed HTTPS endpoint the script can verify."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        key_path = cls.scratch / "key.pem"
        cls.cert = cls.scratch / "cert.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_path), "-out", str(cls.cert), "-days", "1",
                "-subj", "/CN=127.0.0.1",
                "-addext", "subjectAltName=IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
        )
        _Handler.captured = []
        _Handler.response = {"status": 204}
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cls.cert), str(key_path))
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "https://127.0.0.1:%d/webhook" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        _Handler.captured = []
        _Handler.response = {"status": 204}

    def run_webhook(self, **kwargs):
        env = {"SSL_CERT_FILE": str(self.cert)}
        env.update(kwargs.pop("env", {}) or {})
        return self.run_script(kwargs.pop("url", self.url), env=env, **kwargs)


class WebhookRequestTests(_HttpsRunner):
    def test_posts_one_json_event_with_bearer_auth(self):
        result = self.run_webhook()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(_Handler.captured), 1)
        request = _Handler.captured[0]
        self.assertEqual(request["path"], "/webhook")
        self.assertEqual(request["headers"]["content-type"], "application/json")
        self.assertEqual(request["headers"]["authorization"], "Bearer " + KEY)

        payload = json.loads(request["body"])
        self.assertEqual(set(payload), {"type", "event_id", "timestamp"})
        self.assertEqual(payload["type"], "test")
        self.assertEqual(payload["event_id"], "github-run-" + RUN_ID)
        self.assertRegex(payload["timestamp"], STAMP)

        fields = _fields(result.stdout)
        self.assertEqual(fields["event_id"], "github-run-" + RUN_ID)
        self.assertEqual(fields["http_status"], "204")
        self.assertEqual(fields["accepted"], "true")
        self.assertEqual(fields["sent_at"], payload["timestamp"])
        self.assertRegex(fields["received_at"], STAMP)
        self.assertLess(
            abs(_utc(fields["received_at"]) - datetime.now(timezone.utc)),
            timedelta(minutes=5),
        )

        summary = self.summary.read_text(encoding="utf-8")
        self.assertIn("github-run-" + RUN_ID, summary)
        self.assertIn("204", summary)

    def test_any_2xx_status_is_accepted(self):
        for status in (200, 201, 202, 204, 299):
            with self.subTest(status=status):
                _Handler.captured = []
                _Handler.response = {"status": status}
                result = self.run_webhook()
                self.assertEqual(result.returncode, 0, result.stderr)
                fields = _fields(result.stdout)
                self.assertEqual(fields["http_status"], str(status))
                self.assertEqual(fields["accepted"], "true")

    def test_non_2xx_status_is_rejected(self):
        for status in (302, 400, 401, 403, 404, 429, 500, 503):
            with self.subTest(status=status):
                _Handler.captured = []
                _Handler.response = {"status": status}
                self.summary.write_text("", encoding="utf-8")
                result = self.run_webhook()
                self.assertEqual(result.returncode, 1)
                fields = _fields(result.stdout)
                self.assertEqual(fields["http_status"], str(status))
                self.assertEqual(fields["accepted"], "false")
                self.assertIn("HTTP %d" % status, result.stderr)
                self.assertEqual(self.summary.read_text(encoding="utf-8").count("accepted: `false`"), 1)

    def test_redirect_is_rejected_instead_of_followed(self):
        _Handler.response = {
            "status": 302,
            "headers": {"Location": self.url.replace("/webhook", "/redirected")},
        }
        result = self.run_webhook()

        self.assertEqual(len(_Handler.captured), 1)
        self.assertEqual(_Handler.captured[0]["path"], "/webhook")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(_fields(result.stdout)["http_status"], "302")

    def test_secrets_and_url_never_appear_in_output(self):
        token = "s3cr3t-url-token"
        url = self.url + "?token=" + token

        _Handler.response = {"status": 401}
        rejected = self.run_webhook(url=url)
        accepted = self.run_webhook(url=url, env={})

        for result in (rejected, accepted):
            blob = result.stdout + result.stderr + self.summary.read_text(encoding="utf-8")
            self.assertNotIn(KEY, blob)
            self.assertNotIn(token, blob)
        self.assertEqual(len(_Handler.captured), 2)

    def test_run_id_keeps_the_event_id_stable_across_retries(self):
        self.run_webhook()
        self.run_webhook()
        ids = [json.loads(request["body"])["event_id"] for request in _Handler.captured]
        self.assertEqual(ids, ["github-run-" + RUN_ID] * 2)

        _Handler.captured = []
        self.run_webhook(run_id="9999")
        self.assertEqual(
            json.loads(_Handler.captured[0]["body"])["event_id"], "github-run-9999"
        )

    def test_trailing_whitespace_in_secrets_is_tolerated(self):
        result = self.run_webhook(url=self.url + "\n", key=KEY + "\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(_Handler.captured[0]["headers"]["authorization"], "Bearer " + KEY)

    def test_missing_key_fails_before_the_request(self):
        result = self.run_webhook(key="")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GROK_WEBHOOK_KEY", result.stderr)
        self.assertEqual(_Handler.captured, [])

    def test_https_is_required(self):
        for url, expected in (
            (self.url.replace("https://", "http://"), "https://"),
            ("", "GROK_WEBHOOK_URL"),
        ):
            with self.subTest(url=url):
                _Handler.captured = []
                result = self.run_webhook(url=url)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertEqual(_Handler.captured, [])

    def test_request_timeout_is_bounded_and_reported(self):
        _Handler.response = {"status": 204, "hang_seconds": 5}
        result = self.run_webhook(env={"GROK_WEBHOOK_TIMEOUT_SECONDS": "1"})

        self.assertNotEqual(result.returncode, 0)
        self.assertLess(result.elapsed, 10)
        fields = _fields(result.stdout)
        self.assertEqual(fields["http_status"], "none")
        self.assertEqual(fields["accepted"], "false")

    def test_timeout_override_cannot_disable_the_bound(self):
        for value in ("0", "-1", "600", "abc"):
            with self.subTest(value=value):
                _Handler.captured = []
                result = self.run_webhook(env={"GROK_WEBHOOK_TIMEOUT_SECONDS": value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("GROK_WEBHOOK_TIMEOUT_SECONDS", result.stderr)
                self.assertEqual(_Handler.captured, [])


if __name__ == "__main__":
    unittest.main()
