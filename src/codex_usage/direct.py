from __future__ import annotations

import base64
import errno
import math
import os
import re
import stat
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request, urlopen

from .extractor import LOCAL_TZ, MAX_JSON_CANDIDATES, JsonCandidate, extract_windows
from .identity import backend_identity_from_payload, backend_plan_type_from_payload
from .json_utils import loads_strict
from .models import (
    Account,
    AccountStatus,
    AccountUsage,
    LimitWindow,
    credit_values_match,
    credit_window_remaining_percent,
)
from .private_io import assert_no_symlink_ancestors
from .usage_limits import (
    SPARK_METERED_FEATURE,
    SPARK_MODEL,
    parse_wham_usage_pools,
)
from .usage_resets import parse_usage_resets

WHAM_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
_PATH_TYPE = type(Path())
DIRECT_RESPONSE_SAMPLE_COUNT = 3
DIRECT_STABILITY_ATTEMPTS = 3
DIRECT_STABILITY_RETRY_DELAY_SECONDS = 0.05
DIRECT_RESET_BUCKET_SECONDS = 5
DIRECT_RESET_TRANSITION_MARGIN_SECONDS = 30
DIRECT_PROGRESSIVE_STEP_PERCENT = 1
MAX_RESPONSE_BYTES = 2_000_000
MAX_AUTH_JSON_BYTES = 1_000_000
MAX_ACCESS_TOKEN_CHARS = 16_384
MAX_AUTH_ID_CHARS = 256
MAX_CREDIT_SOURCE_CONTAINERS = MAX_JSON_CANDIDATES
MAX_CREDIT_CANDIDATES = MAX_JSON_CANDIDATES
PROC_SELF_FD_RE = re.compile(r"^/proc/self/fd/([0-9]+)$")
PLAN_TYPE_ALIASES = {"pro": "plus"}
SUPPORTED_WINDOW_SECONDS = frozenset((18_000, 604_800))
IDENTITY_CACHE_INVALIDATION_ERRORS = frozenset(
    (
        "backend response has no account identity",
        "backend response has ambiguous account identity",
        "backend response belongs to a different account",
        "backend response contains multiple backend accounts",
        "backend response does not identify one account",
    )
)
_DIRECT_AUTH_ERROR_CODE_RE = re.compile(r"^direct auth failed:\s*HTTP\s+(\d{3})\b")


def default_auth_json_path() -> Path:
    return Path.home() / ".codex" / "auth.json"


def fetch_account_usage_direct(
    account: Account,
    *,
    auth_json_path: Path | None = None,
    reject_ambiguous_backend_identity: bool = False,
    timeout_seconds: int | float = 20,
) -> AccountUsage:
    if not isinstance(account, Account):
        raise ValueError("account is invalid")
    captured_at = datetime.now(tz=LOCAL_TZ)
    auth_metadata: dict[str, datetime | None] = {}
    auth_user_id: str | None = None
    auth_account_id: str | None = None
    auth_plan_type: str | None = None
    try:
        path = _resolve_auth_json_path(account, auth_json_path)
        deadline = _direct_deadline(timeout_seconds)
        (
            token,
            auth_metadata,
            auth_user_id,
            auth_account_id,
            auth_plan_type,
        ) = _load_auth_token_and_metadata(path)
        if _is_access_token_expired(auth_metadata.get("auth_access_expires_at"), now=captured_at):
            return AccountUsage(
                account_id=account.id,
                label=account.label,
                captured_at=captured_at,
                status=AccountStatus.LOGIN_REQUIRED,
                error=_expired_auth_error(account.id, auth_metadata.get("auth_access_expires_at")),
                auth_last_refresh=auth_metadata.get("auth_last_refresh"),
                auth_access_expires_at=auth_metadata.get("auth_access_expires_at"),
                auth_id_expires_at=auth_metadata.get("auth_id_expires_at"),
                backend_user_id=auth_user_id,
                backend_account_id=auth_account_id,
                cache_invalidated=True,
            )
        try:
            payload = _fetch_stable_wham_usage(
                token,
                account_id=auth_account_id,
                timeout_seconds=timeout_seconds,
                deadline=deadline,
            )
        except DirectAuthError as exc:
            if not _is_retryable_direct_auth_error(exc):
                raise
            try:
                (
                    refreshed_token,
                    refreshed_metadata,
                    refreshed_user_id,
                    refreshed_account_id,
                    refreshed_plan_type,
                ) = _load_auth_token_and_metadata(path)
            except DirectAuthError:
                raise exc from None
            if auth_identity_changed(
                before_user_id=auth_user_id,
                before_account_id=auth_account_id,
                after_user_id=refreshed_user_id,
                after_account_id=refreshed_account_id,
            ) or _auth_plan_type_changed(auth_plan_type, refreshed_plan_type):
                auth_user_id = None
                auth_account_id = None
                auth_plan_type = None
                raise DirectAuthError("auth.json identity changed during usage request") from None
            if (
                refreshed_token == token
                or _is_access_token_expired(
                    refreshed_metadata.get("auth_access_expires_at"),
                    now=datetime.now(tz=LOCAL_TZ),
                )
            ):
                raise exc from None
            token = refreshed_token
            auth_metadata = refreshed_metadata
            auth_user_id = refreshed_user_id
            auth_account_id = refreshed_account_id
            auth_plan_type = refreshed_plan_type
            payload = _fetch_stable_wham_usage(
                token,
                account_id=auth_account_id,
                timeout_seconds=timeout_seconds,
                deadline=deadline,
            )
        (
            _,
            refreshed_metadata,
            refreshed_user_id,
            refreshed_account_id,
            refreshed_plan_type,
        ) = (
            _load_auth_token_and_metadata(path)
        )
        if auth_identity_changed(
            before_user_id=auth_user_id,
            before_account_id=auth_account_id,
            after_user_id=refreshed_user_id,
            after_account_id=refreshed_account_id,
        ) or _auth_plan_type_changed(auth_plan_type, refreshed_plan_type):
            # Do not let a pre-request identity authorize stale values after a token switch.
            auth_user_id = None
            auth_account_id = None
            auth_plan_type = None
            raise DirectAuthError("auth.json identity changed during usage request")
        auth_metadata = refreshed_metadata
        auth_user_id = refreshed_user_id
        auth_account_id = refreshed_account_id
        auth_plan_type = refreshed_plan_type
        backend_user_id, backend_account_id = backend_identity_from_payload(payload)
        try:
            backend_plan_type = backend_plan_type_from_payload(payload)
        except ValueError as exc:
            raise DirectFetchError(str(exc)) from exc
        try:
            backend_user_id, backend_account_id = canonical_backend_identity(
                backend_user_id,
                backend_account_id,
                auth_user_id=auth_user_id,
                auth_account_id=auth_account_id,
                auth_plan_type=auth_plan_type,
                backend_plan_type=backend_plan_type,
                require_backend_identity=True,
                require_backend_account_id=True,
                reject_ambiguous_backend_identity=reject_ambiguous_backend_identity,
            )
        except ValueError as exc:
            raise DirectFetchError(str(exc)) from exc
        if reject_ambiguous_backend_identity and not (
            auth_user_id or auth_account_id
        ):
            raise DirectFetchError("backend response identity cannot be verified")
        candidate = JsonCandidate(url=WHAM_USAGE_URL, payload=payload)
        five_hour, weekly = extract_windows(
            body_text="",
            json_candidates=(candidate,),
            now=captured_at,
        )
        main, model_pools = parse_wham_usage_pools(
            payload,
            captured_at=captured_at,
            source=f"json:{_redact_url(WHAM_USAGE_URL)}",
        )
        credits = _credit_window(payload, captured_at)
        main_is_usable = main is None or main.has_valid_usage
        has_dynamic_usage = bool(
            main_is_usable
            and main
            and main.windows
        )
        status = (
            AccountStatus.OK
            if main_is_usable
            and (has_dynamic_usage or _has_usage_values(five_hour, weekly))
            else AccountStatus.PARTIAL
        )
        error = (
            None
            if status == AccountStatus.OK
            else _missing_usage_limits_error(payload, backend_plan_type)
        )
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
            error=error,
            auth_last_refresh=auth_metadata.get("auth_last_refresh"),
            auth_access_expires_at=auth_metadata.get("auth_access_expires_at"),
            auth_id_expires_at=auth_metadata.get("auth_id_expires_at"),
            source_urls=(_redact_url(WHAM_USAGE_URL),),
            backend_user_id=auth_user_id or backend_user_id,
            backend_account_id=auth_account_id or backend_account_id,
        )
    except DirectAuthError as exc:
        return AccountUsage(
            account_id=account.id,
            label=account.label,
            captured_at=captured_at,
            status=AccountStatus.LOGIN_REQUIRED,
            error=str(exc),
            auth_last_refresh=auth_metadata.get("auth_last_refresh"),
            auth_access_expires_at=auth_metadata.get("auth_access_expires_at"),
            auth_id_expires_at=auth_metadata.get("auth_id_expires_at"),
            backend_user_id=auth_user_id,
            backend_account_id=auth_account_id,
            cache_invalidated=True,
        )
    except DirectFetchError as exc:
        return AccountUsage(
            account_id=account.id,
            label=account.label,
            captured_at=captured_at,
            status=AccountStatus.ERROR,
            error=str(exc),
            auth_last_refresh=auth_metadata.get("auth_last_refresh"),
            auth_access_expires_at=auth_metadata.get("auth_access_expires_at"),
            auth_id_expires_at=auth_metadata.get("auth_id_expires_at"),
            backend_user_id=auth_user_id,
            backend_account_id=auth_account_id,
            cache_invalidated=True,
        )


class DirectAuthError(Exception):
    pass


class DirectFetchError(Exception):
    pass


def _direct_deadline(timeout_seconds: int | float) -> float:
    if type(timeout_seconds) not in (int, float):
        raise DirectFetchError("direct timeout must be a positive finite number")
    try:
        seconds = float(timeout_seconds)
    except (OverflowError, TypeError, ValueError):
        raise DirectFetchError(
            "direct timeout must be a positive finite number"
        ) from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise DirectFetchError("direct timeout must be a positive finite number")
    deadline = time.monotonic() + seconds
    if not math.isfinite(deadline):
        raise DirectFetchError("direct timeout must be a positive finite number")
    return deadline


def _remaining_direct_timeout(deadline: float) -> float:
    if type(deadline) not in (int, float):
        raise DirectFetchError("direct fetch timed out")
    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or remaining <= 0:
        raise DirectFetchError("direct fetch timed out")
    return remaining


def _missing_usage_limits_error(
    payload: dict[str, Any],
    backend_plan_type: str | None,
) -> str:
    rate_limit = payload.get("rate_limit")
    unsupported: list[int] = []
    available: set[int] = set()
    if type(rate_limit) is dict:
        for key in ("primary_window", "secondary_window"):
            window = rate_limit.get(key)
            if type(window) is not dict:
                continue
            raw_seconds = window.get("limit_window_seconds")
            if type(raw_seconds) not in (int, float):
                continue
            try:
                seconds = float(cast(int | float, raw_seconds))
            except (OverflowError, TypeError, ValueError):
                continue
            if (
                seconds > 0
                and seconds.is_integer()
            ):
                duration = int(seconds)
                if duration not in SUPPORTED_WINDOW_SECONDS:
                    unsupported.append(duration)
                else:
                    used_percent = window.get("used_percent")
                    if (
                        type(used_percent) in (int, float)
                        and 0 <= cast(int | float, used_percent) <= 100
                    ):
                        available.add(duration)
    if backend_plan_type is None or type(backend_plan_type) is not str:
        plan = "unknown"
    else:
        plan = _normalized_plan_type(backend_plan_type) or "unknown"
    if not unsupported and len(available) == 1:
        available_window = "5h" if 18_000 in available else "weekly"
        missing_window = "weekly" if 18_000 in available else "5h"
        return (
            f"{missing_window} limit unavailable in direct response "
            f"(plan {plan}; available window {available_window})"
        )
    if not unsupported:
        return "usage limits not found in direct response"
    durations = ", ".join(f"{seconds}s" for seconds in sorted(set(unsupported)))
    return (
        "requested 5h/weekly limits unavailable in direct response "
        f"(plan {plan}; backend window {durations})"
    )


def _is_retryable_direct_auth_error(error: DirectAuthError) -> bool:
    if type(error) is not DirectAuthError:
        return False
    match = _DIRECT_AUTH_ERROR_CODE_RE.match(str(error))
    if match is None:
        return False
    return match.group(1) in {"401", "403"}


def _is_identity_attribution_error(error: str) -> bool:
    if type(error) is not str:
        return False
    return error in IDENTITY_CACHE_INVALIDATION_ERRORS


def auth_identity_changed(
    *,
    before_user_id: str | None,
    before_account_id: str | None,
    after_user_id: str | None,
    after_account_id: str | None,
) -> bool:
    """Treat account IDs as primary while rejecting two known user IDs that differ."""
    if any(
        value is not None and type(value) is not str
        for value in (
            before_user_id,
            before_account_id,
            after_user_id,
            after_account_id,
        )
    ):
        return True
    if before_account_id or after_account_id:
        if before_account_id != after_account_id:
            return True
        return before_user_id != after_user_id
    return before_user_id != after_user_id


def _resolve_auth_json_path(account: Account, override: Path | None) -> Path:
    if override is not None:
        if type(override) is not _PATH_TYPE:
            raise DirectAuthError("auth.json path is invalid")
        try:
            return override.expanduser()
        except RuntimeError as exc:
            raise DirectAuthError("auth.json path is invalid") from exc
    configured_path = account.auth_json_path
    if configured_path is None:
        return default_auth_json_path()
    if type(configured_path) is not str:
        raise DirectAuthError("auth.json path is invalid")
    if not configured_path:
        return default_auth_json_path()
    try:
        return Path(configured_path).expanduser()
    except RuntimeError as exc:
        raise DirectAuthError("auth.json path is invalid") from exc


def _load_auth_token_and_metadata(
    path: Path,
) -> tuple[str, dict[str, datetime | None], str | None, str | None, str | None]:
    raw, _ = read_auth_json_file(path)
    try:
        payload = loads_strict(raw)
    except ValueError as exc:
        raise DirectAuthError(f"invalid auth.json: {path}") from exc
    if type(payload) is not dict:
        raise DirectAuthError(f"invalid auth.json structure: {path}")
    token, metadata = _extract_auth_details(payload, path=path)
    auth_user_id, auth_account_id = auth_identity_from_payload(payload, path=path)
    auth_plan_type = auth_plan_type_from_payload(payload, path=path)
    return token, metadata, auth_user_id, auth_account_id, auth_plan_type


def auth_identity_from_payload(
    payload: dict[str, Any],
    *,
    path: Path,
) -> tuple[str | None, str | None]:
    if type(payload) is not dict:
        return None, None
    tokens = payload.get("tokens")
    if type(tokens) is not dict:
        return None, None

    user_ids: list[str] = []
    account_ids: list[str] = []
    top_level_account_id = _auth_account_id_from_payload(payload, path=path)
    if top_level_account_id is not None:
        account_ids.append(top_level_account_id)
    for token_name in ("id_token", "access_token"):
        claims = _current_jwt_claims(tokens.get(token_name))
        if type(claims) is not dict:
            continue
        claim_sources = [claims]
        auth_claims = claims.get("https://api.openai.com/auth")
        if "https://api.openai.com/auth" in claims:
            if type(auth_claims) is not dict:
                raise DirectAuthError(f"auth.json token auth claims are invalid: {path}")
            claim_sources.append(auth_claims)
        for claim_source in claim_sources:
            user_ids.extend(
                _strict_auth_identity_values(
                    claim_source,
                    ("chatgpt_user_id", "user_id"),
                    path=path,
                )
            )
            account_ids.extend(
                _strict_auth_identity_values(
                    claim_source,
                    ("chatgpt_account_id",),
                    path=path,
                )
            )
    if len(set(user_ids)) > 1 or len(set(account_ids)) > 1:
        raise DirectAuthError(f"auth.json token identities disagree: {path}")
    return (
        user_ids[0] if user_ids else None,
        account_ids[0] if account_ids else None,
    )


def auth_identity_from_file(path: Path) -> tuple[str | None, str | None]:
    path = _expanded_auth_path(path)
    raw, _ = read_auth_json_file(path)
    try:
        payload = loads_strict(raw)
    except ValueError as exc:
        raise DirectAuthError(f"invalid auth.json: {path}") from exc
    if type(payload) is not dict:
        raise DirectAuthError(f"invalid auth.json structure: {path}")
    return auth_identity_from_payload(payload, path=path)


def auth_identity_for_account(account: Account) -> tuple[str | None, str | None]:
    if not isinstance(account, Account):
        raise DirectAuthError("account is invalid")
    auth_json_path = account.auth_json_path
    if auth_json_path is None:
        return None, None
    if type(auth_json_path) is not str:
        raise DirectAuthError("auth.json path is invalid")
    if not auth_json_path:
        return None, None
    return auth_identity_from_file(Path(auth_json_path))


def _auth_is_api_key_only(account: Account) -> bool:
    """Recognize the explicit non-OAuth Codex credential format."""
    auth_path = account.auth_json_path
    if not isinstance(auth_path, str) or not auth_path:
        return False
    try:
        raw, _ = read_auth_json_file(_expanded_auth_path(Path(auth_path)))
        payload = loads_strict(raw)
    except (DirectAuthError, ValueError):
        return False
    if not isinstance(payload, dict) or not payload.keys() <= {
        "auth_mode", "OPENAI_API_KEY", "tokens", "last_refresh"
    }:
        return False
    api_key = payload.get("OPENAI_API_KEY")
    last_refresh = payload.get("last_refresh")
    return (
        payload.get("auth_mode") == "apikey"
        and payload.get("tokens") is None
        and isinstance(api_key, str)
        and bool(api_key.strip())
        and (last_refresh is None or isinstance(last_refresh, str))
    )


def auth_email_from_payload(
    payload: dict[str, Any],
    *,
    path: Path,
) -> str | None:
    if type(payload) is not dict:
        return None
    tokens = payload.get("tokens")
    if type(tokens) is not dict:
        return None
    emails: list[str] = []
    for token_name in ("id_token", "access_token"):
        claims = _current_jwt_claims(tokens.get(token_name))
        if type(claims) is not dict or "email" not in claims:
            continue
        email = _safe_auth_identity(claims.get("email"))
        if email is None:
            raise DirectAuthError(f"auth.json token email is invalid: {path}")
        emails.append(email)
    if len({email.casefold() for email in emails}) > 1:
        raise DirectAuthError(f"auth.json token emails disagree: {path}")
    return emails[0] if emails else None


def auth_email_from_file(path: Path) -> str | None:
    path = _expanded_auth_path(path)
    raw, _ = read_auth_json_file(path)
    try:
        payload = loads_strict(raw)
    except ValueError as exc:
        raise DirectAuthError(f"invalid auth.json: {path}") from exc
    if type(payload) is not dict:
        raise DirectAuthError(f"invalid auth.json structure: {path}")
    return auth_email_from_payload(payload, path=path)


def auth_plan_type_from_payload(
    payload: dict[str, Any],
    *,
    path: Path,
) -> str | None:
    if type(payload) is not dict:
        return None
    tokens = payload.get("tokens")
    if type(tokens) is not dict:
        return None
    plan_types: list[str] = []
    for token_name in ("id_token", "access_token"):
        claims = _current_jwt_claims(tokens.get(token_name))
        if type(claims) is not dict:
            continue
        auth_claims = claims.get("https://api.openai.com/auth")
        if "https://api.openai.com/auth" not in claims:
            continue
        if type(auth_claims) is not dict:
            raise DirectAuthError(f"auth.json token auth claims are invalid: {path}")
        if "chatgpt_plan_type" not in auth_claims:
            continue
        plan_type = _safe_auth_plan_type(auth_claims["chatgpt_plan_type"])
        if plan_type is None:
            raise DirectAuthError(f"auth.json token plan type is invalid: {path}")
        plan_types.append(plan_type)
    if len(set(plan_types)) > 1:
        raise DirectAuthError(f"auth.json token plan types disagree: {path}")
    return plan_types[0] if plan_types else None


def auth_plan_type_from_file(path: Path) -> str | None:
    path = _expanded_auth_path(path)
    raw, _ = read_auth_json_file(path)
    try:
        payload = loads_strict(raw)
    except ValueError as exc:
        raise DirectAuthError(f"invalid auth.json: {path}") from exc
    if type(payload) is not dict:
        raise DirectAuthError(f"invalid auth.json structure: {path}")
    return auth_plan_type_from_payload(payload, path=path)


def auth_plan_type_for_account(account: Account) -> str | None:
    if not isinstance(account, Account):
        raise DirectAuthError("account is invalid")
    auth_json_path = account.auth_json_path
    if auth_json_path is None:
        return None
    if type(auth_json_path) is not str:
        raise DirectAuthError("auth.json path is invalid")
    if not auth_json_path:
        return None
    return auth_plan_type_from_file(Path(auth_json_path))


def _auth_account_id_from_payload(
    payload: dict[str, Any],
    *,
    path: Path,
) -> str | None:
    if type(payload) is not dict:
        return None
    tokens = payload.get("tokens")
    if type(tokens) is not dict:
        return None
    value = tokens.get("account_id")
    if value is None:
        return None
    if type(value) is not str:
        raise DirectAuthError(f"auth.json account_id is invalid: {path}")
    if not value or len(value) > MAX_AUTH_ID_CHARS or any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
        for char in value
    ):
        raise DirectAuthError(f"auth.json account_id is invalid: {path}")
    return value


def _safe_auth_identity(value: Any) -> str | None:
    if type(value) is not str:
        return None
    if not value or len(value) > MAX_AUTH_ID_CHARS or any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
        for char in value
    ):
        return None
    return value


def _strict_auth_identity_values(
    claims: dict[str, Any],
    names: tuple[str, ...],
    *,
    path: Path,
) -> list[str]:
    values: list[str] = []
    for name in names:
        if name not in claims:
            continue
        value = _safe_auth_identity(claims[name])
        if value is None:
            raise DirectAuthError(f"auth.json token identity claim is invalid: {path}")
        values.append(value)
    return values


def _safe_auth_plan_type(value: Any) -> str | None:
    if type(value) is not str:
        return None
    if not value or len(value) > 64 or any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value
    ):
        return None
    return value


def _auth_plan_type_changed(before: str | None, after: str | None) -> bool:
    if (
        (before is not None and type(before) is not str)
        or (after is not None and type(after) is not str)
    ):
        return True
    if before is None or after is None:
        return before != after
    return _normalized_plan_type(before) != _normalized_plan_type(after)


def _normalized_plan_type(value: str) -> str:
    if type(value) is not str:
        return ""
    normalized = value.strip().casefold()
    return PLAN_TYPE_ALIASES.get(normalized, normalized)


def _response_identity_matches_auth(
    *,
    backend_user_id: str | None,
    backend_account_id: str | None,
    auth_user_id: str | None,
    auth_account_id: str | None,
) -> bool:
    if any(
        value is not None and type(value) is not str
        for value in (
            backend_user_id,
            backend_account_id,
            auth_user_id,
            auth_account_id,
        )
    ):
        return False
    if backend_account_id and auth_account_id:
        if backend_account_id == auth_account_id:
            return (
                not backend_user_id
                or not auth_user_id
                or backend_user_id == auth_user_id
            )
        if backend_account_id == auth_user_id:
            return not backend_user_id or backend_user_id == auth_user_id
        return False
    if backend_account_id and auth_user_id:
        # WHAM can echo the shared user ID as account_id. Without the
        # configured account ID, an unrelated backend account is unverifiable.
        return (
            backend_account_id == auth_user_id
            and (not backend_user_id or backend_user_id == auth_user_id)
        )
    if auth_user_id and backend_user_id and backend_user_id != auth_user_id:
        return False
    return True


def canonical_backend_identity(
    backend_user_id: str | None,
    backend_account_id: str | None,
    *,
    auth_user_id: str | None,
    auth_account_id: str | None,
    auth_plan_type: str | None = None,
    backend_plan_type: str | None = None,
    require_backend_identity: bool = False,
    require_backend_account_id: bool = False,
    reject_ambiguous_backend_identity: bool = False,
) -> tuple[str | None, str | None]:
    for field, flag in (
        ("require_backend_identity", require_backend_identity),
        ("require_backend_account_id", require_backend_account_id),
        ("reject_ambiguous_backend_identity", reject_ambiguous_backend_identity),
    ):
        if type(flag) is not bool:
            raise ValueError(f"{field} is invalid")
    for field, value, maximum in (
        ("backend_user_id", backend_user_id, MAX_AUTH_ID_CHARS),
        ("backend_account_id", backend_account_id, MAX_AUTH_ID_CHARS),
        ("auth_user_id", auth_user_id, MAX_AUTH_ID_CHARS),
        ("auth_account_id", auth_account_id, MAX_AUTH_ID_CHARS),
        ("auth_plan_type", auth_plan_type, 64),
        ("backend_plan_type", backend_plan_type, 64),
    ):
        if value is not None and (
            type(value) is not str
            or not value
            or len(value) > maximum
            or any(
                char.isspace() or ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F
                for char in value
            )
        ):
            raise ValueError(f"{field} is invalid")
    if require_backend_identity and not (backend_user_id or backend_account_id):
        raise ValueError("backend response has no account identity")
    if require_backend_account_id and auth_account_id and not backend_account_id:
        raise ValueError("backend response has ambiguous account identity")
    if reject_ambiguous_backend_identity and auth_user_id and not auth_account_id:
        raise ValueError("backend response has ambiguous account identity")
    if (
        auth_plan_type
        and backend_plan_type
        and _normalized_plan_type(auth_plan_type)
        != _normalized_plan_type(backend_plan_type)
    ):
        raise ValueError("backend response belongs to a different account")
    if (
        auth_plan_type
        and auth_user_id
        and auth_account_id
        and backend_account_id == auth_user_id
        and backend_account_id != auth_account_id
        and not backend_plan_type
    ):
        raise ValueError("backend response belongs to a different account")
    if (
        reject_ambiguous_backend_identity
        and auth_user_id
        and auth_account_id
        and backend_account_id != auth_account_id
    ):
        raise ValueError("backend response has ambiguous account identity")
    if not _response_identity_matches_auth(
        backend_user_id=backend_user_id,
        backend_account_id=backend_account_id,
        auth_user_id=auth_user_id,
        auth_account_id=auth_account_id,
    ):
        raise ValueError("backend response belongs to a different account")
    return auth_user_id or backend_user_id, auth_account_id or backend_account_id


def auth_metadata_from_payload(payload: dict[str, Any]) -> dict[str, datetime | None]:
    if type(payload) is not dict:
        return {
            "auth_last_refresh": None,
            "auth_access_expires_at": None,
            "auth_id_expires_at": None,
    }
    tokens = payload.get("tokens")
    if type(tokens) is not dict:
        return {
            "auth_last_refresh": _parse_iso_datetime(payload.get("last_refresh")),
            "auth_access_expires_at": None,
            "auth_id_expires_at": None,
        }
    return {
        "auth_last_refresh": _parse_iso_datetime(payload.get("last_refresh")),
        "auth_access_expires_at": _jwt_expiry(tokens.get("access_token")),
        "auth_id_expires_at": _jwt_expiry(tokens.get("id_token")),
    }


def _extract_auth_details(
    payload: dict[str, Any], *, path: Path
) -> tuple[str, dict[str, datetime | None]]:
    if type(payload) is not dict:
        raise DirectAuthError(f"auth.json has no tokens object: {path}")
    tokens = payload.get("tokens")
    if type(tokens) is not dict:
        raise DirectAuthError(f"auth.json has no tokens object: {path}")
    access_token = tokens.get("access_token")
    if type(access_token) is not str or not access_token:
        raise DirectAuthError(f"auth.json has no access_token: {path}")
    if len(access_token) > MAX_ACCESS_TOKEN_CHARS:
        raise DirectAuthError("auth.json access_token too large")
    if any(
        char.isspace() or ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F
        for char in access_token
    ):
        raise DirectAuthError("auth.json access_token contains invalid characters")
    _validate_access_token_expiry(access_token, path=path)
    return access_token, auth_metadata_from_payload(payload)


def _validate_access_token_expiry(token: str, *, path: Path) -> None:
    if type(token) is not str:
        raise DirectAuthError(f"auth.json access_token expiry is invalid: {path}")
    claims = _jwt_claims(token)
    if type(claims) is not dict or "exp" not in claims:
        return
    expiry = claims.get("exp")
    if type(expiry) not in (int, float):
        raise DirectAuthError(f"auth.json access_token expiry is invalid: {path}")
    try:
        numeric_expiry = float(cast(int | float, expiry))
        if not math.isfinite(numeric_expiry):
            raise ValueError
        datetime.fromtimestamp(numeric_expiry, tz=UTC)
    except (OverflowError, OSError, TypeError, ValueError):
        raise DirectAuthError(f"auth.json access_token expiry is invalid: {path}") from None


def _proc_self_fd(path: Path) -> int | None:
    match = PROC_SELF_FD_RE.fullmatch(path.as_posix())
    if match is None:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _open_auth_json_fd(path: Path) -> int:
    inherited_fd = _proc_self_fd(path)
    if inherited_fd is not None:
        fd = -1
        try:
            fd = os.dup(inherited_fd)
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.lseek(fd, 0, os.SEEK_SET)
            return fd
        except OSError as exc:
            if fd >= 0:
                os.close(fd)
            raise DirectAuthError(f"cannot read auth.json: {path}") from exc

    try:
        assert_no_symlink_ancestors(path.parent, label="auth.json parent")
    except ValueError as exc:
        raise DirectAuthError(str(exc)) from exc
    if path.is_symlink():
        raise DirectAuthError(f"auth.json is not a regular file: {path}")
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO):
            raise DirectAuthError(f"auth.json is not a regular file: {path}") from exc
        raise DirectAuthError(f"cannot read auth.json: {path}") from exc
    return fd


def read_auth_json_file(path: Path) -> tuple[str, os.stat_result]:
    path = _require_auth_path(path)
    fd = _open_auth_json_fd(path)

    try:
        file_stat = os.fstat(fd)
        _validate_auth_json_stat(path, file_stat)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read(MAX_AUTH_JSON_BYTES + 1)
    except OSError as exc:
        raise DirectAuthError(f"cannot read auth.json: {path}") from exc
    finally:
        if fd >= 0:
            os.close(fd)

    if len(raw) > MAX_AUTH_JSON_BYTES:
        raise DirectAuthError(f"auth.json too large; max {MAX_AUTH_JSON_BYTES} bytes")
    try:
        return raw.decode("utf-8"), file_stat
    except UnicodeDecodeError as exc:
        raise DirectAuthError(f"invalid auth.json: {path}") from exc


def validate_auth_json_file(path: Path):
    path = _require_auth_path(path)
    fd = _open_auth_json_fd(path)
    try:
        file_stat = os.fstat(fd)
    except OSError as exc:
        raise DirectAuthError(f"cannot read auth.json: {path}") from exc
    finally:
        os.close(fd)
    _validate_auth_json_stat(path, file_stat)
    return file_stat


def _require_auth_path(path: object) -> Path:
    if type(path) is not _PATH_TYPE:
        raise DirectAuthError("auth.json path is invalid")
    return path


def _expanded_auth_path(path: object) -> Path:
    try:
        return _require_auth_path(path).expanduser()
    except RuntimeError as exc:
        raise DirectAuthError("auth.json path is invalid") from exc


def _validate_auth_json_stat(path: Path, file_stat: os.stat_result) -> None:
    if not stat.S_ISREG(file_stat.st_mode):
        raise DirectAuthError(f"auth.json is not a regular file: {path}")
    if file_stat.st_nlink != 1:
        raise DirectAuthError(f"auth.json must not be hard-linked: {path}")
    if file_stat.st_size > MAX_AUTH_JSON_BYTES:
        raise DirectAuthError(f"auth.json too large; max {MAX_AUTH_JSON_BYTES} bytes")
    if file_stat.st_mode & 0o077:
        raise DirectAuthError(f"auth.json permissions too broad; run chmod 600 {path}")


def _fetch_wham_usage(
    token: str,
    *,
    account_id: str | None,
    timeout_seconds: int | float,
) -> dict[str, Any]:
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "Cache-Control": "no-cache, no-store",
        "Pragma": "no-cache",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    request = Request(
        WHAM_USAGE_URL,
        headers={
            key: value
            for key, value in headers.items()
            if key not in {"Authorization", "ChatGPT-Account-Id"}
        },
    )
    # urllib copies normal headers to redirected requests. Keep credentials
    # unredirected so a provider-side redirect cannot send them elsewhere.
    request.add_unredirected_header("Authorization", headers["Authorization"])
    if account_id:
        request.add_unredirected_header("ChatGPT-Account-Id", account_id)
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            response_url = _response_final_url(response, request.full_url)
            if not _is_trusted_wham_response_url(response_url):
                raise DirectFetchError("direct response URL is untrusted")
            status = getattr(response, "status", None)
            if (
                status is None
                or type(status) is not int
                or status < 200
                or status >= 300
            ):
                raise DirectFetchError("direct response has invalid HTTP status")
            content_type = _response_content_type(response).lower()
            if content_type and "json" not in content_type:
                raise DirectFetchError("direct response is not JSON content")
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise DirectAuthError(f"direct auth failed: HTTP {exc.code}") from exc
        raise DirectFetchError(f"direct fetch failed: HTTP {exc.code}") from exc
    except URLError as exc:
        raise DirectFetchError("direct fetch failed: network error") from exc
    except OSError as exc:
        raise DirectFetchError("direct fetch failed: I/O error") from exc

    if type(body) is not bytes:
        raise DirectFetchError("direct response is not valid JSON")
    if len(body) > MAX_RESPONSE_BYTES:
        raise DirectFetchError("direct response too large")
    try:
        payload = loads_strict(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DirectFetchError("direct response is not valid JSON") from exc
    if type(payload) is not dict:
        raise DirectFetchError("direct response is not a JSON object")
    return payload


def _response_final_url(response: Any, fallback: str) -> str:
    try:
        geturl = getattr(response, "geturl", None)
        if callable(geturl):
            value = geturl()
            return value if type(value) is str else ""
        value = getattr(response, "url", fallback)
    except Exception:
        return ""
    return value if type(value) is str else ""


def _is_trusted_wham_response_url(value: str) -> bool:
    if type(value) is not str:
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except (TypeError, ValueError):
        return False
    hostname = (parts.hostname or "").lower()
    return (
        parts.scheme.lower() == "https"
        and hostname == "chatgpt.com"
        and parts.username is None
        and parts.password is None
        and port in (None, 443)
    )


def _fetch_stable_wham_usage(
    token: str,
    *,
    account_id: str | None,
    timeout_seconds: int | float,
    deadline: float | None = None,
) -> dict[str, Any]:
    effective_deadline = (
        _direct_deadline(timeout_seconds) if deadline is None else deadline
    )
    last_error: DirectFetchError | None = None
    for attempt in range(DIRECT_STABILITY_ATTEMPTS):
        try:
            payloads = []
            for _ in range(DIRECT_RESPONSE_SAMPLE_COUNT):
                payloads.append(
                    _fetch_wham_usage(
                        token,
                        account_id=account_id,
                        timeout_seconds=_remaining_direct_timeout(effective_deadline),
                    )
                )
            return _select_stable_wham_usage(payloads)
        except DirectFetchError as exc:
            last_error = exc
            if attempt + 1 >= DIRECT_STABILITY_ATTEMPTS:
                raise
            time.sleep(
                min(
                    DIRECT_STABILITY_RETRY_DELAY_SECONDS,
                    _remaining_direct_timeout(effective_deadline),
                )
            )
        except ValueError as exc:
            raise DirectFetchError(str(exc)) from exc
        except StopIteration:
            # Test doubles with only one sample batch must still exercise the
            # original rejection path instead of leaking an iterator error.
            if last_error is not None:
                raise last_error from None
            raise
    assert last_error is not None
    raise last_error


def _select_stable_wham_usage(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    if _has_conflicting_main_limit_flags(payloads):
        raise DirectFetchError("direct response main limit flags were inconsistent across samples")
    if _has_malformed_main_limit_structure(payloads):
        raise DirectFetchError("direct response main limits were malformed")
    if _has_malformed_spark_limit_structure(payloads):
        raise DirectFetchError("direct response Spark limits were malformed")
    groups: dict[tuple, list[tuple[int, dict[str, Any]]]] = {}
    for index, payload in enumerate(payloads):
        groups.setdefault(_usage_response_signature(payload), []).append((index, payload))
    value_groups = [
        group
        for group in groups.values()
        if _usage_response_completeness(group[0][1]) > 0
    ]
    candidate_groups = value_groups or list(groups.values())
    best_group = max(
        candidate_groups,
        key=lambda group: (
            _usage_response_completeness(group[0][1]),
            len(group),
            -group[0][0],
        ),
    )
    if _has_conflicting_partial_windows(best_group, groups, latest_payload=payloads[-1]):
        raise DirectFetchError("direct response limits were inconsistent across samples")
    if _has_conflicting_spark_limits(payloads):
        raise DirectFetchError("direct response Spark limits were inconsistent across samples")
    latest_index = len(payloads) - 1
    latest_is_in_best_group = any(index == latest_index for index, _ in best_group)
    latest_is_reset = _latest_response_is_relative_reset(
        payloads,
        best_group,
    ) or _latest_response_is_absolute_reset(payloads, best_group)
    if _has_reset_regression(payloads) and not latest_is_in_best_group:
        if latest_is_reset:
            return payloads[-1]
        raise DirectFetchError("direct response limits were inconsistent across samples")
    if latest_is_reset:
        return payloads[-1]
    if len(best_group) * 2 <= len(payloads):
        if _usage_response_progresses(payloads):
            return payloads[-1]
        raise DirectFetchError("direct response limits were inconsistent across samples")
    if _latest_response_progresses_beyond_group(payloads, best_group):
        return payloads[-1]
    # Keep ignored, dynamic top-level metadata (credits, reset counters, etc.)
    # fresh while preserving stable limit fields such as relative reset dates.
    selected = dict(best_group[0][1])
    latest = best_group[-1][1]
    for key in (
        "credits",
        "credit_balance",
        "creditBalance",
        "remaining_credits",
        "remainingCredits",
        "usage_resets",
        "resets",
    ):
        if key in latest and latest[key] is not None:
            selected[key] = latest[key]
    if all(
        key in latest for key in ("available", "known", "redeem_capability")
    ):
        for key in ("available", "known", "redeem_capability"):
            selected[key] = latest[key]
    return selected


def _has_conflicting_partial_windows(
    best_group: list[tuple[int, dict[str, Any]]],
    groups: dict[tuple, list[tuple[int, dict[str, Any]]]],
    *,
    latest_payload: dict[str, Any] | None = None,
) -> bool:
    """Reject a partial quorum that silently drops another valid window."""
    best_payload = best_group[0][1]
    best_identity = backend_identity_from_payload(best_payload)
    best_durations = _supported_window_durations(best_payload)
    if latest_payload is not None:
        latest_durations = _supported_window_durations(latest_payload)
        if (
            len(best_durations) >= 2
            and 0 < len(latest_durations) < len(best_durations)
            and backend_identity_from_payload(latest_payload) == best_identity
        ):
            return True
    if len(best_durations) >= 2:
        return False
    observed_durations = set(best_durations)
    for group in groups.values():
        if backend_identity_from_payload(group[0][1]) != best_identity:
            continue
        for _index, payload in group:
            observed_durations.update(_supported_window_durations(payload))
    return len(observed_durations) > len(best_durations)


def _has_conflicting_spark_limits(payloads: list[dict[str, Any]]) -> bool:
    signatures = [_spark_limit_signature(payload) for payload in payloads]
    return len(set(signatures)) > 1


def _has_conflicting_main_limit_flags(payloads: list[dict[str, Any]]) -> bool:
    signatures = [_main_limit_signature(payload) for payload in payloads]
    return len(set(signatures)) > 1


def _has_malformed_main_limit_structure(payloads: list[dict[str, Any]]) -> bool:
    return any(
        "rate_limit" in payload and type(payload["rate_limit"]) is not dict
        for payload in payloads
    )


def _has_malformed_spark_limit_structure(payloads: list[dict[str, Any]]) -> bool:
    return any(
        (additional := payload.get("additional_rate_limits")) is not None
        and type(additional) is not list
        for payload in payloads
    )


def _main_limit_signature(payload: dict[str, Any]) -> tuple:
    rate_limit = payload.get("rate_limit")
    if type(rate_limit) is not dict:
        return ("invalid-rate-limit",)
    return (
        _signature_flag(rate_limit.get("allowed")),
        _signature_flag(rate_limit.get("limit_reached")),
    )


def _spark_limit_signature(payload: dict[str, Any]) -> tuple | None:
    if "additional_rate_limits" not in payload:
        return ("missing",)
    additional = payload["additional_rate_limits"]
    if additional is None:
        return ("null",)
    if type(additional) is not list:
        return None
    if not additional:
        return ("empty",)
    for item in additional:
        if type(item) is not dict or not _is_spark_limit_response(
            item.get("limit_name"), item.get("metered_feature")
        ):
            continue
        rate_limit = item.get("rate_limit")
        if type(rate_limit) is not dict:
            return ("invalid",)
        return (
            _signature_flag(rate_limit.get("allowed")),
            _signature_flag(rate_limit.get("limit_reached")),
            tuple(
                _usage_window_signature(rate_limit.get(key))
                for key in ("primary_window", "secondary_window")
            ),
        )
    return ("present-no-spark",)


def _is_spark_limit_response(name: Any, metered_feature: Any) -> bool:
    normalized_name = _normalized_response_identifier(name)
    normalized_feature = _normalized_response_identifier(metered_feature)
    return (
        normalized_name == SPARK_MODEL.casefold()
        or normalized_feature == SPARK_METERED_FEATURE.casefold()
    )


def _normalized_response_identifier(value: Any) -> str:
    if type(value) is not str or not value:
        return ""
    if any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
        for char in value
    ):
        return ""
    return value.casefold()


def _signature_flag(value: Any) -> bool | tuple[str, str, str] | None:
    if value is None or isinstance(value, bool):
        return value
    try:
        rendered = str(value)
    except Exception:
        rendered = "<unprintable>"
    return ("invalid", type(value).__name__, rendered)


def _supported_window_durations(payload: dict[str, Any]) -> set[int]:
    rate_limit = payload.get("rate_limit")
    if type(rate_limit) is not dict:
        return set()
    durations: set[int] = set()
    for key in ("primary_window", "secondary_window"):
        window = rate_limit.get(key)
        if type(window) is not dict:
            continue
        duration = _signature_number(window.get("limit_window_seconds"))
        used_percent = _signature_number(window.get("used_percent"))
        if (
            duration is not None
            and duration.is_integer()
            and int(duration) in SUPPORTED_WINDOW_SECONDS
            and used_percent is not None
            and 0 <= used_percent <= 100
        ):
            durations.add(int(duration))
    return durations


def _usage_response_signature(payload: dict[str, Any]) -> tuple:
    rate_limit = payload.get("rate_limit")
    if type(rate_limit) is not dict:
        return (backend_identity_from_payload(payload), (None, None))
    return (
        backend_identity_from_payload(payload),
        tuple(
            _usage_window_signature(rate_limit.get(key))
            for key in ("primary_window", "secondary_window")
        ),
    )


def _usage_window_signature(value: Any) -> tuple | None:
    if type(value) is not dict:
        return None
    return (
        _signature_number(value.get("limit_window_seconds")),
        _signature_number(value.get("used_percent")),
        _signature_reset_identity(value),
        _signature_relative_reset_phase(value),
    )


def _signature_number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _signature_reset(value: Any) -> int | None:
    number = _signature_number(value)
    if number is None:
        return None
    return int(number // DIRECT_RESET_BUCKET_SECONDS)


def _usage_response_completeness(payload: dict[str, Any]) -> int:
    _identity, windows = _usage_response_signature(payload)
    return sum(
        value is not None
        and value[0] in SUPPORTED_WINDOW_SECONDS
        and value[1] is not None
        and 0 <= value[1] <= 100
        for value in windows
    )


def _usage_response_progresses(
    payloads: list[dict[str, Any]],
    *,
    max_step_percent: float | None = DIRECT_PROGRESSIVE_STEP_PERCENT,
) -> bool:
    signatures = [_usage_response_signature(payload) for payload in payloads]
    identities = {signature[0] for signature in signatures}
    if len(identities) != 1:
        return False
    observed_window = False
    for window_index in range(2):
        windows = [signature[1][window_index] for signature in signatures]
        if all(window is None for window in windows):
            continue
        if any(window is None or window[1] is None for window in windows):
            return False
        if not _progressive_window_identity_is_stable(windows):
            return False
        observed_window = True
        used_values = [window[1] for window in windows]
        for previous, current in pairwise(used_values):
            if current < previous:
                return False
            if max_step_percent is not None and current - previous > max_step_percent:
                return False
    return observed_window


def _latest_response_progresses_beyond_group(
    payloads: list[dict[str, Any]],
    best_group: list[tuple[int, dict[str, Any]]],
) -> bool:
    if not _usage_response_progresses(payloads, max_step_percent=None):
        return False
    latest = _usage_response_signature(payloads[-1])[1]
    stable = _usage_response_signature(best_group[0][1])[1]
    progressed = False
    for latest_window, stable_window in zip(latest, stable, strict=True):
        if latest_window is None and stable_window is None:
            continue
        if latest_window is None or stable_window is None:
            return False
        if latest_window[1] is None or stable_window[1] is None:
            return False
        if latest_window[1] < stable_window[1]:
            return False
        progressed = progressed or latest_window[1] > stable_window[1]
    return progressed


def _latest_response_is_relative_reset(
    payloads: list[dict[str, Any]],
    best_group: list[tuple[int, dict[str, Any]]],
) -> bool:
    if len(payloads) < 2 or not best_group:
        return False
    latest_index = len(payloads) - 1
    if any(index == latest_index for index, _ in best_group):
        return False
    previous_index, previous = max(best_group, key=lambda item: item[0])
    if previous_index >= latest_index:
        return False
    if backend_identity_from_payload(previous) != backend_identity_from_payload(payloads[-1]):
        return False

    reset_seen = False
    for window_key in ("primary_window", "secondary_window"):
        previous_window = _rate_limit_window(previous, window_key)
        current_window = _rate_limit_window(payloads[-1], window_key)
        if previous_window is None or current_window is None:
            if previous_window is None and current_window is None:
                continue
            # A reset transition must not turn a complete sample into a
            # partial one. Otherwise one fresh window can make us accept a
            # response that silently drops the other account limit.
            return False
        previous_used = _signature_number(previous_window.get("used_percent"))
        current_used = _signature_number(current_window.get("used_percent"))
        if previous_used is None or current_used is None:
            if previous_used is None and current_used is None:
                continue
            return False
        previous_duration = _signature_number(previous_window.get("limit_window_seconds"))
        current_duration = _signature_number(current_window.get("limit_window_seconds"))
        previous_identity = _signature_reset_identity(previous_window)
        current_identity = _signature_reset_identity(current_window)
        if current_used > previous_used:
            # The reset candidate is sampled immediately after the majority.
            # Permit only a small monotone change in the non-reset window and
            # require its window identity to remain unchanged.
            if (
                previous_duration is None
                or current_duration is None
                or previous_duration != current_duration
                or previous_identity != current_identity
                or current_used - previous_used > DIRECT_PROGRESSIVE_STEP_PERCENT
            ):
                return False
            continue
        usage_decreased = current_used < previous_used
        previous_after = _signature_number(previous_window.get("reset_after_seconds"))
        current_after = _signature_number(current_window.get("reset_after_seconds"))
        if not usage_decreased:
            if (
                previous_duration is None
                or current_duration is None
                or previous_duration != current_duration
                or previous_after is None
                or current_after is None
                or current_after <= previous_after
                or current_after < current_duration - DIRECT_RESET_TRANSITION_MARGIN_SECONDS
            ):
                continue
            reset_seen = True
            continue
        if (
            previous_duration is None
            or current_duration is None
            or previous_duration != current_duration
            or previous_after is None
            or current_after is None
            or current_after <= previous_after
            or current_after < current_duration - DIRECT_RESET_TRANSITION_MARGIN_SECONDS
        ):
            return False
        reset_seen = True
    return reset_seen


def _latest_response_is_absolute_reset(
    payloads: list[dict[str, Any]],
    best_group: list[tuple[int, dict[str, Any]]],
) -> bool:
    """Accept a reset identified by a forward absolute reset timestamp."""
    if len(payloads) < 2 or not best_group:
        return False
    latest_index = len(payloads) - 1
    if any(index == latest_index for index, _ in best_group):
        return False
    previous_index, previous = max(best_group, key=lambda item: item[0])
    if previous_index >= latest_index:
        return False
    if backend_identity_from_payload(previous) != backend_identity_from_payload(payloads[-1]):
        return False

    reset_seen = False
    for window_key in ("primary_window", "secondary_window"):
        previous_window = _rate_limit_window(previous, window_key)
        current_window = _rate_limit_window(payloads[-1], window_key)
        if previous_window is None or current_window is None:
            if previous_window is None and current_window is None:
                continue
            return False
        previous_used = _signature_number(previous_window.get("used_percent"))
        current_used = _signature_number(current_window.get("used_percent"))
        if previous_used is None or current_used is None:
            if previous_used is None and current_used is None:
                continue
            return False
        previous_duration = _signature_number(previous_window.get("limit_window_seconds"))
        current_duration = _signature_number(current_window.get("limit_window_seconds"))
        if (
            previous_duration is None
            or current_duration is None
            or previous_duration != current_duration
        ):
            return False
        previous_reset = _signature_reset(previous_window.get("reset_at"))
        current_reset = _signature_reset(current_window.get("reset_at"))
        if previous_reset is None or current_reset is None:
            # Without an absolute identity this counterpart cannot prove that
            # a lower value belongs to the same reset transition.
            if current_used < previous_used:
                return False
            if current_used - previous_used > DIRECT_PROGRESSIVE_STEP_PERCENT:
                return False
            continue
        if current_reset < previous_reset:
            return False
        if current_reset > previous_reset:
            if current_used > previous_used:
                return False
            reset_seen = True
            continue
        if current_used < previous_used:
            return False
        if current_used - previous_used > DIRECT_PROGRESSIVE_STEP_PERCENT:
            return False
    return reset_seen


def _rate_limit_window(payload: dict[str, Any], key: str) -> dict[str, Any] | None:
    rate_limit = payload.get("rate_limit")
    if type(rate_limit) is not dict:
        return None
    window = rate_limit.get(key)
    return window if type(window) is dict else None


def _progressive_window_identity_is_stable(windows: list[tuple]) -> bool:
    durations = {window[0] for window in windows}
    identities = {window[2] for window in windows}
    return len(durations) == 1 and len(identities) == 1 and None not in identities


def _has_reset_regression(payloads: list[dict[str, Any]]) -> bool:
    signatures = [_usage_response_signature(payload) for payload in payloads]
    for window_index in range(2):
        windows = [signature[1][window_index] for signature in signatures]
        for previous, current in pairwise(windows):
            if previous is None or current is None:
                continue
            previous_identity = previous[2]
            current_identity = current[2]
            if (
                previous_identity is not None
                and current_identity is not None
                and previous_identity[0] == current_identity[0]
                and current_identity[1] < previous_identity[1]
            ):
                return True
            if (
                previous[0] is not None
                and current[0] is not None
                and previous[0] == current[0]
                and previous[1] is not None
                and current[1] is not None
                and current[1] < previous[1]
            ):
                # A fixed reset_at can survive the bucket transition. A lower
                # usage value is still a reset signal and must not lose to an
                # older majority when it is the last sample.
                return True
            if (
                len(previous) > 3
                and len(current) > 3
                and previous[3] != current[3]
                and current[3] == "fresh"
            ):
                # A reset can preserve used_percent (for example 0 -> 0).
                # The countdown jumping back to a fresh full window is then
                # the only observable transition.
                return True
    return False


def _signature_reset_identity(value: dict[str, Any]) -> tuple[str, int] | None:
    duration = _signature_number(value.get("limit_window_seconds"))
    reset_after = _signature_number(value.get("reset_after_seconds"))
    if duration is not None and reset_after is not None and reset_after >= 0:
        # Relative countdowns move on every poll, both before and after usage.
        # The fixed window duration identifies the window; usage regressions
        # remain guarded separately by _has_reset_regression.
        return ("after", int(duration // DIRECT_RESET_BUCKET_SECONDS))
    reset_at = _signature_reset(value.get("reset_at"))
    return None if reset_at is None else ("at", reset_at)


def _signature_relative_reset_phase(value: dict[str, Any]) -> str | None:
    duration = _signature_number(value.get("limit_window_seconds"))
    reset_after = _signature_number(value.get("reset_after_seconds"))
    if duration is None or reset_after is None or duration <= 0 or reset_after < 0:
        return None
    if reset_after <= DIRECT_RESET_TRANSITION_MARGIN_SECONDS:
        return "near-reset"
    if reset_after >= duration - DIRECT_RESET_TRANSITION_MARGIN_SECONDS:
        return "fresh"
    return None


def _response_content_type(response: Any) -> str:
    try:
        headers = getattr(response, "headers", None)
        if headers is not None:
            get_header = getattr(headers, "get", None)
            if callable(get_header):
                try:
                    value = get_header("content-type") or get_header("Content-Type")
                except (AttributeError, TypeError, ValueError):
                    value = None
                if value:
                    return str(value)
        getheader = getattr(response, "getheader", None)
        if callable(getheader):
            return str(getheader("content-type") or "")
    except Exception:
        return ""
    return ""


def _redact_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        port = parts.port
    except (TypeError, ValueError):
        return ""
    hostname = parts.hostname
    if not hostname:
        return ""
    if ":" in hostname:
        hostname = f"[{hostname}]"
    netloc = hostname if port is None else f"{hostname}:{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _parse_iso_datetime(value: Any) -> datetime | None:
    if type(value) is not str or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _credit_window(payload: dict[str, Any], captured_at: datetime) -> LimitWindow | None:
    """Extract an explicitly reported credit balance, if the backend exposes one.

    Credits are intentionally not inferred from token limits.  Only known,
    explicit top-level fields are accepted so a missing credit API cannot
    produce a fabricated balance in the applet.
    """
    invalid = LimitWindow(name="credits", source="invalid:credits")
    sources: list[dict[str, Any]] = [payload]
    for key in ("rateLimits", "rate_limits"):
        nested = payload.get(key)
        if type(nested) is dict:
            sources.append(nested)
    by_id = payload.get("rateLimitsByLimitId")
    if type(by_id) is dict:
        for index, nested in enumerate(by_id.values()):
            if index >= MAX_CREDIT_SOURCE_CONTAINERS:
                return invalid
            if type(nested) is dict:
                sources.append(nested)

    candidates: list[Any] = []
    for source in sources:
        for key in (
            "credits",
            "credit_balance",
            "creditBalance",
            "remaining_credits",
            "remainingCredits",
        ):
            if key in source:
                if len(candidates) >= MAX_CREDIT_CANDIDATES:
                    return invalid
                candidates.append(source[key])
        account = source.get("account")
        if type(account) is dict and "credits" in account:
            if len(candidates) >= MAX_CREDIT_CANDIDATES:
                return invalid
            candidates.append(account["credits"])
    if not candidates:
        return None

    def parse_candidate(candidate: Any) -> tuple[LimitWindow, float | None]:
        if isinstance(candidate, bool):
            raise ValueError("credit value is invalid")
        if type(candidate) in (int, float, str):
            try:
                numeric = float(candidate)
            except (OverflowError, TypeError, ValueError):
                raise ValueError("credit value is invalid") from None
            if not math.isfinite(numeric) or numeric < 0:
                raise ValueError("credit value is invalid")
            return LimitWindow(name="credits", remaining=numeric), None
        if type(candidate) is not dict:
            raise ValueError("credit value is invalid")

        def number(
            *keys: str,
            allow_zero: bool = True,
            maximum: float | None = None,
        ) -> float | None:
            values: list[float] = []
            for key in keys:
                if key not in candidate:
                    continue
                value = candidate[key]
                if type(value) not in (int, float, str):
                    raise ValueError("credit value is invalid")
                try:
                    numeric = float(cast(int | float | str, value))
                except (OverflowError, TypeError, ValueError):
                    raise ValueError("credit value is invalid") from None
                if (
                    not math.isfinite(numeric)
                    or numeric < 0
                    or (not allow_zero and numeric == 0)
                    or (maximum is not None and numeric > maximum)
                ):
                    raise ValueError("credit value is invalid")
                values.append(numeric)
            if not values:
                return None
            if any(not credit_values_match(value, values[0]) for value in values[1:]):
                raise ValueError("credit aliases conflict")
            return values[0]

        def reset() -> datetime | None:
            values: list[datetime] = []
            for key in ("reset_at", "resetAt"):
                if key not in candidate:
                    continue
                raw_value = candidate[key]
                if (
                    type(raw_value) is not str
                    or not raw_value
                    or len(raw_value) > 64
                    or raw_value != raw_value.strip()
                    or "T" not in raw_value
                ):
                    raise ValueError("credit reset is invalid")
                parsed = _parse_iso_datetime(raw_value)
                if (
                    parsed is None
                    or parsed.tzinfo is None
                    or parsed.utcoffset() is None
                ):
                    raise ValueError("credit reset is invalid")
                values.append(parsed.astimezone(UTC))
            if not values:
                return None
            if any(value != values[0] for value in values[1:]):
                raise ValueError("credit reset aliases conflict")
            return values[0]

        window = LimitWindow(
            name="credits",
            duration_seconds=None,
            used=number("used", "consumed"),
            limit=number("limit", "total", "maximum", allow_zero=False),
            remaining=number(
                "remaining",
                "available",
                "balance",
                "credit_balance",
            ),
            percent=number(
                "percent",
                "remaining_percent",
                "remainingPercentage",
                maximum=100.0,
            ),
            reset_at=reset(),
            source="json:credits",
        )
        return window, credit_window_remaining_percent(window)

    try:
        parsed = tuple(parse_candidate(candidate) for candidate in candidates)
        projections = tuple(projection for _, projection in parsed)
        if any(
            (projection is None) != (projections[0] is None)
            for projection in projections[1:]
        ):
            raise ValueError("credit representations conflict")
        if projections[0] is not None and any(
            not credit_values_match(projection, projections[0])
            for projection in projections[1:]
        ):
            raise ValueError("credit projections conflict")

        merged: dict[str, float | None] = {}
        for field_name in ("used", "limit", "remaining", "percent"):
            values = tuple(
                value
                for window, _ in parsed
                if (value := getattr(window, field_name)) is not None
            )
            if any(not credit_values_match(value, values[0]) for value in values[1:]):
                raise ValueError("credit fields conflict")
            merged[field_name] = values[0] if values else None
        resets = tuple(
            window.reset_at for window, _ in parsed if window.reset_at is not None
        )
        if any(reset != resets[0] for reset in resets[1:]):
            raise ValueError("credit resets conflict")
        window = LimitWindow(
            name="credits",
            duration_seconds=None,
            used=merged["used"],
            limit=merged["limit"],
            remaining=merged["remaining"],
            percent=merged["percent"],
            reset_at=resets[0] if resets else None,
            source="json:credits",
        )
        credit_window_remaining_percent(window)
    except (AttributeError, OverflowError, TypeError, ValueError):
        return invalid
    return window


def _jwt_expiry(token: Any) -> datetime | None:
    claims = _jwt_claims(token)
    if type(claims) is not dict:
        return None
    exp = claims.get("exp")
    if type(exp) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(
            float(cast(int | float, exp)), tz=UTC
        ).astimezone(LOCAL_TZ)
    except (OverflowError, OSError, ValueError):
        return None


def _current_jwt_claims(token: Any) -> dict[str, Any] | None:
    claims = _jwt_claims(token)
    if type(claims) is not dict:
        return None
    if "exp" not in claims:
        return claims
    expiry = claims.get("exp")
    if type(expiry) not in (int, float):
        return None
    try:
        if not math.isfinite(float(cast(int | float, expiry))):
            return None
    except (OverflowError, TypeError, ValueError):
        return None
    return None if float(cast(int | float, expiry)) <= time.time() else claims


def _jwt_claims(token: Any) -> dict[str, Any] | None:
    if type(token) is not str:
        return None
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    if re.fullmatch(r"[A-Za-z0-9_-]+", parts[1]) is None:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload.encode("ascii"))
        claims = loads_strict(decoded)
    except (ValueError, OSError, UnicodeError):
        return None
    return claims if type(claims) is dict else None


def _is_access_token_expired(expiry: datetime | None, *, now: datetime) -> bool:
    if expiry is None:
        return False
    if type(expiry) is not datetime or type(now) is not datetime:
        return True
    return expiry <= now


def _expired_auth_error(account_id: str, expiry: datetime | None) -> str:
    safe_account_id = account_id if type(account_id) is str else "<unknown>"
    if expiry is None or type(expiry) is not datetime:
        return (
            "auth.json access_token expired; run `codex-usage reactivate "
            f"{safe_account_id}`"
        )
    return (
        "auth.json access_token expired at "
        f"{expiry.astimezone(LOCAL_TZ).strftime('%d.%m.%Y %H:%M')}; "
        f"run `codex-usage reactivate {safe_account_id}`"
    )


def _has_usage_values(
    five_hour: LimitWindow | None,
    weekly: LimitWindow | None,
) -> bool:
    if type(five_hour) is not LimitWindow or type(weekly) is not LimitWindow:
        return False
    return bool(
        five_hour.has_usage_value
        and weekly.has_usage_value
    )
