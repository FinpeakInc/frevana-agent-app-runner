import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from test_credits import credentials, serve

from frevana_runner import cli
from frevana_runner.auth import ApiError, RunnerError
from frevana_runner.packs import (
    account_state,
    ensure_instance,
    key,
    prepare,
    prepared,
    write_json,
)
from frevana_runner.runs import get_usage, read_run, report_usage, run_path, start_run

SHARE = "https://frevana.com/agentapp/s/sample"


class LocalStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        home = patch.object(Path, "home", return_value=self.root)
        home.start()
        self.addCleanup(home.stop)
        self.creds = credentials()
        self.creds.root = self.root / "runner" / "production"
        (self.root / "skillpack.json").write_text('{"name":"Sample App"}')
        self.app = {
            "pack_root": str(self.root),
            "data_root": str(self.root),
            "share_id": "server-share-id",
            "agent_app_id": "app-one",
            "snapshot_id": "snapshot-one",
            "jobs": [],
        }


class InstanceTests(LocalStateTests):
    def setUp(self):
        super().setUp()
        self.user = "user-one"
        self.teams = {}
        self.writes = []
        self.lose_response = False
        request = patch("frevana_runner.packs.request_json", side_effect=self.api)
        self.request = request.start()
        self.addCleanup(request.stop)

    def api(self, url, **kwargs):
        if url.endswith("/users/me"):
            return {"id": self.user}
        self.assertEqual(kwargs["method"], "PUT")
        self.assertEqual(kwargs["payload"], {"name": "Sample App", "type": "skillpack"})
        instance = url.rsplit("/", 1)[1]
        self.assertEqual(str(UUID(instance)), instance)
        self.writes.append(instance)
        self.teams[instance] = self.user
        path = account_state(self.creds, "ids", self.user) / (
            key(self.app["share_id"]) + ".json"
        )
        # Recovery needs the ID on disk even before a successful response.
        self.assertEqual(json.loads(path.read_text())["app_instance_id"], instance)
        if self.lose_response:
            raise OSError("response lost after creation")
        return {"team_id": instance}

    def test_reprepare_snapshot_update_and_new_authorization_reuse_instance(self):
        first = ensure_instance(self.creds, self.app, "grant-a")
        self.creds.token.return_value = {
            "access_token": "new-token",
            "grant_id": "grant-b",
        }
        for snapshot in ("snapshot-one", "snapshot-two"):
            current = ensure_instance(
                self.creds, {**self.app, "snapshot_id": snapshot}, "grant-b"
            )
            self.assertEqual(current["app_instance_id"], first["app_instance_id"])
        self.assertEqual(len(self.writes), 1)
        files = list((self.root / ".frevana/agent-app/ids").rglob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].parent.name, key("user-one"))
        self.assertEqual(files[0].stem, key("server-share-id"))
        self.assertNotIn("token", files[0].read_text())
        self.assertNotIn("grant", files[0].read_text())

    def test_users_environments_and_shares_do_not_share_instances(self):
        ids = [ensure_instance(self.creds, self.app, "grant-a")["app_instance_id"]]
        self.user = "user-two"
        ids.append(ensure_instance(self.creds, self.app, "grant-a")["app_instance_id"])
        self.creds.environment = "development"
        ids.append(ensure_instance(self.creds, self.app, "grant-a")["app_instance_id"])
        self.app["share_id"] = "share-two"
        ids.append(ensure_instance(self.creds, self.app, "grant-a")["app_instance_id"])
        self.assertEqual(len(set(ids)), 4)

    def test_concurrent_preparation_registers_once(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            apps = list(
                pool.map(
                    lambda _: ensure_instance(self.creds, self.app, "grant-a"), range(6)
                )
            )
        self.assertEqual(len({app["app_instance_id"] for app in apps}), 1)
        self.assertEqual(len(self.writes), 1)

    def test_lost_registration_response_retries_the_persisted_id(self):
        self.lose_response = True
        with self.assertRaises(OSError):
            ensure_instance(self.creds, self.app, "grant-a")
        self.lose_response = False
        app = ensure_instance(self.creds, self.app, "grant-a")
        self.assertEqual(self.writes, [app["app_instance_id"]] * 2)
        self.assertEqual(len(self.teams), 1)

    def test_old_prepared_cache_is_upgraded_without_downloading(self):
        ref = self.creds.root / "grants" / key("grant-a") / "shares/sample.json"
        write_json(ref, self.app)
        with patch("frevana_runner.packs.download") as download:
            app = prepared(self.creds, "sample", "grant-a", with_instance=True)
            self.assertEqual(json.loads(ref.read_text()), app)
            self.request.reset_mock()
            self.assertEqual(
                prepared(self.creds, "sample", "grant-a", with_instance=True), app
            )
            self.request.assert_not_called()
            download.assert_not_called()

    def test_identity_or_registration_failure_stops_before_skill_execution(self):
        ref = self.creds.root / "grants" / key("grant-a") / "shares/sample.json"
        write_json(ref, self.app)
        for failure in (
            ApiError(403, "insufficient_scope"),
            {"id": ""},
            OSError("offline"),
        ):
            self.request.side_effect = (
                failure if isinstance(failure, Exception) else None
            )
            self.request.return_value = failure
            with (
                self.subTest(failure=failure),
                patch("frevana_runner.cli.Credentials", return_value=self.creds),
                patch("frevana_runner.cli.subprocess.run") as child,
                redirect_stderr(io.StringIO()) as output,
            ):
                self.assertEqual(cli.main(["exec", SHARE, "--", "not-started"]), 1)
                child.assert_not_called()
                self.assertNotIn("frevana_run_started", output.getvalue())
        self.request.side_effect = self.api
        self.lose_response = True
        with (
            patch("frevana_runner.cli.Credentials", return_value=self.creds),
            patch("frevana_runner.cli.subprocess.run") as child,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(["exec", SHARE, "--", "not-started"]), 1)
            child.assert_not_called()

    def test_legacy_cache_upgrade_does_not_overwrite_concurrent_snapshot_update(self):
        ref = self.creds.root / "grants" / key("grant-a") / "shares/sample.json"
        write_json(ref, self.app)
        entered = threading.Event()
        release = threading.Event()

        def register(creds, app, grant):
            if app["snapshot_id"] == "snapshot-one":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("Legacy registration did not resume")
            return ensure_instance(creds, app, grant)

        def api(url, **kwargs):
            if url.endswith("/download"):
                return {**self.app, "snapshot_id": "snapshot-two", "sha256": "fixture"}
            return self.api(url, **kwargs)

        def download(_desc, path):
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("skillpack.json", '{"name":"Sample App"}')

        self.request.side_effect = api
        with (
            patch("frevana_runner.packs.ensure_instance", side_effect=register),
            patch("frevana_runner.packs.download", side_effect=download),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            legacy = pool.submit(
                prepared, self.creds, "sample", "grant-a", with_instance=True
            )
            self.assertTrue(entered.wait(5))
            updated = pool.submit(prepare, self.creds, "sample")
            try:
                with self.assertRaises(FuturesTimeoutError):
                    updated.result(timeout=0.1)
            finally:
                release.set()
            first, second = legacy.result(), updated.result()
        self.assertEqual(json.loads(ref.read_text())["snapshot_id"], "snapshot-two")
        self.assertEqual(first["app_instance_id"], second["app_instance_id"])
        self.assertEqual(len(self.writes), 1)

    def test_account_switch_during_identity_query_does_not_register(self):
        self.creds.token.side_effect = [
            self.creds.token.return_value,
            RunnerError("Account changed"),
        ]
        with self.assertRaisesRegex(RunnerError, "changed"):
            ensure_instance(self.creds, self.app, "grant-a")
        self.assertFalse(self.writes)
        self.assertFalse((self.root / ".frevana/agent-app/ids").exists())


class RunUsageTests(LocalStateTests):
    def setUp(self):
        super().setUp()
        self.app.update(auth_id="user-one", app_instance_id=str(uuid4()))

    def test_new_runs_differ_and_resume_survives_new_authorization(self):
        first = start_run(self.creds, self.app)
        second = start_run(self.creds, self.app)
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.creds.token.return_value = {
            "access_token": "renewed",
            "grant_id": "new-grant",
        }
        self.assertEqual(start_run(self.creds, self.app, first["run_id"]), first)
        self.assertNotIn("token", run_path(self.creds, first).read_text())

    def test_resume_rejects_wrong_account_share_instance_or_environment(self):
        record = start_run(self.creds, self.app)
        for field in ("auth_id", "share_id", "app_instance_id", "agent_app_id"):
            with self.subTest(field=field), self.assertRaises(RunnerError):
                read_run(self.creds, {**self.app, field: "different"}, record["run_id"])
        self.creds.environment = "development"
        with self.assertRaises(RunnerError):
            read_run(self.creds, self.app, record["run_id"])

    def test_invalid_or_unknown_run_is_not_created_by_resume(self):
        for run_id in ("../outside", "", str(uuid4())):
            with self.subTest(run_id=run_id), self.assertRaises(RunnerError):
                start_run(self.creds, self.app, run_id)
        self.assertFalse((self.root / ".frevana/agent-app/runs").exists())

    def test_usage_filters_instance_and_run_and_keeps_zero_and_decimals(self):
        record = start_run(self.creds, self.app)
        row = {"run_id": record["run_id"], "team_id": record["app_instance_id"]}
        for amount in (0, 0.1234, 0.75):
            match = {**row, "credits_consumed": amount}
            data = [
                match,
                {**match, "team_id": "another"},
                {**match, "run_id": "other-run"},
            ]
            with (
                self.subTest(amount=amount),
                patch("frevana_runner.runs.request_json", return_value=data) as request,
            ):
                self.assertEqual(get_usage(self.creds, "grant-a", record), [match])
                request.assert_called_once_with(
                    self.creds.business_api
                    + "/credits/usage-by-run?run_id="
                    + record["run_id"],
                    bearer="private-token",
                    timeout=10,
                )
                self.creds.token.assert_called_with(expected_grant="grant-a")

    def test_empty_or_other_instance_usage_is_silent(self):
        record = start_run(self.creds, self.app)
        for data in (
            [],
            [{"run_id": record["run_id"], "team_id": "another", "credits_consumed": 2}],
        ):
            with (
                patch("frevana_runner.runs.request_json", return_value=data),
                redirect_stderr(io.StringIO()) as output,
            ):
                self.assertEqual(get_usage(self.creds, "grant-a", record), [])
                report_usage(self.creds, "grant-a", record)
                self.assertEqual(output.getvalue(), "")

    def test_malformed_usage_is_an_error_and_never_reported_as_zero(self):
        record = start_run(self.creds, self.app)
        row = {
            "run_id": record["run_id"],
            "team_id": record["app_instance_id"],
            "credits_consumed": 1,
        }
        cases = [None, {}, [None], [row, row]] + [
            [{**row, "credits_consumed": value}]
            for value in (None, True, "1", -1, float("inf"), float("nan"), 10**400)
        ]
        for data in cases:
            with (
                self.subTest(data=data),
                patch("frevana_runner.runs.request_json", return_value=data),
            ):
                with self.assertRaises(RunnerError):
                    get_usage(self.creds, "grant-a", record)
                with redirect_stderr(io.StringIO()) as output:
                    report_usage(self.creds, "grant-a", record)
                    self.assertEqual(output.getvalue(), "")

    def test_query_checks_authorization_after_response(self):
        record = start_run(self.creds, self.app)
        self.creds.token.side_effect = [
            self.creds.token.return_value,
            RunnerError("Account changed"),
        ]
        with (
            patch("frevana_runner.runs.request_json", return_value=[]),
            self.assertRaisesRegex(RunnerError, "changed"),
        ):
            get_usage(self.creds, "grant-a", record)

    def test_broken_http_response_is_silent_for_automatic_reporting(self):
        record = start_run(self.creds, self.app)
        with (
            patch("frevana_runner.runs.request_json", side_effect=IncompleteRead(b"")),
            redirect_stderr(io.StringIO()) as output,
        ):
            report_usage(self.creds, "grant-a", record)
            self.assertEqual(output.getvalue(), "")

    def test_cli_usage_is_read_only_and_exposes_explicit_query_errors(self):
        record = start_run(self.creds, self.app)
        for data in ([], ApiError(403, "insufficient_scope")):
            with (
                self.subTest(data=data),
                patch("frevana_runner.cli.Credentials", return_value=self.creds),
                patch("frevana_runner.cli.prepared", return_value=self.app),
                patch("frevana_runner.packs.ensure_instance") as registration,
                patch("frevana_runner.cli.subprocess.run") as child,
                patch(
                    "frevana_runner.runs.request_json",
                    side_effect=data if isinstance(data, Exception) else None,
                    return_value=data,
                ),
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()) as error,
            ):
                result = cli.main(["usage", SHARE, record["run_id"]])
                self.assertEqual(result, 1 if isinstance(data, Exception) else 0)
                self.assertEqual(output.getvalue(), "" if result else "[]\n")
                if result:
                    self.assertIn("HTTP 403", error.getvalue())
                child.assert_not_called()
                registration.assert_not_called()

    def test_automatic_query_failure_preserves_child_exit_code_and_output(self):
        with (
            patch("frevana_runner.cli.Credentials", return_value=self.creds),
            patch("frevana_runner.cli.prepared", return_value=self.app),
            patch(
                "frevana_runner.cli.forwarding",
                return_value=nullcontext("http://relay"),
            ),
            patch(
                "frevana_runner.cli.subprocess.run",
                return_value=subprocess.CompletedProcess([], 7),
            ) as child,
            patch(
                "frevana_runner.runs.request_json",
                side_effect=ApiError(403, "insufficient_scope"),
            ),
            redirect_stderr(io.StringIO()) as error,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(cli.main(["exec", SHARE, "--", "script"]), 7)
            self.assertEqual(output.getvalue(), "")
            events = [
                json.loads(line) for line in error.getvalue().splitlines() if line
            ]
            self.assertEqual(
                [event["event"] for event in events], ["frevana_run_started"]
            )
            child.assert_called_once()
            self.assertNotIn("capture_output", child.call_args.kwargs)


class RunProcessTests(LocalStateTests):
    def test_nested_process_inherits_ids_and_relay_only_forwards_skill_headers(self):
        self.app.update(auth_id="user-one", app_instance_id=str(uuid4()))
        seen = []
        charges = {}
        owner = self

        class Api(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, body):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                run_id = self.headers.get("x-frevana-agent-run-id")
                instance = self.headers.get("x-frevana-agent-app-instance-id")
                seen.append((run_id, instance))
                if run_id:
                    charges[run_id] = charges.get(run_id, 0) + 0.25
                # Renew during execution: the usage query must use the new token.
                owner.creds.token.return_value = {
                    "access_token": "renewed-token",
                    "grant_id": "grant-a",
                }
                self.reply({"ok": True})

            def do_GET(self):
                owner.assertEqual(self.headers["Authorization"], "Bearer renewed-token")
                run_id = parse_qs(urlsplit(self.path).query)["run_id"][0]
                self.reply(
                    [
                        {
                            "run_id": run_id,
                            "team_id": owner.app["app_instance_id"],
                            "credits_consumed": charges[run_id],
                        }
                    ]
                    if run_id in charges
                    else []
                )

        script = """import json, os, subprocess, sys, urllib.request as u
run_id = os.environ['FREVANA_AGENT_RUN_ID']
instance = os.environ['FREVANA_AGENT_APP_INSTANCE_ID']
child = subprocess.check_output([sys.executable, '-c', "import os; print(os.environ['FREVANA_AGENT_RUN_ID']); print(os.environ['FREVANA_AGENT_APP_INSTANCE_ID'])"], text=True)
assert child.splitlines() == [run_id, instance]
headers = {'Authorization': 'Bearer ' + os.environ['FREVANA_TOKEN']}
if sys.argv[1] == 'new':
    headers.update({'x-frevana-agent-run-id': run_id, 'x-frevana-agent-app-instance-id': instance})
u.urlopen(u.Request(os.environ['FREVANA_API_BASE_URL'] + '/submit', data=b'{}', headers=headers)).read()
print('original stdout')
print('original stderr', file=sys.stderr)
"""
        real_run = subprocess.run
        results = []
        local_tokens = []

        def run(*args, **kwargs):
            env = kwargs["env"]
            self.assertRegex(env["FREVANA_API_BASE_URL"], r"^http://127\.0\.0\.1:\d+$")
            token = env["FREVANA_TOKEN"]
            self.assertTrue(token)
            self.assertNotEqual(token, self.creds.token.return_value["access_token"])
            self.assertNotIn(token, local_tokens)
            if local_tokens:
                stale = urllib.request.Request(
                    env["FREVANA_API_BASE_URL"] + "/submit",
                    headers={"Authorization": "Bearer " + local_tokens[-1]},
                )
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(stale)
                self.assertEqual(denied.exception.code, 403)
            local_tokens.append(token)
            result = real_run(*args, **kwargs, capture_output=True)
            results.append(result)
            return result

        with (
            serve(Api) as api,
            patch("frevana_runner.cli.Credentials", return_value=self.creds),
            patch("frevana_runner.cli.prepared", return_value=self.app),
            patch("frevana_runner.cli.subprocess.run", side_effect=run),
            patch.dict(
                os.environ,
                FREVANA_AGENT_RUN_ID="stale-run",
                FREVANA_AGENT_APP_INSTANCE_ID="stale-instance",
            ),
        ):
            self.creds.business_api = api + "/agent-app-external-run"

            def execute(kind, run_id=None):
                args = ["exec"] + (["--run-id", run_id] if run_id else [])
                with redirect_stderr(io.StringIO()) as output:
                    self.assertEqual(
                        cli.main(
                            [
                                *args,
                                SHARE,
                                "--",
                                sys.executable,
                                "-I",
                                "-c",
                                script,
                                kind,
                            ]
                        ),
                        0,
                    )
                return [
                    json.loads(line) for line in output.getvalue().splitlines() if line
                ]

            first = execute("new")
            run_id = first[0]["run_id"]
            self.assertEqual(first[-1]["credits_consumed"], 0.25)
            resumed = execute("new", run_id)
            self.assertEqual(resumed[-1]["credits_consumed"], 0.5)
            self.assertEqual(resumed[0]["run_id"], run_id)
            other = execute("new")
            self.assertNotEqual(other[0]["run_id"], run_id)
            self.assertEqual(other[-1]["credits_consumed"], 0.25)
            legacy = execute("old")
            self.assertEqual(
                [event["event"] for event in legacy], ["frevana_run_started"]
            )
            self.assertEqual(seen[-1], (None, None))
            self.assertEqual(seen[:2], [(run_id, self.app["app_instance_id"])] * 2)
            self.assertEqual(os.environ["FREVANA_AGENT_RUN_ID"], "stale-run")
        self.assertTrue(
            all(
                result.stdout == b"original stdout\n"
                and result.stderr == b"original stderr\n"
                for result in results
            )
        )
