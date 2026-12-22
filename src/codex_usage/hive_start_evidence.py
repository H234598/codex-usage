"""Prepare model evidence once for an explicitly requested GPT1/Sol start."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from .account_lock import account_lock
from .app_server import HIVE_SOL_PROBE_MODELS, is_bound_hive_sol_probe
from .config import AppConfig, default_state_dir, resolve_account
from .direct import DirectAuthError, auth_identity_for_account
from .integration_snapshot import _main_pool_denied
from .models import MODEL_CAPABILITY_LIFETIMES, Account, AccountUsage
from .private_io import ensure_private_directory, write_private_text
from .scheduler import fetch_all
from .source_lock import source_lock
from .state import (
    _can_carry_model_observations,
    _optional_datetime,
    load_current_usage,
    load_state_generation,
)

_REQUEST_ID = re.compile(r"(?:[a-f0-9]{32}|[a-f0-9]{64})")
_ACCOUNT = "GPT1"
_LEGACY_MODEL = "gpt-6-sol"
_RUNNER = "codex_cli"
_QUOTA_AGE = timedelta(minutes=15)


def _eligible_usage(
    account: Account, now: datetime, *, source_lock_held: bool = False
) -> AccountUsage | None:
    usage = load_current_usage(account.id)
    if (
        account.id != _ACCOUNT
        or account.backend != "app-server"
        or usage is None
        or not _can_carry_model_observations(usage)
        or usage.state_generation
        != load_state_generation(account.id, source_lock_held=source_lock_held)
        or not now - _QUOTA_AGE < usage.captured_at <= now
        or _main_pool_denied(usage)
        or usage.weekly is None
    ):
        return None
    quota = usage.weekly
    remaining = quota.remaining_percent
    if (
        remaining is None
        or remaining <= 0
        or quota.reset_at is None
        or not now < quota.reset_at <= usage.captured_at + timedelta(days=7)
    ):
        return None
    try:
        user_id, account_id = auth_identity_for_account(account)
    except DirectAuthError:
        return None
    if (
        not account_id
        or account_id != usage.backend_account_id
        or (user_id and usage.backend_user_id and user_id != usage.backend_user_id)
    ):
        return None
    return usage


def _has_live_proof(usage: AccountUsage | None, now: datetime, model_id: str) -> bool:
    if usage is None:
        return False
    for entry in usage.model_capability_observations:
        if (
            entry["account_id"] != _ACCOUNT
            or entry["model_id"] != model_id
            or entry["runner_id"] != _RUNNER
            or not all(
                entry[flag] is True
                for flag in (
                    "catalog_visible", "meter_visible", "runner_invocable", "supported_in_api"
                )
            )
        ):
            continue
        observed = _optional_datetime(entry["catalog_observed_at"])
        expires = _optional_datetime(entry["catalog_fresh_until"])
        if (
            observed is not None
            and expires is not None
            and observed <= now < expires
            and expires - observed in MODEL_CAPABILITY_LIFETIMES
        ):
            return True
    return False


def _matches_backend_account(usage: AccountUsage, approved_sha256: str | None) -> bool:
    return approved_sha256 is None or (
        usage.backend_account_id is not None
        and sha256(usage.backend_account_id.encode()).hexdigest() == approved_sha256
    )


def _validate_start_request(
    request_id: str,
    model_id: str,
    backend_account_sha256: str | None,
) -> None:
    if type(request_id) is not str or not _REQUEST_ID.fullmatch(request_id):
        raise ValueError("Ungültige Hive-Startanforderung.")
    if model_id not in HIVE_SOL_PROBE_MODELS and not is_bound_hive_sol_probe(
        model_id, _ACCOUNT, backend_account_sha256,
    ):
        raise ValueError("Ungültiges Sol-Modell für den Hive-Start.")
    if backend_account_sha256 is not None and (
        type(backend_account_sha256) is not str
        or re.fullmatch(r"[a-f0-9]{64}", backend_account_sha256) is None
    ):
        raise ValueError("Ungültige Kontobindung für den Hive-Start.")


def prepare_hive_start_evidence(
    config: AppConfig,
    request_id: str,
    *,
    model_id: str | None = None,
    backend_account_sha256: str | None = None,
    verify_only: bool = False,
) -> str:
    """Verify a saved proof or claim at most one probe for a start request."""
    if model_id is None:
        model_id = _LEGACY_MODEL
    _validate_start_request(request_id, model_id, backend_account_sha256)
    account = resolve_account(config, _ACCOUNT)
    access = (
        source_lock(default_state_dir(), create_lock=False)
        if verify_only
        else account_lock("__hive_gpt1_sol_start_evidence__")
    )
    with access:
        now = datetime.now(UTC)
        usage = _eligible_usage(account, now, source_lock_held=verify_only)
        if usage is None:
            return "quota_unavailable"
        if not _matches_backend_account(usage, backend_account_sha256):
            return "account_mismatch"
        reusable = _has_live_proof(usage, now, model_id)
        if verify_only:
            return "reused" if reusable else "proof_unavailable"
        directory = default_state_dir() / "hive-start-evidence"
        marker = directory / request_id
        ensure_private_directory(directory, label="Hive start evidence directory")
        try:
            marker.lstat()
        except FileNotFoundError:
            write_private_text(
                marker, "claimed\n", label="Hive start evidence request", replace_existing=False
            )
        else:
            return "reused" if reusable else "already_attempted"
        if reusable:
            return "reused"
        fetch_all(
            config,
            (account,),
            hive_model_probe=model_id,
            save_snapshots=True,
            **(
                {"hive_probe_account_sha256": backend_account_sha256}
                if backend_account_sha256 is not None else {}
            ),
        )
        refreshed_at = datetime.now(UTC)
        refreshed = _eligible_usage(account, refreshed_at)
        if refreshed is not None and not _matches_backend_account(
            refreshed, backend_account_sha256,
        ):
            return "account_mismatch"
        return "observed" if _has_live_proof(refreshed, refreshed_at, model_id) else "unattested"
