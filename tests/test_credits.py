import gzip
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from frevana_runner import cli
from frevana_runner.auth import ApiError, RunnerError
from frevana_runner.credits import (
    CreditErrorObserver,
    billing_links,
    credit_notice,
    get_credits,
)
from frevana_runner.relay import forwarding


def credentials(environment="production", api="https://api.frevana.com"):
    return SimpleNamespace(
        environment=environment,
        business_api=api + "/agent-app-external-run",
        token=Mock(
            return_value={"access_token": "private-token", "grant_id": "grant-a"}
        ),
    )


@contextmanager
def serve(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


class CreditBalanceTests(unittest.TestCase):
    def test_links_reuse_existing_purchase_routes_in_each_environment(self):
        for environment, host in [
            ("production", "www.frevana.com"),
            ("development", "dev-www.frevana.com"),
        ]:
            with self.subTest(environment=environment):
                links = billing_links(environment)
                for field, path in [
                    ("top_up_url", "/pricing"),
                    ("upgrade_url", "/upgrade"),
                ]:
                    url = urlsplit(links[field])
                    self.assertEqual(
                        (url.scheme, url.netloc, url.path), ("https", host, path)
                    )
                    query = {"mode": ["change-plan"], "source": ["agent-app-runner"]}
                    if field == "top_up_url":
                        query["purchaseCredits"] = ["1"]
                    self.assertEqual(parse_qs(url.query), query)

    def test_balance_uses_current_authorization_without_preparing_or_running_a_job(
        self,
    ):
        for amount in (0, 0.25, 100):
            creds = credentials()
            with (
                self.subTest(amount=amount),
                patch("frevana_runner.cli.Credentials", return_value=creds),
                patch("frevana_runner.cli.prepared") as prepared,
                patch("frevana_runner.cli.subprocess.run") as run,
                patch(
                    "frevana_runner.credits.request_json",
                    return_value={"credits": {"total_available_credits": amount}},
                ) as request,
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(
                    cli.main(["credits", "https://frevana.com/agentapp/s/sample"]), 0
                )
                data = json.loads(output.getvalue())
                self.assertEqual(
                    (data["balance_status"], data["available_credits"]),
                    ("known", amount),
                )
                request.assert_called_once_with(
                    creds.business_api + "/subscriptions/user", bearer="private-token"
                )
                creds.token.assert_called_with(expected_grant="grant-a")
                prepared.assert_not_called()
                run.assert_not_called()
                self.assertNotIn("private-token", output.getvalue())

    def test_missing_or_invalid_balances_are_unknown_never_zero(self):
        for body in [None, [], {}, {"credits": []}] + [
            {"credits": {"total_available_credits": value}}
            for value in (None, True, "0", -1, float("inf"), float("nan"), 10**400)
        ]:
            with (
                self.subTest(body=body),
                patch("frevana_runner.credits.request_json", return_value=body),
            ):
                result = get_credits(credentials())
                self.assertEqual(result["balance_status"], "unknown")
                self.assertIsNone(result["available_credits"])
                self.assertIn("top_up_url", result)

    def test_failed_query_keeps_billing_links_and_reports_a_nonzero_cli_exit(self):
        for error in (
            ApiError(403, "insufficient_scope"),
            ApiError(401, "unauthorized"),
            OSError("offline"),
        ):
            with (
                self.subTest(error=error),
                patch(
                    "frevana_runner.cli.Credentials",
                    return_value=credentials("development"),
                ),
                patch("frevana_runner.credits.request_json", side_effect=error),
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(
                    cli.main(
                        ["credits", "https://dev-www.frevana.com/agentapp/s/sample"]
                    ),
                    1,
                )
                result = json.loads(output.getvalue())
                self.assertIsNone(result["available_credits"])
                self.assertEqual(result["error"], str(error))
                self.assertIn("https://dev-www.frevana.com/", result["top_up_url"])

    def test_account_switch_during_query_does_not_expose_previous_balance(self):
        creds = credentials()
        creds.token.side_effect = [
            creds.token.return_value,
            RunnerError("Runner authorization changed."),
        ]
        with patch(
            "frevana_runner.credits.request_json",
            return_value={"credits": {"total_available_credits": 100}},
        ):
            result = get_credits(creds)
        self.assertIsNone(result["available_credits"])
        self.assertEqual(result["error"], "Runner authorization changed.")


class CreditObservationTests(unittest.TestCase):
    def observed(
        self, body, status=400, content_type="application/json", encoding="", chunk=7
    ):
        notice = Mock()
        observer = CreditErrorObserver(status, content_type, notice, encoding)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        for offset in range(0, len(raw), chunk):
            observer.feed(raw[offset : offset + chunk])
        observer.finish()
        return notice.call_count

    def test_standard_legacy_and_async_failures(self):
        cases = [
            (400, {"code": "insufficient_credits", "message": "Available: 0"}),
            (
                402,
                {
                    "error": {
                        "code": "insufficient_credits",
                        "message": "Available: 0.5",
                    }
                },
            ),
            (400, {"message": "Insufficient credits. Available: 0.5, Required: 3"}),
            (400, {"error": {"message": "Not enough credits for this request"}}),
            (200, {"status": "failed", "error_code": "insufficient_credits"}),
            (
                200,
                {"data": {"status": "failed", "error_message": "Insufficient credits"}},
            ),
            (
                200,
                {
                    "status": "completed",
                    "billing_status": "failed",
                    "last_error_code": "insufficient_credits",
                },
            ),
            (
                200,
                {
                    "response": {
                        "status": "failed",
                        "error": {"code": "insufficient_credits"},
                    }
                },
            ),
        ]
        for status, body in cases:
            with self.subTest(body=body):
                self.assertEqual(self.observed(body, status), 1)
        self.assertEqual(
            self.observed(
                b"Insufficient credits. Available: 0", content_type="text/plain"
            ),
            1,
        )

    def test_normal_errors_provider_quota_and_generated_content_do_not_upsell(self):
        cases = [
            (401, {"message": "Unauthorized"}),
            (403, {"code": "insufficient_scope"}),
            (
                429,
                {
                    "error": {
                        "code": "rate_limit_exceeded",
                        "message": "Try again later",
                    }
                },
            ),
            (
                400,
                {
                    "error": {
                        "code": "insufficient_quota",
                        "message": "Insufficient credits at provider",
                    }
                },
            ),
            (
                400,
                {
                    "error": {
                        "type": "insufficient_quota",
                        "message": "Insufficient credits",
                    }
                },
            ),
            (429, {"code": "rate_limit_exceeded", "error": "Not enough credits"}),
            (200, {"message": "Insufficient credits is an example error"}),
            (200, {"output": {"error": {"code": "insufficient_credits"}}}),
            (200, {"code": "insufficient_credits", "status": "completed"}),
            (200, {"status": "completed", "last_error_code": "insufficient_credits"}),
            (400, {"message": "Failed to consume credits: database unavailable"}),
        ]
        for status, body in cases:
            with self.subTest(body=body):
                self.assertEqual(self.observed(body, status), 0)
        self.assertEqual(
            self.observed(
                b"Insufficient credits", content_type="application/octet-stream"
            ),
            0,
        )

    def test_sse_error_events_survive_every_chunk_boundary_and_line_ending(self):
        for separator in (b"\n", b"\r\n", b"\r"):
            body = separator.join(
                [
                    b'data: {"type":"response.output_text.delta","delta":"insufficient_credits"}',
                    b"",
                    b"event: error",
                    b'data: {"code":',
                    b'data: "insufficient_credits"}',
                    b"",
                    b"",
                ]
            )
            for size in (1, 2, 7, len(body)):
                with self.subTest(separator=separator, size=size):
                    self.assertEqual(
                        self.observed(
                            body, 200, "text/event-stream; charset=utf-8", chunk=size
                        ),
                        1,
                    )

    def test_sse_failed_response_and_legacy_error_event(self):
        for body in (
            b'data: {"type":"response.failed","response":{"error":{"code":"insufficient_credits"}}}\n\n',
            b"event: error\ndata: Insufficient credits\n\n",
        ):
            self.assertEqual(self.observed(body, 200, "text/event-stream"), 1)

    def test_empty_chunks_do_not_split_a_crlf_stream_event(self):
        notify = Mock()
        observer = CreditErrorObserver(200, "text/event-stream", notify)
        for chunk in (
            b"event: error\r",
            b"",
            b'\ndata: {"code":"insufficient_credits"}\r\n\r\n',
        ):
            observer.feed(chunk)
        observer.finish()
        notify.assert_called_once()

    def test_large_sse_events_are_skipped_but_later_errors_are_observed(self):
        notice = Mock()
        observer = CreditErrorObserver(200, "text/event-stream", notice)
        for _ in range(30):
            observer.feed(b"x" * 8192)
            self.assertLessEqual(len(observer.buffer), observer.LIMIT)
        observer.feed(b'\n\nevent: error\ndata: {"code":"insufficient_credits"}\n\n')
        observer.finish()
        notice.assert_called_once()

    def test_large_malformed_and_deep_json_does_not_break_forwarding(self):
        for body in (
            b'{"code":"insufficient_credits", "padding":"' + b"x" * 70000 + b'"}',
            b'{"code":"insufficient_credits"',
            b"[" * 3000 + b"]" * 3000,
            b"\xff\xfe",
        ):
            self.assertEqual(self.observed(body, chunk=8192), 0)

    def test_gzip_and_deflate_errors_are_observed_without_changing_wire_bytes(self):
        body = b'{"error":{"code":"insufficient_credits"}}'
        for encode, encoding in ((gzip.compress, "gzip"), (zlib.compress, "deflate")):
            self.assertEqual(self.observed(encode(body), encoding=encoding), 1)
        self.assertEqual(self.observed(b"broken gzip", encoding="gzip"), 0)

    def test_concurrent_errors_emit_only_one_safe_event_per_exec(self):
        with redirect_stderr(io.StringIO()) as output:
            notify = credit_notice("development")
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda _: notify(), range(30)))
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        event = json.loads(lines[0])
        self.assertEqual(
            event,
            {
                "event": "frevana_credit_required",
                "code": "insufficient_credits",
                **billing_links("development"),
            },
        )

    def test_notice_starts_its_own_line_after_script_progress(self):
        with redirect_stderr(io.StringIO()) as output:
            sys.stderr.write("script progress without newline")
            credit_notice("production")()
        progress, event = output.getvalue().splitlines()
        self.assertEqual(progress, "script progress without newline")
        self.assertEqual(json.loads(event)["event"], "frevana_credit_required")


class CreditRelayTests(unittest.TestCase):
    def test_status_headers_and_bytes_are_preserved_for_json_gzip_sse_and_binary(self):
        error = b'{"error":{"code":"insufficient_credits"}}'
        cases = {
            "/json": (402, "application/problem+json", "", error),
            "/gzip": (400, "application/json", "gzip", gzip.compress(error)),
            "/stream": (
                200,
                "text/event-stream",
                "",
                b"event: error\ndata: " + error + b"\n\n",
            ),
            "/binary": (
                200,
                "application/octet-stream",
                "",
                b"\x00\xffinsufficient_credits",
            ),
        }
        seen = []
        observed_stream = threading.Event()
        stream_detected_before_close = []

        class Api(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                path = self.path.removeprefix("/agent-app-external-run")
                seen.append(path)
                status, media, encoding, body = cases[path]
                self.send_response(status)
                self.send_header("Content-Type", media)
                if path != "/stream":
                    self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Request-ID", "keep-this")
                if encoding:
                    self.send_header("Content-Encoding", encoding)
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                if path == "/stream":
                    stream_detected_before_close.append(observed_stream.wait(2))

        with serve(Api) as api:
            for path, (status, media, encoding, body) in cases.items():
                observed_stream.clear()
                notify = Mock(side_effect=observed_stream.set)
                with forwarding(
                    credentials(api=api),
                    "grant-a",
                    "private-token",
                    on_credit_error=notify,
                ) as base:
                    request = urllib.request.Request(
                        base + path, headers={"Authorization": "Bearer private-token"}
                    )
                    try:
                        response = urllib.request.urlopen(request)
                    except urllib.error.HTTPError as error_response:
                        response = error_response
                    with response:
                        self.assertEqual(response.status, status)
                        self.assertEqual(response.headers["Content-Type"], media)
                        self.assertEqual(
                            response.headers.get("Content-Encoding", ""), encoding
                        )
                        self.assertEqual(response.headers["X-Request-ID"], "keep-this")
                        self.assertEqual(response.read(), body)
                self.assertEqual(notify.call_count, 0 if path == "/binary" else 1)
        self.assertEqual(seen, list(cases))
        self.assertEqual(stream_detected_before_close, [True])

    def test_cli_shortfall_balance_check_and_explicit_resume_preserve_existing_work(
        self,
    ):
        requests = []
        balance = [0]
        attributed = {}

        class Api(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, status, body):
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                requests.append(("POST", self.path))
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.path.endswith("/first"):
                    attributed[self.headers["x-frevana-agent-run-id"]] = 0.25
                    self.respond(200, {"id": "existing-job"})
                elif balance[0] == 0:
                    self.respond(400, {"code": "insufficient_credits"})
                else:
                    attributed[self.headers["x-frevana-agent-run-id"]] += 0.75
                    self.respond(200, {"result": "remaining output"})

            def do_GET(self):
                requests.append(("GET", self.path))
                if self.path.startswith(
                    "/agent-app-external-run/credits/usage-by-run?"
                ):
                    run_id = parse_qs(urlsplit(self.path).query)["run_id"][0]
                    self.respond(
                        200,
                        [
                            {
                                "run_id": run_id,
                                "team_id": "instance",
                                "credits_consumed": attributed[run_id],
                            }
                        ],
                    )
                elif self.path.endswith("/subscriptions/user"):
                    self.respond(
                        200, {"credits": {"total_available_credits": balance[0]}}
                    )
                else:
                    self.respond(200, {"id": "existing-job", "status": "completed"})

        script = """import json, os, sys, urllib.request as u, urllib.error
from pathlib import Path
root = Path(os.environ['AEO_DATA_ROOT'])
base = os.environ['FREVANA_API_BASE_URL']
headers = {'Authorization': 'Bearer ' + os.environ['FREVANA_TOKEN']}
headers['x-frevana-agent-run-id'] = os.environ['FREVANA_AGENT_RUN_ID']
headers['x-frevana-agent-app-instance-id'] = os.environ['FREVANA_AGENT_APP_INSTANCE_ID']
def call(path, post=False):
    return json.load(u.urlopen(u.Request(base + path, data=b'{}' if post else None, headers=headers)))
saved = root / 'job.json'
if saved.exists():
    assert call('/jobs/' + json.loads(saved.read_text())['id'])['status'] == 'completed'
else:
    saved.write_text(json.dumps(call('/first', True)))
    (root / 'completed.txt').write_text('existing output')
try:
    result = call('/remaining', True)
except urllib.error.HTTPError:
    print('partial output retained')
    print('script diagnostic', file=sys.stderr)
    sys.exit(7)
(root / 'remaining.txt').write_text(result['result'])
print('finished without redoing first step')
"""
        real_run = subprocess.run
        child_results = []

        def run(*args, **kwargs):
            result = real_run(*args, **kwargs, capture_output=True)
            child_results.append(result)
            return result

        with tempfile.TemporaryDirectory() as tmp, serve(Api) as api:
            creds = credentials(api=api)
            share = "https://frevana.com/agentapp/s/sample"
            with (
                patch.object(Path, "home", return_value=Path(tmp)),
                patch("frevana_runner.cli.Credentials", return_value=creds),
                patch(
                    "frevana_runner.cli.prepared",
                    return_value={
                        "pack_root": tmp,
                        "data_root": tmp,
                        "share_id": "share",
                        "agent_app_id": "app",
                        "auth_id": "user",
                        "app_instance_id": "instance",
                    },
                ),
                patch("frevana_runner.cli.subprocess.run", side_effect=run),
                redirect_stderr(io.StringIO()) as stderr,
                redirect_stdout(io.StringIO()) as stdout,
            ):
                command = ["exec", share, "--", sys.executable, "-c", script]
                self.assertEqual(cli.main(command), 7)
                events = [
                    json.loads(line) for line in stderr.getvalue().splitlines() if line
                ]
                run_id = events[0]["run_id"]
                self.assertEqual(events[-1]["credits_consumed"], 0.25)
                existing = (Path(tmp) / "completed.txt").stat().st_mtime_ns
                self.assertEqual(child_results[0].stdout, b"partial output retained\n")
                self.assertEqual(child_results[0].stderr, b"script diagnostic\n")
                self.assertEqual(cli.main(["credits", share]), 0)
                self.assertEqual(json.loads(stdout.getvalue())["available_credits"], 0)
                self.assertEqual(
                    len(child_results), 1
                )  # Checking never submits or resumes.
                stdout.seek(0)
                stdout.truncate()
                balance[0] = 5
                self.assertEqual(cli.main(["credits", share]), 0)
                self.assertEqual(json.loads(stdout.getvalue())["available_credits"], 5)
                self.assertEqual(
                    cli.main(["exec", "--run-id", run_id, *command[1:]]), 0
                )
                self.assertEqual(
                    child_results[1].stdout, b"finished without redoing first step\n"
                )
                self.assertEqual(
                    (Path(tmp) / "completed.txt").stat().st_mtime_ns, existing
                )
                self.assertEqual(
                    (Path(tmp) / "remaining.txt").read_text(), "remaining output"
                )
                events = [
                    json.loads(line) for line in stderr.getvalue().splitlines() if line
                ]
                self.assertEqual(
                    sum(e["event"] == "frevana_credit_required" for e in events), 1
                )
                self.assertEqual(
                    [
                        e["run_id"]
                        for e in events
                        if e["event"] == "frevana_run_started"
                    ],
                    [run_id, run_id],
                )
                self.assertEqual(events[-1]["credits_consumed"], 1)
        prefix = "/agent-app-external-run"
        self.assertEqual(
            requests,
            [
                ("POST", prefix + "/first"),
                ("POST", prefix + "/remaining"),
                ("GET", prefix + "/credits/usage-by-run?run_id=" + run_id),
                ("GET", prefix + "/subscriptions/user"),
                ("GET", prefix + "/subscriptions/user"),
                ("GET", prefix + "/jobs/existing-job"),
                ("POST", prefix + "/remaining"),
                ("GET", prefix + "/credits/usage-by-run?run_id=" + run_id),
            ],
        )
