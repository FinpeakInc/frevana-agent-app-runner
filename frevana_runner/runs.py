"""Persist execution identities and read server-attributed credit totals."""

import json
import math
import sys
from http.client import HTTPException
from urllib.parse import urlencode
from uuid import UUID, uuid4

from keyring.errors import KeyringError

from .auth import RunnerError, request_json
from .packs import account_state, key, write_json


def run_binding(creds, app, run_id):
    if not app.get("auth_id") or not app.get("app_instance_id"):
        raise RunnerError("Prepare this share to register its App instance first.")
    return {
        "environment": creds.environment,
        "auth_id": app["auth_id"],
        "share_id": app["share_id"],
        "agent_app_id": app["agent_app_id"],
        "app_instance_id": app["app_instance_id"],
        "run_id": run_id,
    }


def run_path(creds, record):
    return (
        account_state(creds, "runs", record["auth_id"])
        / key(record["share_id"])
        / (record["run_id"] + ".json")
    )


def read_run(creds, app, run_id):
    try:
        run_id = str(UUID(run_id))
    except ValueError:
        raise RunnerError(
            "Expected a RUN_ID returned by frevana-runner exec."
        ) from None
    expected = run_binding(creds, app, run_id)
    path = run_path(creds, expected)
    if not path.exists():
        raise RunnerError(
            "Unknown run for this account and share. Use its original RUN_ID."
        )
    saved = json.loads(path.read_text(encoding="utf8"))
    if saved != expected:
        raise RunnerError(
            "The saved run does not match this account, share and App instance."
        )
    return saved


def start_run(creds, app, run_id=None):
    if run_id is not None:
        return read_run(creds, app, run_id)
    record = run_binding(creds, app, str(uuid4()))
    write_json(run_path(creds, record), record)
    return record


def get_usage(creds, grant, record):
    data = request_json(
        creds.business_api
        + "/credits/usage-by-run?"
        + urlencode({"run_id": record["run_id"]}),
        bearer=creds.token(expected_grant=grant)["access_token"],
        timeout=10,
    )
    creds.token(expected_grant=grant)
    if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
        raise RunnerError("Frevana did not return valid run credit usage.")
    matches = [
        row
        for row in data
        if row.get("run_id") == record["run_id"]
        and row.get("team_id") == record["app_instance_id"]
    ]
    if not matches:
        return []
    amount = matches[0].get("credits_consumed")
    try:
        valid = type(amount) in (int, float) and math.isfinite(amount) and amount >= 0
    except OverflowError:
        valid = False
    if len(matches) != 1 or not valid:
        raise RunnerError("Frevana did not return valid run credit usage.")
    return [
        {
            "run_id": record["run_id"],
            "team_id": record["app_instance_id"],
            "credits_consumed": amount,
        }
    ]


def emit_event(event, **fields):
    try:
        sys.stderr.write("\n" + json.dumps({"event": event, **fields}) + "\n")
        sys.stderr.flush()
    except OSError:
        pass  # A closed diagnostic stream must not change the script's outcome.


def report_usage(creds, grant, record):
    try:
        rows = get_usage(creds, grant, record)
    except (RunnerError, KeyringError, OSError, ValueError, HTTPException):
        return  # Accounting is best effort; explicit `usage` reports query errors.
    for row in rows:
        emit_event("frevana_run_usage", **row)
