from __future__ import annotations

import json
import os
import queue
import re
import select
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from . import __version__
from .direct import (
    DirectAuthError,
    DirectFetchError,
    _auth_plan_type_changed,
    _credit_window,
    _direct_deadline,
    _extract_auth_details,
    _normalized_plan_type,
    auth_email_from_payload,
    auth_identity_changed,
    auth_identity_from_payload,
    auth_plan_type_from_payload,
    read_auth_json_file,
)
from .extractor import LOCAL_TZ
from .json_utils import loads_strict
from .models import MODEL_CAPABILITY_TTL, Account, AccountStatus, AccountUsage, LimitWindow
from .usage_limits import parse_app_server_usage_pools
from .usage_resets import parse_usage_resets

APP_SERVER_BACKEND = "app-server"
APP_SERVER_TIMEOUT_SECONDS = 30
FIVE_HOUR_WINDOW_MINUTES = 300
WEEKLY_WINDOW_MINUTES = 10_080
APP_SERVER_MAX_LINE_BYTES = 2_000_000
APP_SERVER_MAX_MESSAGES = 100
APP_SERVER_STDERR_BYTES = 4096
APP_SERVER_READER_JOIN_TIMEOUT_SECONDS = 2
TOKEN_REFRESH_WINDOW_SECONDS = 15 * 60
HIVE_PROBE_MODELS = ("gpt-6-luna", "gpt-6-sol", "gpt-6.2-sol")
HIVE_SOL_PROBE_MODELS = tuple(model for model in HIVE_PROBE_MODELS if model.endswith("-sol"))
_HIVE_PROBE_REPLY = "OK"
_HIVE_SOL_REVISION = re.compile(r"gpt-[0-9]+(?:\.[0-9]+)*-sol")
_HIVE_ACCOUNT_DIGEST = re.compile(r"[a-f0-9]{64}")


def is_bound_hive_sol_probe(model: object, account_id: str, account_sha256: object) -> bool:
    return (
        account_id == "GPT1"
        and type(account_sha256) is str
        and _HIVE_ACCOUNT_DIGEST.fullmatch(account_sha256) is not None
        and type(model) is str
        and len(model) <= 128
        and _HIVE_SOL_REVISION.fullmatch(model) is not None
    )


class AppServerError(Exception):
    pass


class AppServerUnavailableError(AppServerError):
    pass


class AppServerProtocolError(AppServerError):
    pass


class AppServerAuthError(AppServerError):
    pass


class AppServerFetchError(AppServerError):
    pass


def _app_server_deadline(timeout_seconds: int | float) -> float:
    try:
        return _direct_deadline(timeout_seconds)
    except DirectFetchError as exc:
        raise AppServerFetchError(
            "app server timeout must be a positive finite number"
        ) from exc


def fetch_account_usage_app_server(
    account: Account,
    *,
    timeout_seconds: int | float = APP_SERVER_TIMEOUT_SECONDS,
    codex_command: str | None = None,
    hive_model_probe: str | None = None,
    hive_probe_account_sha256: str | None = None,
) -> AccountUsage:
    if not isinstance(account, Account):
        raise ValueError("account is invalid")
    if (
        hive_model_probe is not None
        and hive_model_probe not in HIVE_PROBE_MODELS
        and not is_bound_hive_sol_probe(hive_model_probe, account.id, hive_probe_account_sha256)
    ):
        raise ValueError("unsupported Hive probe model")
    captured_at = datetime.now(tz=LOCAL_TZ)
    try:
        (
            auth_path,
            auth_metadata,
            auth_user_id_before,
            auth_account_id_before,
            auth_plan_type_before,
            auth_email_before,
        ) = _auth_context(account)
        if not (auth_user_id_before or auth_account_id_before):
            raise DirectAuthError("auth.json has no account identity")
        def verify_probe_account() -> None:
            if hive_probe_account_sha256 is not None:
                _require_probe_account(_auth_context(account)[3], hive_probe_account_sha256)

        if hive_probe_account_sha256 is not None:
            _require_probe_account(auth_account_id_before, hive_probe_account_sha256)
        refresh = _should_refresh(auth_metadata.get("auth_access_expires_at"), now=captured_at)
        payload = _read_rate_limits(
            auth_path.parent,
            refresh=refresh,
            timeout_seconds=timeout_seconds,
            codex_command=codex_command,
            expected_plan_type=auth_plan_type_before,
            expected_email=auth_email_before,
            expected_account_id=auth_account_id_before,
            hive_model_probe=hive_model_probe,
            **({"before_probe": verify_probe_account} if hive_probe_account_sha256 else {}),
        )
        (
            _,
            auth_metadata,
            auth_user_id,
            auth_account_id,
            auth_plan_type,
            auth_email,
        ) = _auth_context(account)
        if auth_identity_changed(
            before_user_id=auth_user_id_before,
            before_account_id=auth_account_id_before,
            after_user_id=auth_user_id,
            after_account_id=auth_account_id,
        ):
            raise AppServerAuthError("auth.json identity changed during rate-limit request")
        if _auth_plan_type_changed(auth_plan_type_before, auth_plan_type):
            raise AppServerAuthError("auth.json plan type changed during rate-limit request")
        if _auth_email_changed(auth_email_before, auth_email):
            raise AppServerAuthError("auth.json email changed during rate-limit request")
        five_hour, weekly = _windows_from_response(payload)
        credits = _credit_window(payload, captured_at)
        main, model_pools = parse_app_server_usage_pools(
            payload,
            captured_at=captured_at,
            model_ids=payload.get("_model_ids", ()),
        )
        if main is not None and _ordinary_usage_denied(payload):
            main = replace(main, allowed=False)
        has_dynamic_usage = bool(
            main and main.has_valid_usage
        )
        status = (
            AccountStatus.OK
            if has_dynamic_usage
            else AccountStatus.PARTIAL
        )
        observation = payload.get("_hive_model_probe")
        return AccountUsage(
            account_id=account.id,
            label=account.label,
            captured_at=captured_at,
            five_hour=five_hour,
            weekly=weekly,
            credits=credits,
            main=main,
            models=model_pools,
            usage_resets=parse_usage_resets(payload),
            status=status,
            error=(
                None
                if status == AccountStatus.OK
                else _missing_usage_limits_error(
                    payload,
                    auth_plan_type,
                    five_hour,
                    weekly,
                )
            ),
            auth_last_refresh=auth_metadata.get("auth_last_refresh"),
            auth_access_expires_at=auth_metadata.get("auth_access_expires_at"),
            auth_id_expires_at=auth_metadata.get("auth_id_expires_at"),
            backend_configured=account.backend,
            backend_used=APP_SERVER_BACKEND,
            backend_user_id=auth_user_id,
            backend_account_id=auth_account_id,
            model_capability_observations=(
                ({**observation, "account_id": account.id},)
                if observation is not None
                else ()
            ),
            model_capability_catalog=payload.get("_visible_model_ids"),
            model_capability_probe=hive_model_probe,
        )
    except (DirectAuthError, AppServerAuthError) as exc:
        return AccountUsage(
            account_id=account.id,
            label=account.label,
            captured_at=captured_at,
            status=AccountStatus.LOGIN_REQUIRED,
            error=_bounded_error(exc),
            backend_configured=account.backend,
            backend_used=APP_SERVER_BACKEND,
            cache_invalidated=True,
        )
    except AppServerUnavailableError:
        raise
    except AppServerError as exc:
        return AccountUsage(
            account_id=account.id,
            label=account.label,
            captured_at=captured_at,
            status=AccountStatus.ERROR,
            error=_bounded_error(exc),
            backend_configured=account.backend,
            backend_used=APP_SERVER_BACKEND,
            cache_invalidated=True,
        )


def _auth_context(
    account: Account,
) -> tuple[
    Path,
    dict[str, datetime | None],
    str | None,
    str | None,
    str | None,
    str | None,
]:
    if account.auth_json_path is None or account.auth_json_path == "":
        raise DirectAuthError("account has no auth_json_path")
    if not isinstance(account.auth_json_path, str):
        raise DirectAuthError("account auth_json_path is invalid")
    try:
        path = Path(account.auth_json_path).expanduser()
    except RuntimeError as exc:
        raise DirectAuthError("account auth_json_path is invalid") from exc
    if path.name != "auth.json":
        raise DirectAuthError("app-server requires auth_json_path filename auth.json")
    # Preserve CODEX_HOME validation precedence before reading auth.json.
    _validate_codex_home(path.parent)
    raw, _ = read_auth_json_file(path)
    try:
        payload = loads_strict(raw)
    except ValueError as exc:
        raise DirectAuthError("invalid auth.json") from exc
    if not isinstance(payload, dict):
        raise DirectAuthError("invalid auth.json structure")
    _, auth_metadata = _extract_auth_details(payload, path=path)
    auth_user_id, auth_account_id = auth_identity_from_payload(payload, path=path)
    return (
        path,
        auth_metadata,
        auth_user_id,
        auth_account_id,
        auth_plan_type_from_payload(payload, path=path),
        auth_email_from_payload(payload, path=path),
    )


def _require_probe_account(account_id: str | None, approved_sha256: str) -> None:
    if not account_id or sha256(account_id.encode()).hexdigest() != approved_sha256:
        raise AppServerAuthError("Codex auth differs from the approved Hive probe account")


def _read_rate_limits(
    codex_home: Path,
    *,
    refresh: bool,
    timeout_seconds: int | float,
    codex_command: str | None,
    expected_plan_type: str | None,
    expected_email: str | None,
    expected_account_id: str | None = None,
    hive_model_probe: str | None = None,
    before_probe: Callable[[], None] | None = None,
) -> dict[str, Any]:
    _validate_codex_home(codex_home)
    command = _resolve_codex(codex_command)
    deadline = _app_server_deadline(timeout_seconds)
    process = _start_app_server(command, codex_home)
    reader = _LineReader(process.stdout)
    stderr_reader = _StderrReader(process.stderr)
    try:
        reader.start()
        stderr_reader.start()
        _send(
            process,
            {
                "method": "initialize",
                "id": 1,
                "params": {
                    "clientInfo": {
                        "name": "codex_usage",
                        "title": "codex-usage",
                        "version": __version__,
                    },
                    **({"capabilities": {"experimentalApi": True}} if hive_model_probe else {}),
                },
            },
            deadline=deadline,
        )
        _response_for(reader, 1, deadline=deadline, stderr_reader=stderr_reader)
        _send(process, {"method": "initialized", "params": {}}, deadline=deadline)
        def read_account(request_id: int, *, refresh_token: bool) -> dict[str, Any]:
            _send(
                process,
                {
                    "method": "account/read",
                    "id": request_id,
                    "params": {"refreshToken": refresh_token},
                },
                deadline=deadline,
            )
            account_result = _response_for(
                reader,
                request_id,
                deadline=deadline,
                stderr_reader=stderr_reader,
            )
            return _validate_server_account(
                account_result.get("account"), expected_plan_type, expected_email
            )

        def read_rate_limits(request_id: int) -> dict[str, Any]:
            rate_limits = _request_rate_limits(
                process,
                reader,
                request_id=request_id,
                deadline=deadline,
                stderr_reader=stderr_reader,
            )
            response_account_id = rate_limits.get("accountId")
            if (
                response_account_id is not None
                and (expected_account_id is not None or hive_model_probe is not None)
                and response_account_id != expected_account_id
            ):
                raise AppServerProtocolError(
                    "Codex app server quota account differs from auth.json"
                )
            return rate_limits

        def read_account_and_catalog(
            request_id: int, *, refresh_token: bool
        ) -> dict[str, Any]:
            account_payload = read_account(request_id, refresh_token=refresh_token)
            rate_limits = read_rate_limits(request_id + 1)
            model_ids, visible_model_ids = _request_model_catalog(
                process,
                reader,
                request_id=request_id + 2,
                deadline=deadline,
                stderr_reader=stderr_reader,
                include_hidden=hive_model_probe is None,
            )
            result = _with_model_ids(rate_limits, model_ids)
            result["account"] = account_payload
            result["_visible_model_ids"] = (
                visible_model_ids if visible_model_ids and _ordinary_quota_available(rate_limits)
                else ()
            )
            return result

        try:
            result = read_account_and_catalog(2, refresh_token=refresh)
        except AppServerAuthError:
            if refresh:
                raise
            result = read_account_and_catalog(4, refresh_token=True)
        if (
            hive_model_probe is not None
            and hive_model_probe in result["_visible_model_ids"]
        ):
            if before_probe is not None:
                before_probe()
            observation, meter_limit_reached = _probe_hive_model(
                process,
                reader,
                stderr_reader,
                model=hive_model_probe,
                cwd=codex_home,
                deadline=deadline,
            )
            # A terminal turn may have consumed quota even when the probe failed.
            post_turn = _with_model_ids(read_rate_limits(9), result["_model_ids"])
            post_turn["account"] = result["account"]
            if meter_limit_reached and not _ordinary_usage_denied(post_turn):
                raise AppServerProtocolError("Codex app server quota conflicts with probe meter")
            quota_available = _ordinary_quota_available(post_turn)
            post_turn["_visible_model_ids"] = (
                result["_visible_model_ids"] if quota_available else ()
            )
            if observation is not None and quota_available:
                post_turn["_hive_model_probe"] = observation
            result = post_turn
        return result
    finally:
        _stop_process(process, readers=(reader, stderr_reader))


def _validate_server_account(
    account: object, expected_plan_type: str | None, expected_email: str | None
) -> dict[str, Any]:
    if not isinstance(account, dict) or account.get("type") != "chatgpt":
        raise AppServerAuthError("Codex app server requires ChatGPT login")
    server_plan_type = account.get("planType")
    if expected_plan_type and server_plan_type is not None and (
        not isinstance(server_plan_type, str)
        or not server_plan_type
        or len(server_plan_type) > 64
        or any(
            char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
            for char in server_plan_type
        )
        or _normalized_plan_type(server_plan_type) != _normalized_plan_type(expected_plan_type)
    ):
        raise AppServerAuthError("Codex app server plan type differs from auth.json")
    server_email = account.get("email")
    if expected_email and server_email is not None and (
        not isinstance(server_email, str) or server_email.casefold() != expected_email.casefold()
    ):
        raise AppServerAuthError("Codex app server email differs from auth.json")
    return account


def _auth_email_changed(before: str | None, after: str | None) -> bool:
    if before is None or after is None:
        return before != after
    return before.casefold() != after.casefold()


def _request_rate_limits(
    process: subprocess.Popen[bytes],
    reader: _LineReader,
    *,
    request_id: int,
    deadline: float,
    stderr_reader: _StderrReader,
) -> dict[str, Any]:
    _send(
        process,
        {"method": "account/rateLimits/read", "id": request_id},
        deadline=deadline,
    )
    response = _response_for(
        reader,
        request_id,
        deadline=deadline,
        stderr_reader=stderr_reader,
    )
    if not isinstance(response, dict):
        raise AppServerProtocolError("app server rate-limit result is not an object")
    return response


def _request_model_catalog(
    process: subprocess.Popen[bytes],
    reader: _LineReader,
    *,
    request_id: int,
    deadline: float,
    stderr_reader: _StderrReader,
    include_hidden: bool = True,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    _send(
        process,
        {
            "method": "model/list",
            "id": request_id,
            "params": {"includeHidden": include_hidden, "limit": 100},
        },
        deadline=deadline,
    )
    response = _response_for(
        reader,
        request_id,
        deadline=deadline,
        stderr_reader=stderr_reader,
    )
    data = response.get("data")
    if not isinstance(data, list) or len(data) > 100:
        raise AppServerProtocolError("app server model list is invalid")
    model_ids: dict[str, bool] = {}
    for item in data:
        if not isinstance(item, dict):
            raise AppServerProtocolError("app server model entry is invalid")
        model = item["model"] if "model" in item else item.get("id")
        if (
            not isinstance(model, str)
            or not model
            or len(model) > 120
            or model.strip() != model
            or any(
                char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
                for char in model
            )
        ):
            raise AppServerProtocolError("app server model id is invalid")
        hidden = item.get("hidden", include_hidden)
        visible = hidden is False
        model_ids[model] = model_ids.get(model, True) and visible
    return tuple(model_ids), tuple(model for model, visible in model_ids.items() if visible)


def _with_model_ids(
    rate_limits: dict[str, Any], model_ids: tuple[str, ...]
) -> dict[str, Any]:
    result = dict(rate_limits)
    result["_model_ids"] = model_ids
    return result


def _ordinary_quota_available(payload: dict[str, Any]) -> bool:
    if payload.get("ordinaryUsageAllowed") is not True or _ordinary_usage_denied(payload):
        return False
    now = datetime.now(UTC)
    main, _ = parse_app_server_usage_pools(payload, captured_at=now)
    return bool(
        main
        and main.has_valid_usage
        and not main.exhausted
        and any(_windows_from_response(payload))
        and all(window.reset_at is not None and window.reset_at > now for window in main.windows)
    )


def _ordinary_usage_denied(payload: dict[str, Any]) -> bool:
    by_id = payload.get("rateLimitsByLimitId")
    codex = by_id.get("codex") if isinstance(by_id, dict) else None
    return payload.get("ordinaryUsageAllowed") is False or any(
        _rate_limit_reported(snapshot) for snapshot in (payload.get("rateLimits"), codex)
    )


def _rate_limit_reported(snapshot: object) -> bool:
    limit_reached = snapshot.get("rateLimitReachedType") if isinstance(snapshot, dict) else None
    return limit_reached is not None and limit_reached is not False


def _probe_hive_model(
    process: subprocess.Popen[bytes],
    reader: _LineReader,
    stderr_reader: _StderrReader,
    *,
    model: str,
    cwd: Path,
    deadline: float,
) -> tuple[dict[str, object] | None, bool]:
    _send(
        process,
        {
            "id": 7,
            "method": "thread/start",
            "params": {
                "model": model,
                "modelProvider": "openai",
                "allowProviderModelFallback": False,
                "approvalPolicy": "never",
                "cwd": str(cwd),
                "ephemeral": True,
                "sandbox": "read-only",
                "config": {
                    "features.apps": False,
                    "features.hooks": False,
                    "features.plugins": False,
                    "features.shell_tool": False,
                    "mcp_servers": {},
                    "web_search": "disabled",
                },
            },
        },
        deadline=deadline,
    )
    thread_result = _response_for(reader, 7, deadline=deadline, stderr_reader=stderr_reader)
    thread = thread_result.get("thread")
    thread_id = thread.get("id") if isinstance(thread, dict) else None
    if (
        not isinstance(thread_id, str)
        or not thread_id
        or thread_result.get("model") != model
        or thread_result.get("modelProvider") != "openai"
    ):
        return None, False

    pending: list[dict[str, Any]] = []
    _send(
        process,
        {
            "id": 8,
            "method": "turn/start",
            "params": {
                "threadId": thread_id,
                "model": model,
                "effort": "low",
                "input": [
                    {
                        "type": "text",
                        "text": f"Reply exactly: {_HIVE_PROBE_REPLY}",
                        "text_elements": [],
                    }
                ],
            },
        },
        deadline=deadline,
    )
    result = _response_for(
        reader, 8, deadline=deadline, stderr_reader=stderr_reader, pending=pending
    )
    turn = result.get("turn")
    turn_id = turn.get("id") if isinstance(turn, dict) else None
    if not isinstance(turn_id, str) or not turn_id:
        raise AppServerProtocolError("Codex app server probe turn identity is missing")
    return _read_hive_probe_observation(
        reader, pending, model=model, thread_id=thread_id, turn_id=turn_id, deadline=deadline
    )


def _probe_meter_status(limits: object) -> tuple[bool, bool]:
    if not isinstance(limits, dict) or limits.get("limitId") != "codex":
        return False, False
    windows = tuple(
        window for window in (limits.get("primary"), limits.get("secondary"))
        if isinstance(window, dict) and _valid_used_percent(window)
    )
    reached = _rate_limit_reported(limits) or any(
        window["usedPercent"] == 100 for window in windows
    )
    return bool(windows), reached


def _probe_item_status(method: str, item: object) -> tuple[bool, bool | None]:
    if not isinstance(item, dict):
        return True, None
    item_type = item.get("type")
    if method == "item/completed" and item_type == "agentMessage":
        return False, item.get("text") == _HIVE_PROBE_REPLY
    return item_type not in {"userMessage", "agentMessage", "reasoning", "plan"}, None


def _read_hive_probe_observation(
    reader: _LineReader,
    pending: list[dict[str, Any]],
    *,
    model: str,
    thread_id: str,
    turn_id: str,
    deadline: float,
) -> tuple[dict[str, object] | None, bool]:
    turn_started = found_meter = found_reply = False
    unexpected_turn_event = meter_limit_reached = False
    for index in range(APP_SERVER_MAX_MESSAGES):
        message = pending[index] if index < len(pending) else _read_server_message(reader, deadline)
        method, params = message.get("method"), message.get("params")
        if not isinstance(params, dict):
            continue
        if method == "account/rateLimits/updated" and turn_started:
            has_meter, reached = _probe_meter_status(params.get("rateLimits"))
            found_meter |= has_meter
            meter_limit_reached |= reached
        if params.get("threadId") != thread_id:
            continue
        if method == "turn/started":
            item = params.get("turn")
            turn_started |= isinstance(item, dict) and item.get("id") == turn_id
        if method == "turn/completed":
            item = params.get("turn")
            if not isinstance(item, dict) or item.get("id") != turn_id:
                continue
            if (
                item.get("status") != "completed"
                or not found_reply
                or not found_meter
                or unexpected_turn_event
                or meter_limit_reached
            ):
                return None, meter_limit_reached
            observed = datetime.now(UTC)
            return {
                "catalog_observed_at": observed.isoformat().replace("+00:00", "Z"),
                "catalog_fresh_until": (observed + MODEL_CAPABILITY_TTL)
                .isoformat()
                .replace("+00:00", "Z"),
                "catalog_visible": True,
                "meter_visible": True,
                "model_id": model,
                "runner_id": "codex_cli",
                "runner_invocable": True,
                "supported_in_api": True,
            }, False
        if params.get("turnId") != turn_id:
            continue
        unexpected_turn_event |= method == "model/rerouted"
        if method in {"item/started", "item/completed"}:
            unexpected_item, reply_matches = _probe_item_status(method, params.get("item"))
            unexpected_turn_event |= unexpected_item
            if reply_matches is not None:
                found_reply = reply_matches
    raise AppServerProtocolError("Codex app server probe turn did not complete")


def _resolve_codex(explicit: str | None) -> str:
    if explicit is None:
        value = shutil.which("codex")
        if not value:
            raise AppServerUnavailableError("codex command was not found")
    else:
        if not isinstance(explicit, str) or not explicit or explicit != explicit.strip():
            raise AppServerUnavailableError("codex command is invalid")
        value = explicit
    try:
        path = Path(value).expanduser()
    except RuntimeError as exc:
        raise AppServerUnavailableError("codex command is invalid") from exc
    if not path.is_file() or not os.access(path, os.X_OK):
        raise AppServerUnavailableError("codex command is not executable")
    return str(path)


def _start_app_server(command: str, codex_home: Path) -> subprocess.Popen[bytes]:
    _validate_codex_home(codex_home)
    env = _app_server_environment(codex_home)
    try:
        return subprocess.Popen(
            [command, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise AppServerUnavailableError("could not start codex app server") from exc


def _validate_codex_home(codex_home: Path) -> None:
    _assert_no_symlink_ancestors(codex_home)
    if codex_home.is_symlink() or not codex_home.is_dir():
        raise AppServerAuthError("CODEX_HOME must be a real directory")


def _assert_no_symlink_ancestors(path: Path) -> None:
    raw_path = Path(path)
    absolute = raw_path if raw_path.is_absolute() else Path.cwd() / raw_path
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        if part == ".":
            continue
        if part == "..":
            current = current.parent
            continue
        current /= part
        if current.is_symlink():
            raise AppServerAuthError("CODEX_HOME must not contain symlinks")


def _app_server_environment(codex_home: Path) -> dict[str, str]:
    names = {
        "HOME",
        "PATH",
        "LANG",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key in names or key.startswith("LC_")
    }
    env["CODEX_HOME"] = str(codex_home)
    return env


def _send(
    process: subprocess.Popen[bytes],
    message: dict[str, Any],
    *,
    deadline: float,
) -> None:
    if process.stdin is None:
        raise AppServerProtocolError("app server stdin is unavailable")
    raw = json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(raw) > 64_000:
        raise AppServerProtocolError("app server request is too large")
    try:
        file_descriptor = process.stdin.fileno()
    except (AttributeError, OSError, ValueError) as exc:
        raise AppServerProtocolError("app server stdin is unavailable") from exc
    try:
        os.set_blocking(file_descriptor, False)
    except (OSError, ValueError) as exc:
        raise AppServerProtocolError("could not configure codex app server stdin") from exc
    offset = 0
    while offset < len(raw):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AppServerFetchError("codex app server timed out")
        try:
            _, writable, _ = select.select([], [file_descriptor], [], remaining)
        except (OSError, ValueError) as exc:
            raise AppServerProtocolError("could not monitor codex app server stdin") from exc
        if not writable:
            raise AppServerFetchError("codex app server timed out")
        try:
            written = os.write(file_descriptor, raw[offset:])
        except BlockingIOError:
            continue
        except OSError as exc:
            raise AppServerProtocolError("could not write to codex app server") from exc
        if written <= 0:
            raise AppServerProtocolError("could not write to codex app server")
        offset += written


def _response_for(
    reader: _LineReader,
    request_id: int,
    *,
    deadline: float,
    stderr_reader: _StderrReader,
    pending: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    for _ in range(APP_SERVER_MAX_MESSAGES):
        payload = _read_server_message(reader, deadline)
        if not _response_id_matches(payload.get("id"), request_id):
            if pending is not None and "method" in payload:
                pending.append(payload)
            continue
        if "error" in payload:
            error = payload["error"]
            if error is None:
                raise AppServerProtocolError(
                    "codex app server returned an invalid error"
                )
            _raise_rpc_error(error)
        result = payload.get("result")
        if not isinstance(result, dict):
            raise AppServerProtocolError("codex app server result is not an object")
        return result
    raise AppServerProtocolError("too many codex app server messages")


def _read_server_message(reader: _LineReader, deadline: float) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise AppServerFetchError("codex app server timed out")
    try:
        item = reader.items.get(timeout=remaining)
    except queue.Empty as exc:
        raise AppServerFetchError("codex app server timed out") from exc
    if isinstance(item, Exception):
        if isinstance(item, EOFError):
            raise AppServerUnavailableError("codex app server exited unexpectedly") from item
        raise AppServerProtocolError(str(item)) from item
    try:
        payload = loads_strict(item.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AppServerProtocolError("codex app server returned invalid JSON") from exc
    return payload if isinstance(payload, dict) else {}


def _response_id_matches(value: Any, request_id: int) -> bool:
    return type(value) is type(request_id) and value == request_id


def _raise_rpc_error(error: Any) -> None:
    if not isinstance(error, dict):
        raise AppServerProtocolError("codex app server returned an invalid error")
    code = error.get("code")
    message = re.sub(
        r"\s+", " ", str(error.get("message") or "app server request failed")
    ).strip()[:500]
    lower = message.lower()
    if code == -32601 or "method not found" in lower or "unknown method" in lower:
        raise AppServerUnavailableError("installed Codex does not support rate-limit RPC")
    if any(word in lower for word in ("auth", "login", "token", "unauthorized", "forbidden")):
        raise AppServerAuthError(message)
    raise AppServerFetchError(message)


def _windows_from_response(
    payload: dict[str, Any],
) -> tuple[LimitWindow | None, LimitWindow | None]:
    if not isinstance(payload, dict):
        raise AppServerProtocolError("app server response is not an object")
    snapshot = payload.get("rateLimits")
    raw_by_id = payload.get("rateLimitsByLimitId")
    if raw_by_id is not None and not isinstance(raw_by_id, dict):
        raise AppServerProtocolError(
            "app server rateLimitsByLimitId is not an object"
        )
    by_id = raw_by_id if isinstance(raw_by_id, dict) else {}
    codex_snapshot = by_id.get("codex") if isinstance(by_id, dict) else None
    has_codex_buckets = isinstance(codex_snapshot, dict) and any(
        isinstance(codex_snapshot.get(key), dict) for key in ("primary", "secondary")
    )
    if isinstance(snapshot, dict):
        snapshot = dict(snapshot)
    elif has_codex_buckets:
        snapshot = {}
    else:
        raise AppServerProtocolError("app server response has no rateLimits object")
    top_level_snapshot = dict(snapshot)
    if has_codex_buckets and isinstance(codex_snapshot, dict):
        for key in ("primary", "secondary"):
            value = codex_snapshot.get(key)
            if isinstance(value, dict):
                if not _valid_used_percent(value):
                    continue
                duration = value.get("windowDurationMins")
                if (
                    duration is not None
                    and _strict_int(duration)
                    not in {FIVE_HOUR_WINDOW_MINUTES, WEEKLY_WINDOW_MINUTES}
                ):
                    continue
                if duration is None:
                    top_level = top_level_snapshot.get(key)
                    top_level_duration = (
                        _strict_int(top_level.get("windowDurationMins"))
                        if isinstance(top_level, dict)
                        else None
                    )
                    if top_level_duration in {
                        FIVE_HOUR_WINDOW_MINUTES,
                        WEEKLY_WINDOW_MINUTES,
                    }:
                        continue
                    if (
                        isinstance(top_level, dict)
                        and top_level.get("windowDurationMins") is not None
                    ):
                        # An explicit unsupported or malformed top-level
                        # duration makes a duration-less nested bucket
                        # unclassifiable; do not infer a false 5h/weekly value.
                        continue
                snapshot[key] = value
    if not isinstance(snapshot, dict):
        raise AppServerProtocolError("app server response has no rateLimits object")
    candidates: list[tuple[str, dict[str, Any]]] = []
    for key in ("primary", "secondary"):
        value = snapshot.get(key)
        if isinstance(value, dict) and _valid_used_percent(value):
            candidates.append((key, value))
    if not candidates:
        return None, None

    duration_candidates: dict[int, list[tuple[str, dict[str, Any]]]] = {}
    for item in candidates:
        duration = _strict_int(item[1].get("windowDurationMins"))
        if duration is not None:
            duration_candidates.setdefault(duration, []).append(item)
    with_duration = {
        duration: items[0]
        for duration, items in duration_candidates.items()
        if len(items) == 1
    }
    if with_duration:
        five_item = with_duration.get(FIVE_HOUR_WINDOW_MINUTES)
        weekly_item = with_duration.get(WEEKLY_WINDOW_MINUTES)
        secondary = candidates[1] if len(candidates) > 1 else None
        if (
            five_item is None
            and _window_duration_is_missing(candidates[0][1])
            and weekly_item is not None
        ):
            five_item = candidates[0] if candidates[0][0] == "primary" else None
        if (
            weekly_item is None
            and secondary is not None
            and _window_duration_is_missing(secondary[1])
            and five_item is not None
        ):
            weekly_item = secondary if secondary and secondary[0] == "secondary" else None
    elif duration_candidates:
        five_item = None
        weekly_item = None
    else:
        by_key = dict(candidates)
        primary = by_key.get("primary")
        secondary_window = by_key.get("secondary")
        five_item = (
            ("primary", primary)
            if primary is not None and _window_duration_is_missing(primary)
            else None
        )
        weekly_item = (
            ("secondary", secondary_window)
            if secondary_window is not None
            and _window_duration_is_missing(secondary_window)
            else None
        )
    five = _window("five_hour", five_item[1]) if five_item else None
    weekly = _window("weekly", weekly_item[1]) if weekly_item else None
    return five, weekly


def _missing_usage_limits_error(
    payload: dict[str, Any],
    backend_plan_type: str | None,
    five_hour: LimitWindow | None,
    weekly: LimitWindow | None,
) -> str:
    plan = _normalized_plan_type(backend_plan_type) if backend_plan_type else "unknown"
    available: set[str] = set()
    if five_hour is not None and five_hour.has_usage_value:
        available.add("5h")
    if weekly is not None and weekly.has_usage_value:
        available.add("weekly")
    if len(available) == 1:
        available_window = next(iter(available))
        missing_window = "weekly" if available_window == "5h" else "5h"
        return (
            f"{missing_window} limit unavailable in app server response "
            f"(plan {plan}; available window {available_window})"
        )

    unsupported = _unsupported_window_durations(payload)
    if unsupported:
        durations = ", ".join(f"{minutes}m" for minutes in sorted(unsupported))
        return (
            "requested 5h/weekly limits unavailable in app server response "
            f"(plan {plan}; backend window {durations})"
        )
    return "usage limits not found in app server response"


def _unsupported_window_durations(payload: dict[str, Any]) -> set[int]:
    if not isinstance(payload, dict):
        return set()
    snapshots: list[dict[str, Any]] = []
    top_level = payload.get("rateLimits")
    if isinstance(top_level, dict):
        snapshots.append(top_level)
    by_id = payload.get("rateLimitsByLimitId")
    codex_snapshot = by_id.get("codex") if isinstance(by_id, dict) else None
    if isinstance(codex_snapshot, dict):
        snapshots.append(codex_snapshot)

    unsupported: set[int] = set()
    for snapshot in snapshots:
        for key in ("primary", "secondary"):
            window = snapshot.get(key)
            if not isinstance(window, dict) or not _valid_used_percent(window):
                continue
            duration = _strict_int(window.get("windowDurationMins"))
            if duration is not None and duration > 0 and duration not in {
                FIVE_HOUR_WINDOW_MINUTES,
                WEEKLY_WINDOW_MINUTES,
            }:
                unsupported.add(duration)
    return unsupported


def _window(name: str, payload: dict[str, Any]) -> LimitWindow:
    used = _strict_int(payload.get("usedPercent"))
    if used is None or not 0 <= used <= 100:
        raise AppServerProtocolError("app server usedPercent is invalid")
    reset_value = _strict_int(payload.get("resetsAt"))
    reset_at = None
    if reset_value is not None:
        try:
            reset_at = datetime.fromtimestamp(reset_value, tz=UTC).astimezone(LOCAL_TZ)
        except (OSError, OverflowError, ValueError):
            # Keep a valid usage value; state expiry can still use the known
            # window duration when the server's reset timestamp is unusable.
            reset_at = None
    return LimitWindow(
        name=name,
        used=float(used),
        limit=100.0,
        remaining=float(100 - used),
        percent=float(100 - used),
        reset_at=reset_at,
        raw=None,
        source=APP_SERVER_BACKEND,
    )


def _strict_int(value: Any) -> int | None:
    if type(value) is not int:
        return None
    return value


def _valid_used_percent(payload: dict[str, Any]) -> bool:
    used = _strict_int(payload.get("usedPercent"))
    return used is not None and 0 <= used <= 100


def _window_duration_is_missing(payload: dict[str, Any]) -> bool:
    return "windowDurationMins" not in payload or payload.get("windowDurationMins") is None


def _should_refresh(expiry: datetime | None, *, now: datetime) -> bool:
    if expiry is None:
        return False
    return (expiry - now).total_seconds() <= TOKEN_REFRESH_WINDOW_SECONDS


def _stop_process(
    process: subprocess.Popen[bytes],
    *,
    readers: tuple[threading.Thread, ...] = (),
) -> None:
    try:
        _close_process_stream(getattr(process, "stdin", None))
        if process.poll() is not None:
            _signal_process_group(process, signal.SIGTERM, fallback=False)
            return
        if not _signal_process_group(process, signal.SIGTERM):
            return
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            if not _signal_process_group(process, signal.SIGKILL):
                return
            try:
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                return
        except OSError:
            return
    finally:
        _close_process_stream(getattr(process, "stdout", None))
        _close_process_stream(getattr(process, "stderr", None))
        for reader in readers:
            try:
                reader.join(timeout=APP_SERVER_READER_JOIN_TIMEOUT_SECONDS)
            except RuntimeError:
                pass


def _close_process_stream(stream: Any) -> None:
    if stream is None:
        return
    close = getattr(stream, "close", None)
    if not callable(close):
        return
    try:
        close()
    except (OSError, ValueError):
        pass


def _signal_process_group(
    process: subprocess.Popen[bytes], signum: int, *, fallback: bool = True
) -> bool:
    pid = getattr(process, "pid", None)
    if type(pid) is int and pid > 0:
        try:
            os.killpg(pid, signum)
            return True
        except (OSError, ValueError):
            pass
    if not fallback:
        return False
    try:
        if signum == signal.SIGKILL:
            process.kill()
        else:
            process.terminate()
        return True
    except OSError:
        return False


def _bounded_error(exc: Exception) -> str:
    return re.sub(r"\s+", " ", str(exc)).strip()[:500] or type(exc).__name__


class _LineReader(threading.Thread):
    def __init__(self, stream: Any):
        super().__init__(daemon=True)
        self.stream = stream
        self.items: queue.Queue[bytes | Exception] = queue.Queue(
            maxsize=APP_SERVER_MAX_MESSAGES + 1
        )

    def run(self) -> None:
        if self.stream is None:
            self._put_item(
                AppServerProtocolError("app server stdout is unavailable"),
                replace_oldest=True,
            )
            return
        try:
            while True:
                line = self.stream.readline(APP_SERVER_MAX_LINE_BYTES + 1)
                if not line:
                    self._put_item(
                        EOFError("codex app server closed stdout"),
                        replace_oldest=True,
                    )
                    return
                if len(line) > APP_SERVER_MAX_LINE_BYTES or not line.endswith(b"\n"):
                    self._put_item(
                        AppServerProtocolError("codex app server response is too large"),
                        replace_oldest=True,
                    )
                    return
                if not self._put_item(line):
                    self._put_item(
                        AppServerProtocolError(
                            "codex app server returned too many pending messages"
                        ),
                        replace_oldest=True,
                    )
                    return
        except (OSError, ValueError):
            self._put_item(
                AppServerProtocolError("could not read codex app server output"),
                replace_oldest=True,
            )

    def _put_item(self, item: bytes | Exception, *, replace_oldest: bool = False) -> bool:
        try:
            self.items.put_nowait(item)
            return True
        except queue.Full:
            if not replace_oldest:
                return False
            try:
                self.items.get_nowait()
            except queue.Empty:
                return False
            try:
                self.items.put_nowait(item)
                return True
            except queue.Full:
                return False


class _StderrReader(threading.Thread):
    def __init__(self, stream: Any):
        super().__init__(daemon=True)
        self.stream = stream
        self._chunks: list[bytes] = []
        self._size = 0

    def run(self) -> None:
        if self.stream is None:
            return
        try:
            while True:
                chunk = self.stream.read(1024)
                if not chunk:
                    return
                if self._size < APP_SERVER_STDERR_BYTES:
                    kept = chunk[: APP_SERVER_STDERR_BYTES - self._size]
                    self._chunks.append(kept)
                    self._size += len(kept)
        except (OSError, ValueError):
            return

    def text(self) -> str:
        raw = b"".join(self._chunks)
        text = raw.decode("utf-8", errors="replace")
        return re.sub(r"\s+", " ", text).strip()[:500]
