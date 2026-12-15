import argparse
import json
import os
import secrets
import subprocess
import sys
import zipfile
from http.client import HTTPException
from pathlib import Path

from keyring.errors import KeyringError

from .auth import ORIGINS, Credentials, RunnerError
from .credits import credit_notice, get_credits
from .packs import key, prepare, prepared, share_code, share_environment, write_json
from .relay import forwarding
from .runs import emit_event, get_usage, read_run, report_usage, start_run


def main(argv=None):
    parser = argparse.ArgumentParser(prog="frevana-runner")
    parser.add_argument(
        "--environment", choices=ORIGINS, help="Defaults to the share URL's environment"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("prepare").add_argument("share")
    sub.add_parser(
        "credits", help="Check the authorized account's balance and billing links"
    ).add_argument("share")
    run = sub.add_parser("exec")
    run.add_argument(
        "--run-id",
        help="Reuse a prior run for subsequent steps or recovery (before share)",
    )
    run.add_argument("share")
    run.add_argument("command", nargs=argparse.REMAINDER)
    usage = sub.add_parser("usage", help="Read the attributed credits for a saved run")
    usage.add_argument("share")
    usage.add_argument("run_id")
    result = sub.add_parser("result")
    result.add_argument("share")
    result.add_argument("job_id")
    result.add_argument("--save", type=Path, help="Save the JSON result from this file")
    sub.add_parser("logout")
    args = parser.parse_args(argv)
    try:
        if args.action == "logout":
            credentials = Credentials(args.environment or "production")
            print(json.dumps(credentials.logout()))
            return 0
        environment = share_environment(args.share, args.environment)
        code = share_code(args.share, environment)
        credentials = Credentials(environment)
        if args.action == "prepare":
            print(json.dumps(prepare(credentials, code), ensure_ascii=False))
            return 0
        if args.action == "credits":
            balance = get_credits(credentials)
            print(json.dumps(balance, ensure_ascii=False))
            return 0 if balance["balance_status"] == "known" else 1
        if args.action == "exec":
            command = args.command[1:] if args.command[:1] == ["--"] else args.command
            if not command:
                parser.error("exec needs a command after --")
        grant = credentials.token()["grant_id"]
        app = prepared(credentials, code, grant, with_instance=args.action == "exec")
        if args.action == "usage":
            record = read_run(credentials, app, args.run_id)
            print(json.dumps(get_usage(credentials, grant, record)))
            return 0
        if args.action == "result":
            if not any(job["id"] == args.job_id for job in app["jobs"]):
                raise RunnerError("Unknown job in this snapshot.")
            path = Path(app["data_root"]) / "results" / (key(args.job_id) + ".json")
            if args.save:
                write_json(path, json.loads(args.save.read_text(encoding="utf8")))
                print(json.dumps({"path": str(path)}))
            else:
                print(path.read_text(encoding="utf8") if path.exists() else "{}")
            return 0
        credentials.token(expected_grant=grant)
        record = start_run(credentials, app, args.run_id)
        local_token = secrets.token_urlsafe(32)
        with forwarding(
            credentials,
            grant,
            local_token,
            on_credit_error=credit_notice(environment),
        ) as base:
            env = dict(
                os.environ,
                PACK_ROOT=app["pack_root"],
                AEO_DATA_ROOT=app["data_root"],
                FREVANA_TOKEN=local_token,
                FREVANA_API_BASE=base,
                FREVANA_API_BASE_URL=base,
                FREVANA_AGENT_RUN_ID=record["run_id"],
                FREVANA_AGENT_APP_INSTANCE_ID=record["app_instance_id"],
            )
            emit_event(
                "frevana_run_started",
                run_id=record["run_id"],
                app_instance_id=record["app_instance_id"],
            )
            completed = subprocess.run(
                command, cwd=app["pack_root"], env=env, check=False
            )
        report_usage(credentials, grant, record)
        return completed.returncode
    except KeyringError:
        print(
            "frevana-runner: Open your system credential store and try again.",
            file=sys.stderr,
        )
        return 1
    except (
        RunnerError,
        OSError,
        ValueError,
        KeyError,
        zipfile.BadZipFile,
        HTTPException,
    ) as e:
        print(f"frevana-runner: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
