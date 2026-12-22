from __future__ import annotations

import json
import math
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import codex_usage.state as state_module
from codex_usage.account_lock import account_lock
from codex_usage.config import default_state_dir
from codex_usage.models import AccountStatus, AccountUsage, LimitWindow, UsagePool
from codex_usage.source_lock import source_lock
from codex_usage.state import (
    _allow_missing_window_restore,
    _authoritative_empty_limits,
    _backend_capture_priority,
    _cached_window_expired,
    _is_inferred_inactive_five_hour,
    _localize_datetime,
    _remove_state_transaction_dir,
    _saved_datetime,
    _snapshot_datetime,
    _snapshot_text,
    _window_duration_matches,
    _window_duration_seconds,
    _window_matches_expected_kind,
    backend_identity_matches,
    backend_provenance_matches,
    backend_provenance_matches_configured,
    expire_reset_windows,
    load_current_usage,
    load_state_generation,
    load_usage_snapshot,
    merge_current_with_last_success,
    remove_account_state,
    save_current_usage,
    save_usage_snapshot,
    usage_from_dict,
)
from codex_usage.usage_resets import UsageResetState


def _write_trusted_snapshot(path, payload):
    payload.setdefault("backend_configured", "direct")
    payload.setdefault("backend_used", "direct")
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)


def _save_current_after_source_lock_in_process(
    data_home: str,
    source_held: object,
    remover_account_held: object,
    results: object,
) -> None:
    """Run the real Current writer while it owns Source before Account."""
    os.environ["XDG_DATA_HOME"] = data_home
    from codex_usage import state
    from codex_usage.account_lock import account_lock
    from codex_usage.models import AccountUsage

    @contextmanager
    def account_after_source(account_id: str):
        source_held.set()
        remover_account_held.wait(0.5)
        with account_lock(account_id, timeout_seconds=2):
            yield

    state.account_state_lock = account_after_source
    try:
        path = state.save_current_usage(
            AccountUsage(
                account_id="interleaving",
                label="Interleaving",
                captured_at=datetime(2026, 9, 21, tzinfo=UTC),
                backend_configured="direct",
                backend_used="direct",
            )
        )
        results.put(("writer", "ok", path.read_bytes()))
    except BaseException as exc:
        results.put(("writer", "error", type(exc).__name__, str(exc)))


def _remove_account_state_in_process(
    data_home: str,
    remover_account_held: object,
    results: object,
) -> None:
    """Run the real remover with a bounded real Source lock for this test."""
    os.environ["XDG_DATA_HOME"] = data_home
    from codex_usage import state
    from codex_usage.source_lock import source_lock

    @contextmanager
    def bounded_source_lock(root: Path, *, create_root: bool = False):
        with source_lock(root, timeout_seconds=1, create_root=create_root) as binding:
            yield binding

    original_account_state_lock = state.account_state_lock

    @contextmanager
    def observe_account_lock(account_id: str):
        with original_account_state_lock(account_id):
            remover_account_held.set()
            yield

    state.source_lock = bounded_source_lock
    state.account_state_lock = observe_account_lock
    try:
        state.remove_account_state("interleaving")
        results.put(("remover", "ok"))
    except BaseException as exc:
        results.put(("remover", "error", type(exc).__name__, str(exc)))


def test_naive_state_times_use_dst_aware_local_zone(monkeypatch):
    berlin = ZoneInfo("Europe/Berlin")
    monkeypatch.setattr("codex_usage.state.LOCAL_TZ", berlin)
    expected = datetime(2026, 10, 26, 0, 15, tzinfo=berlin)

    assert _snapshot_datetime("2026-10-26T00:15:00") == expected
    assert _localize_datetime(datetime(2026, 10, 26, 0, 15)) == expected


class _RaisingTimezone(tzinfo):
    def utcoffset(self, _value):
        raise RuntimeError("synthetic timezone marker")


class _RaisingAstimezone(datetime):
    def astimezone(self, _tz=None):
        raise RuntimeError("synthetic astimezone marker")


class _RaisingComparison(datetime):
    def __le__(self, _other):
        raise RuntimeError("synthetic comparison marker")


class _BrokenInt(int):
    def __lt__(self, _other):
        raise RuntimeError("synthetic integer comparison marker")

    def __le__(self, _other):
        raise RuntimeError("synthetic integer comparison marker")

    def __gt__(self, _other):
        raise RuntimeError("synthetic integer comparison marker")

    def __float__(self):
        raise RuntimeError("synthetic integer conversion marker")


class _BrokenFloat(float):
    def __float__(self):
        raise RuntimeError("synthetic float conversion marker")


def test_state_numeric_helpers_reject_subclasses_before_operations(tmp_path, monkeypatch):
    broken_int = _BrokenInt(18_000)
    broken_float = _BrokenFloat(50.0)

    assert state_module._window_duration_seconds(
        LimitWindow(name="5h", duration_seconds=broken_int)
    ) is None
    assert state_module._snapshot_window_duration(broken_int) is None
    assert state_module._optional_state_generation(broken_int) is None
    assert state_module._snapshot_number_is_invalid({"value": broken_float}, "value") is True
    assert state_module._optional_float(broken_float) is None

    path = tmp_path / "generation.json"
    path.write_text("{}\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setattr(
        state_module,
        "loads_strict",
        lambda _text: {"account": "account", "generation": broken_int},
    )
    with pytest.raises(ValueError, match="invalid state generation"):
        state_module._read_state_generation(path, "account")


def test_credit_alias_domain_violation_survives_state_as_sanitized_sentinel(tmp_path):
    from codex_usage.direct import _credit_window

    captured = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
    credits = _credit_window(
        {
            "credits": {
                "remaining": 0.0,
                "available": -math.ulp(0.0),
            }
        },
        captured,
    )
    assert credits == LimitWindow(name="credits", source="invalid:credits")
    current_dir = tmp_path / "current"
    save_current_usage(
        AccountUsage(
            account_id="alias-boundary",
            label="Alias boundary",
            captured_at=captured,
            five_hour=LimitWindow(name="5h", remaining=83.0),
            weekly=LimitWindow(name="weekly", remaining=58.0),
            credits=credits,
            backend_configured="app-server",
            backend_used="app-server",
        ),
        current_dir,
    )

    loaded = load_current_usage("alias-boundary", current_dir)

    assert loaded is not None
    assert loaded.credits == LimitWindow(name="credits", source="invalid:credits")


def test_credit_reset_alias_conflict_survives_state_as_sanitized_sentinel(tmp_path):
    from codex_usage.direct import _credit_window

    captured = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
    credits = _credit_window(
        {
            "credits": {
                "percent": 80,
                "reset_at": "2026-09-01T00:00:00Z",
                "resetAt": "2026-10-01T00:00:00Z",
            }
        },
        captured,
    )
    assert credits == LimitWindow(name="credits", source="invalid:credits")
    current_dir = tmp_path / "current"
    save_current_usage(
        AccountUsage(
            account_id="reset-conflict",
            label="Reset conflict",
            captured_at=captured,
            five_hour=LimitWindow(name="5h", remaining=83.0),
            weekly=LimitWindow(name="weekly", remaining=58.0),
            credits=credits,
            backend_configured="app-server",
            backend_used="app-server",
        ),
        current_dir,
    )

    loaded = load_current_usage("reset-conflict", current_dir)

    assert loaded is not None
    assert loaded.credits == LimitWindow(name="credits", source="invalid:credits")


def test_equal_offset_credit_reset_aliases_roundtrip_through_state(tmp_path):
    from codex_usage.direct import _credit_window

    captured = datetime(2026, 8, 26, 12, 0, tzinfo=UTC)
    credits = _credit_window(
        {
            "credits": {
                "percent": 80,
                "reset_at": "2026-09-01T00:00:00Z",
                "resetAt": "2026-09-01T02:00:00+02:00",
            }
        },
        captured,
    )
    assert credits == LimitWindow(
        name="credits",
        percent=80,
        reset_at=datetime(2026, 9, 1, tzinfo=UTC),
        source="json:credits",
    )
    current_dir = tmp_path / "current"
    save_current_usage(
        AccountUsage(
            account_id="equal-offset-reset",
            label="Equal offset reset",
            captured_at=captured,
            five_hour=LimitWindow(name="5h", remaining=83.0),
            weekly=LimitWindow(name="weekly", remaining=58.0),
            credits=credits,
            backend_configured="app-server",
            backend_used="app-server",
        ),
        current_dir,
    )

    loaded = load_current_usage("equal-offset-reset", current_dir)

    assert loaded is not None
    assert loaded.credits == credits


def test_state_times_with_failing_timezone_callback_use_local_zone(monkeypatch):
    berlin = ZoneInfo("Europe/Berlin")
    monkeypatch.setattr("codex_usage.state.LOCAL_TZ", berlin)
    value = datetime(2026, 10, 26, 0, 15, tzinfo=_RaisingTimezone())

    assert _localize_datetime(value) == datetime(2026, 10, 26, 0, 15, tzinfo=berlin)


def test_saved_state_time_with_failing_timezone_callback_uses_local_zone(monkeypatch):
    berlin = ZoneInfo("Europe/Berlin")
    monkeypatch.setattr("codex_usage.state.LOCAL_TZ", berlin)
    value = datetime(2026, 10, 26, 0, 15, tzinfo=_RaisingTimezone())

    assert _saved_datetime(value) == datetime(2026, 10, 26, 0, 15, tzinfo=berlin)


def test_expire_reset_windows_fails_closed_for_astimezone_callback_failure():
    captured = datetime(2026, 8, 16, 10, 0, tzinfo=UTC)
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured,
        five_hour=LimitWindow(
            name="5h",
            remaining=90,
            reset_at=_RaisingAstimezone(2026, 8, 16, 11, tzinfo=UTC),
        ),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=datetime(2026, 8, 16, 10, 30, tzinfo=UTC),
    )

    assert expired.five_hour is None
    assert expired.status == AccountStatus.PARTIAL


def test_expire_reset_windows_fails_closed_for_values_capture_comparison_failure():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 8, 16, 10, 0, tzinfo=UTC),
        values_captured_at=_RaisingComparison(2026, 8, 16, 9, tzinfo=UTC),
        weekly=LimitWindow(name="weekly", remaining=90),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=datetime(2026, 8, 16, 10, 30, tzinfo=UTC),
    )

    assert expired.weekly is not None


def test_snapshot_text_normalizes_and_bounds_whitespace():
    assert _snapshot_text("\n  alpha\t beta  ", limit=10) == "alpha beta"
    assert _snapshot_text("alpha\n beta gamma", limit=11) == "alpha be..."


@pytest.mark.parametrize("account_id", [None, [], {}])
def test_load_current_usage_rejects_non_string_account_id(tmp_path, account_id):
    assert load_current_usage(account_id, tmp_path) is None


def test_state_entrypoints_reject_reserved_global_account_id(tmp_path):
    usage = AccountUsage(
        account_id="__all_accounts__",
        label="reserved",
        captured_at=datetime.now(UTC),
    )
    with pytest.raises(ValueError, match="account id"):
        load_state_generation("__all_accounts__", tmp_path)
    assert load_usage_snapshot("__all_accounts__", tmp_path) is None
    assert load_current_usage("__all_accounts__", tmp_path) is None
    for helper in (save_usage_snapshot, save_current_usage):
        with pytest.raises(ValueError, match="account id"):
            helper(usage, tmp_path)


@pytest.mark.parametrize("directory", [[], "invalid", 1, False, object()])
def test_state_entrypoints_reject_non_path_directory(directory):
    for helper, args in (
        (load_state_generation, ("account", directory)),
        (load_usage_snapshot, ("account", directory)),
        (load_current_usage, ("account", directory)),
    ):
        with pytest.raises(ValueError, match="state directory is invalid"):
            helper(*args)  # type: ignore[arg-type]

    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
    )
    for helper in (save_usage_snapshot, save_current_usage):
        with pytest.raises(ValueError, match="state directory is invalid"):
            helper(usage, directory)  # type: ignore[arg-type]


def test_state_entrypoints_reject_path_subclass_hooks(tmp_path):
    path_type = type(Path())

    class BrokenPath(path_type):
        def __truediv__(self, _other):
            raise RuntimeError("path hook executed")

    directory = BrokenPath(str(tmp_path))
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
    )
    for helper, args in (
        (load_state_generation, ("account", directory)),
        (load_usage_snapshot, ("account", directory)),
        (load_current_usage, ("account", directory)),
    ):
        with pytest.raises(ValueError, match="state directory is invalid"):
            helper(*args)
    for helper in (save_usage_snapshot, save_current_usage):
        with pytest.raises(ValueError, match="state directory is invalid"):
            helper(usage, directory)


def test_state_entrypoints_reject_account_id_subclass_hooks(tmp_path):
    class BrokenString(str):
        def __hash__(self):
            raise RuntimeError("account id hook executed")

    account_id = BrokenString("account")
    usage = AccountUsage(
        account_id=account_id,
        label="Account",
        captured_at=datetime.now(UTC),
    )
    with pytest.raises(ValueError, match="account id"):
        load_state_generation(account_id, tmp_path)
    assert load_usage_snapshot(account_id, tmp_path) is None
    assert load_current_usage(account_id, tmp_path) is None
    for helper in (save_usage_snapshot, save_current_usage):
        with pytest.raises(ValueError, match="account id"):
            helper(usage, tmp_path)


@pytest.mark.parametrize("usage", [None, [], 1, object()])
def test_state_usage_predicates_fail_closed_for_non_usage(usage):
    complete = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="direct",
    )
    assert backend_provenance_matches_configured(usage, "direct") is False  # type: ignore[arg-type]
    assert backend_provenance_matches(usage, complete) is False  # type: ignore[arg-type]
    assert backend_identity_matches(usage, complete) is False  # type: ignore[arg-type]


@pytest.mark.parametrize("current", [None, [], 1, object()])
def test_state_merge_rejects_non_usage_current(current):
    with pytest.raises(ValueError, match="current usage is invalid"):
        merge_current_with_last_success(current, None)  # type: ignore[arg-type]


@pytest.mark.parametrize("last_success", [[], 1, object()])
def test_state_merge_rejects_non_usage_last_success(last_success):
    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
    )
    with pytest.raises(ValueError, match="last success usage is invalid"):
        merge_current_with_last_success(current, last_success)  # type: ignore[arg-type]


def test_usage_state_round_trips_dynamic_main_and_spark_pools():
    captured_at = datetime(2026, 7, 16, 4, 0, tzinfo=UTC)
    weekly = LimitWindow(
        name="weekly",
        remaining=80,
        percent=80,
        duration_seconds=604800,
        source="app-server",
    )
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured_at,
        weekly=weekly,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(weekly,),
            availability_sources=("usage",),
        ),
        models=(
            UsagePool(
                key="gpt-5.3-codex-spark",
                display_name="GPT-5.3-Codex-Spark",
                available=True,
                metered_feature="codex_bengalfox",
                availability_sources=("model_catalog",),
            ),
        ),
        usage_resets=UsageResetState(2, True, True),
    )

    loaded = usage_from_dict(usage.as_dict())

    assert loaded.main == usage.main
    assert loaded.models == usage.models
    assert loaded.weekly == weekly
    assert loaded.usage_resets == usage.usage_resets


@pytest.mark.parametrize("payload", [None, [], "invalid", 1, True, object()])
def test_usage_from_dict_rejects_non_object_payload(payload):
    with pytest.raises(ValueError, match="state payload must be an object"):
        usage_from_dict(payload)  # type: ignore[arg-type]


@pytest.mark.parametrize("usage", [None, [], "invalid", 1, True, object()])
def test_state_entrypoints_reject_non_usage_input(tmp_path, usage):
    with pytest.raises(ValueError, match="usage is invalid"):
        expire_reset_windows(usage, reference_at=datetime.now(UTC))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="usage is invalid"):
        save_usage_snapshot(usage, tmp_path / "snapshots")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="usage is invalid"):
        save_current_usage(usage, tmp_path / "current")  # type: ignore[arg-type]


def test_usage_state_invalidates_model_pool_without_exhausted_flag():
    usage = AccountUsage(
        account_id="missing-exhausted",
        label="Missing exhausted",
        captured_at=datetime(2026, 7, 16, 4, 0, tzinfo=UTC),
        status=AccountStatus.OK,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(LimitWindow(name="weekly", remaining=80, duration_seconds=604800),),
        ),
        models=(
            UsagePool(
                key="gpt-5.3-codex-spark",
                display_name="Spark",
                windows=(LimitWindow(name="weekly", remaining=90, duration_seconds=604800),),
            ),
        ),
    )
    payload = usage.as_dict()
    del payload["models"]["gpt-5.3-codex-spark"]["exhausted"]

    loaded = usage_from_dict(payload)

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True
    assert loaded.stale is True
    assert loaded.main is None
    assert loaded.models == ()
    assert "invalid cached model pools" in (loaded.error or "")


def test_login_required_serialization_hides_embedded_values():
    usage = AccountUsage(
        account_id="login-required",
        label="Login required",
        captured_at=datetime(2026, 7, 16, 4, 0, tzinfo=UTC),
        status=AccountStatus.LOGIN_REQUIRED,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
        models=(
            UsagePool(
                key="gpt-5.3-codex-spark",
                display_name="GPT-5.3-Codex-Spark",
                windows=(LimitWindow(name="weekly", remaining=80),),
            ),
        ),
        values_captured_at=datetime(2026, 7, 16, 3, 59, tzinfo=UTC),
    )

    payload = usage.as_dict()

    assert payload["five_hour"] is None
    assert payload["weekly"] is None
    assert payload["main"] is None
    assert payload["models"] == {}
    assert payload["values_captured_at"] is None
    assert payload["stale"] is True
    assert payload["cache_invalidated"] is True


def test_usage_state_round_trips_exhausted_dynamic_limit():
    captured_at = datetime(2026, 7, 16, 4, 0, tzinfo=UTC)
    reset_at = datetime(2026, 7, 17, 4, 0, tzinfo=UTC)
    usage = AccountUsage(
        account_id="exhausted",
        label="Exhausted",
        captured_at=captured_at,
        status=AccountStatus.OK,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(
                LimitWindow(
                    name="weekly",
                    remaining=0,
                    percent=0,
                    duration_seconds=604800,
                    reset_at=reset_at,
                ),
            ),
        ),
    )

    loaded = usage_from_dict(usage.as_dict())

    assert loaded.status == AccountStatus.OK
    assert loaded.cache_invalidated is False
    assert loaded.main == usage.main
    assert loaded.main is not None and loaded.main.exhausted is True


def test_usage_state_migrates_legacy_windows_to_main_pool():
    loaded = usage_from_dict(
        {
            "account": "legacy",
            "label": "Legacy",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "five_hour": {"name": "5h", "remaining": 90, "source": "legacy"},
            "weekly": {"name": "weekly", "remaining": 70, "source": "legacy"},
            "status": "ok",
        }
    )

    assert loaded.main is not None
    assert [window.duration_seconds for window in loaded.main.windows] == [18000, 604800]
    assert loaded.main.availability_sources == ("legacy_fields",)


def test_usage_state_accepts_canonical_weekly_window_name():
    loaded = usage_from_dict(
        {
            "account": "canonical-weekly",
            "label": "Canonical weekly",
            "captured_at": "2026-07-16T04:00:00+00:00",
            "weekly": {
                "name": "7d",
                "duration_seconds": 604800,
                "remaining": 90,
            },
            "status": "partial",
            "stale": False,
            "cache_invalidated": False,
        }
    )

    assert loaded.weekly is not None
    assert loaded.weekly.name == "7d"
    assert loaded.weekly.remaining_percent == 90


def test_state_merge_matches_canonical_weekly_window_identity():
    current = LimitWindow(
        name="7d",
        duration_seconds=604800,
        reset_at=datetime(2026, 7, 17, 4, 0, tzinfo=UTC),
    )
    previous = LimitWindow(name="weekly", remaining=55)

    assert _window_duration_matches(current, previous) is True


def test_state_accepts_raw_duration_for_empty_window_name():
    window = LimitWindow(
        name="",
        remaining=90,
        raw='{"limit_window_seconds": 604800}',
    )

    assert _window_matches_expected_kind(window, "weekly") is True


def test_usage_state_missing_control_metadata_is_stale():
    loaded = usage_from_dict(
        {
            "account": "legacy-controls",
            "label": "Legacy controls",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": "ok",
            "five_hour": {"name": "5h", "remaining": 90},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.five_hour is not None
    assert loaded.error is not None
    assert "missing cached stale flag" in loaded.error


def test_usage_state_missing_status_never_defaults_to_ok():
    loaded = usage_from_dict(
        {
            "account": "missing-status",
            "label": "Missing status",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "stale": False,
            "cache_invalidated": False,
            "five_hour": {"name": "5h", "remaining": 90},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.error is not None
    assert "missing cached status" in loaded.error


def test_usage_state_invalid_invalidation_flag_discards_values():
    loaded = usage_from_dict(
        {
            "account": "invalid-control",
            "label": "Invalid control",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": "false",
            "five_hour": {"name": "5h", "remaining": 90},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True
    assert loaded.stale is True
    assert loaded.five_hour is None


@pytest.mark.parametrize(
    ("status", "cache_invalidated"),
    [("error", False), ("login_required", False), ("ok", True)],
)
def test_usage_state_hides_reset_values_for_terminal_or_invalid_cache(
    status, cache_invalidated
):
    loaded = usage_from_dict(
        {
            "account": "reset-state",
            "label": "Reset state",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": status,
            "stale": cache_invalidated,
            "cache_invalidated": cache_invalidated,
            "usage_resets": {
                "available": 2,
                "known": True,
                "redeem_capability": True,
            },
            "five_hour": {"name": "5h", "remaining": 90},
        }
    )

    assert loaded.usage_resets == UsageResetState(None, False, False)


def test_usage_state_login_required_discards_limit_values():
    status = "login_required"
    loaded = usage_from_dict(
        {
            "account": "terminal-status",
            "label": "Terminal status",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": status,
            "stale": False,
            "cache_invalidated": False,
            "five_hour": {"name": "5h", "remaining": 90},
            "weekly": {"name": "weekly", "remaining": 55},
        }
    )

    assert loaded.status.value == status
    assert loaded.cache_invalidated is True
    assert loaded.stale is True
    assert loaded.five_hour is None
    assert loaded.weekly is None
    assert loaded.error is not None
    assert "terminal usage status cannot carry limit values" in loaded.error


@pytest.mark.parametrize(
    ("status", "cache_invalidated"),
    [("login_required", False), ("ok", True), ("ok", False)],
)
def test_usage_state_discards_credits_for_terminal_or_invalidated_payload(
    status, cache_invalidated
):
    loaded = usage_from_dict(
        {
            "account": "credits-terminal",
            "label": "Credits terminal",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": status,
            "stale": cache_invalidated,
            "cache_invalidated": cache_invalidated,
            "credits": {"name": "credits", "remaining": 794},
        }
    )

    assert loaded.credits is None


@pytest.mark.parametrize("field", ["backend_user_id", "backend_account_id"])
def test_usage_state_rejects_normalized_backend_identity(field):
    loaded = usage_from_dict(
        {
            "account": "invalid-backend-identity",
            "label": "Invalid backend identity",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": False,
            "backend_configured": "direct",
            "backend_used": "direct",
            field: " account-privat ",
            "five_hour": {"name": "5h", "remaining": 90},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True
    assert loaded.stale is True
    assert loaded.five_hour is None
    assert f"invalid cached backend identity: {field}" in loaded.error


@pytest.mark.parametrize("value", [None, True, -1, "not-an-integer"])
def test_usage_state_rejects_malformed_state_generation(value):
    loaded = usage_from_dict(
        {
            "account": "invalid-generation",
            "label": "Invalid generation",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": False,
            "state_generation": value,
            "five_hour": {"name": "5h", "remaining": 90},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True
    assert loaded.stale is True
    assert loaded.five_hour is None
    assert loaded.error == "invalid cached state generation"


@pytest.mark.parametrize("duration", [0, True, "18000", -1, 315360001, 10**309])
def test_usage_state_rejects_malformed_window_duration(duration):
    loaded = usage_from_dict(
        {
            "account": "invalid-duration",
            "label": "Invalid duration",
            "captured_at": "2026-07-16T04:00:00+02:00",
            "status": "partial",
            "stale": False,
            "cache_invalidated": False,
            "five_hour": {
                "name": "5h",
                "remaining": 90,
                "duration_seconds": duration,
            },
            "weekly": {"name": "weekly", "remaining": 55},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.cache_invalidated is False
    assert loaded.five_hour is None
    assert loaded.weekly is not None and loaded.weekly.remaining == 55
    assert loaded.error == "invalid cached limit window slot: five_hour"


def test_usage_state_marks_malformed_credit_window_stale():
    loaded = usage_from_dict(
        {
            "account": "malformed-credit-window",
            "label": "Malformed credit window",
            "captured_at": "2026-07-16T04:00:00+00:00",
            "status": "partial",
            "stale": False,
            "cache_invalidated": False,
            "five_hour": {"name": "5h", "remaining": 90},
            "weekly": {"name": "weekly", "remaining": 55},
            "credits": [],
        }
    )

    assert loaded.credits is None
    assert loaded.stale is True
    assert loaded.cache_invalidated is False
    assert loaded.error == "invalid cached limit window slot: credits"


def test_usage_state_marks_invalid_credit_value_stale():
    loaded = usage_from_dict(
        {
            "account": "invalid-credit-value",
            "label": "Invalid credit value",
            "captured_at": "2026-07-16T04:00:00+00:00",
            "status": "partial",
            "stale": False,
            "cache_invalidated": False,
            "five_hour": {"name": "5h", "remaining": 90},
            "weekly": {"name": "weekly", "remaining": 55},
            "credits": {"name": "credits", "remaining": -1},
        }
    )

    assert loaded.credits is not None
    assert loaded.credits.remaining is None
    assert loaded.stale is True
    assert loaded.error == "invalid cached limit value: credits"


@pytest.mark.parametrize("name", ["weekly\u0000", "weekly\u0080", "weekly\u009f", " weekly"])
def test_usage_state_rejects_normalized_window_identity(name):
    with pytest.raises(ValueError, match="snapshot window name is invalid"):
        usage_from_dict(
            {
                "account": "invalid-window-name",
                "label": "Invalid window name",
                "captured_at": "2026-07-16T04:00:00+02:00",
                "status": "partial",
                "stale": False,
                "cache_invalidated": False,
                "five_hour": {"name": name, "remaining": 90},
            }
        )


@pytest.mark.parametrize("field", ["main_key", "model_key"])
def test_usage_state_rejects_normalized_pool_identity(field):
    payload = {
        "account": "invalid-pool-identity",
        "label": "Invalid pool identity",
        "captured_at": "2026-07-16T04:00:00+02:00",
        "status": "partial",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "remaining": 97},
        "weekly": {"name": "weekly", "remaining": 55},
        "main": {
            "key": "main",
            "windows": [],
            "available": False,
            "availability_sources": [],
        },
        "models": {
            "gpt-5.3-codex-spark": {
                "key": "gpt-5.3-codex-spark",
                "windows": [],
                "available": False,
                "availability_sources": [],
            }
        },
    }
    if field == "main_key":
        payload["main"]["key"] = " main"
    else:
        payload["models"] = {
            "gpt-5.3-codex-spark ": payload["models"]["gpt-5.3-codex-spark"]
        }

    loaded = usage_from_dict(payload)

    assert loaded.cache_invalidated is True
    assert loaded.five_hour is None
    assert loaded.weekly is None
    assert loaded.credits is None
    assert loaded.main is None
    assert loaded.models == ()


@pytest.mark.parametrize(
    ("backend_configured", "backend_used"),
    ((None, None), ("direct", "app-server"), ("app-server", "direct")),
)
def test_load_usage_snapshot_invalidates_untrusted_backend_provenance(
    tmp_path,
    backend_configured,
    backend_used,
):
    payload = {
        "account": "untrusted-provenance",
        "label": "Untrusted provenance",
        "captured_at": "2026-07-16T04:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "remaining": 97},
        "weekly": {"name": "weekly", "remaining": 55},
        "credits": {"name": "credits", "remaining": 35},
        "backend_configured": backend_configured,
        "backend_used": backend_used,
        "fallback_reason": "forged fallback",
    }
    path = tmp_path / "untrusted-provenance.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o600)

    loaded = load_usage_snapshot("untrusted-provenance", tmp_path)

    assert loaded is not None
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.cache_invalidated is True
    assert loaded.five_hour is None
    assert loaded.weekly is None
    assert loaded.main is None
    assert loaded.models == ()
    assert loaded.values_captured_at is None
    assert loaded.error == "incomplete cached backend provenance"
    assert loaded.credits is None


def test_backend_provenance_rejects_explicit_cross_backend_cache_data():
    direct = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="direct",
    )
    override = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="app-server",
    )

    assert backend_provenance_matches_configured(override, "direct") is False
    assert backend_provenance_matches(direct, override) is False


def test_backend_identity_rejects_unhashable_backend_fields():
    complete = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user-account",
        backend_account_id="account-id",
    )
    malformed = replace(complete, backend_used=[])

    assert backend_identity_matches(malformed, complete) is False
    assert backend_identity_matches(complete, malformed) is False


@pytest.mark.parametrize("backend_used", [[], {}])
def test_backend_capture_priority_rejects_unhashable_backend(backend_used):
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_used=backend_used,
    )

    assert _backend_capture_priority(usage) == -1


def test_backend_provenance_rejects_unknown_backend_fields():
    unknown_used = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="mystery",
    )
    unknown_configured = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="mystery",
        backend_used="direct",
    )

    assert backend_provenance_matches_configured(unknown_used, "direct") is False
    assert backend_provenance_matches_configured(unknown_configured, "direct") is False
    assert backend_provenance_matches_configured(unknown_used, []) is False
    assert backend_provenance_matches_configured(unknown_used, {}) is False
    assert backend_provenance_matches(unknown_used, unknown_configured) is False


@pytest.mark.parametrize(
    ("backend_configured", "backend_used"),
    (
        (None, None),
        ("", "direct"),
        ("direct", ""),
        ("direct", None),
        (None, "direct"),
    ),
)
def test_backend_provenance_rejects_missing_backend_fields(
    backend_configured, backend_used
):
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured=backend_configured,
        backend_used=backend_used,
    )

    assert backend_provenance_matches_configured(usage, "direct") is False


def test_backend_provenance_merge_rejects_missing_backend_fields():
    complete = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user-account",
        backend_account_id="account-id",
    )
    missing = replace(complete, backend_configured=None)

    assert backend_provenance_matches(complete, missing) is False


def test_backend_provenance_rejects_unproven_cross_backend_fallback():
    direct = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_used="direct",
        fallback_reason="arbitrary stale marker",
    )
    app_server = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="app-server",
        backend_used="app-server",
    )

    assert backend_provenance_matches_configured(direct, "app-server") is False
    assert backend_provenance_matches(direct, app_server) is False


def test_backend_provenance_rejects_browser_merge_with_authenticated_backend():
    browser = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="browser",
    )
    direct = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="direct",
    )

    assert backend_provenance_matches(browser, direct) is False
    assert backend_provenance_matches(direct, browser) is False


def test_backend_provenance_rejects_unconfigured_browser_for_direct_backend():
    browser = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_used="browser",
    )

    assert backend_provenance_matches_configured(browser, "direct") is False
    assert backend_provenance_matches_configured(browser, "app-server") is False
    assert backend_provenance_matches_configured(browser, "browser") is False
    assert backend_provenance_matches_configured(
        replace(browser, backend_configured="browser"),
        "browser",
    ) is True


def test_backend_provenance_rejects_browser_merge_with_unknown_backend():
    browser = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_used="browser",
    )
    unknown = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_used=None,
    )

    assert backend_provenance_matches(browser, unknown) is False
    assert backend_provenance_matches(unknown, browser) is False


def test_browser_partial_does_not_restore_unknown_legacy_window():
    captured = datetime(2026, 7, 12, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    browser = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_used="browser",
        five_hour=LimitWindow(name="5h", remaining=80),
    )
    unknown = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured - timedelta(minutes=1),
        weekly=LimitWindow(name="weekly", remaining=10),
    )

    merged = merge_current_with_last_success(browser, unknown)

    assert merged is browser
    assert merged.weekly is None


def test_backend_provenance_accepts_explicit_direct_fallback_from_app_server():
    direct = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="app-server",
        backend_used="direct",
        fallback_reason=(
            "app-server unavailable: installed Codex does not support rate-limit RPC"
        ),
    )
    app_server = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="app-server",
        backend_used="app-server",
    )

    assert backend_provenance_matches_configured(direct, "app-server") is True
    assert backend_provenance_matches(direct, app_server) is True


@pytest.mark.parametrize(
    "fallback_reason",
    (
        "arbitrary fallback text",
        "app-server unavailable: forged",
        [],
        {},
    ),
)
def test_backend_provenance_rejects_arbitrary_app_server_fallback_reason(
    fallback_reason,
):
    direct = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="app-server",
        backend_used="direct",
        fallback_reason=fallback_reason,
    )

    assert backend_provenance_matches_configured(direct, "app-server") is False


def test_merge_rejects_unproven_cross_backend_cache_values():
    captured = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_used="direct",
        backend_user_id="user-account",
        backend_account_id="account-id",
        five_hour=LimitWindow(name="5h", remaining=80),
    )
    last_success = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured - timedelta(minutes=5),
        status=AccountStatus.OK,
        backend_used="app-server",
        backend_user_id="user-account",
        backend_account_id="account-id",
        five_hour=LimitWindow(name="5h", remaining=70),
        weekly=LimitWindow(name="weekly", remaining=60),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.weekly is None


def test_merge_rejects_missing_backend_provenance():
    captured = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user-account",
        backend_account_id="account-id",
        five_hour=LimitWindow(name="5h", remaining=80),
    )
    last_success = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured - timedelta(minutes=5),
        status=AccountStatus.OK,
        backend_used="direct",
        backend_user_id="user-account",
        backend_account_id="account-id",
        five_hour=LimitWindow(name="5h", remaining=70),
        weekly=LimitWindow(name="weekly", remaining=60),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.weekly is None


def test_merge_rejects_stale_restore_when_account_ids_missing():
    captured = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user-id",
        five_hour=None,
        weekly=None,
    )
    last_success = replace(
        current,
        captured_at=captured - timedelta(minutes=5),
        backend_account_id="missing",
        five_hour=LimitWindow(name="5h", remaining=80),
        weekly=LimitWindow(name="weekly", remaining=60),
    )
    current = replace(
        current,
        backend_account_id=None,
        five_hour=None,
        weekly=None,
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.five_hour is None
    assert merged.weekly is None


def test_merge_prefers_newer_complete_dynamic_main_snapshot():
    timezone = ZoneInfo("Europe/Berlin")
    current = AccountUsage(
        account_id="dynamic",
        label="Dynamic",
        captured_at=datetime(2026, 7, 12, 9, 40, tzinfo=timezone),
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user-dynamic",
        backend_account_id="account-dynamic",
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(LimitWindow(name="30d", remaining=20, duration_seconds=2_592_000),),
        ),
    )
    newer = replace(
        current,
        captured_at=current.captured_at + timedelta(minutes=1),
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(LimitWindow(name="30d", remaining=80, duration_seconds=2_592_000),),
        ),
    )

    merged = merge_current_with_last_success(current, newer)

    assert merged is newer


def test_expire_reset_windows_drops_only_expired_cached_values():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=reference_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(
            name="5h",
            remaining=38,
            reset_at=reference_at - timedelta(seconds=1),
        ),
        weekly=LimitWindow(
            name="weekly",
            remaining=72,
            reset_at=reference_at + timedelta(hours=1),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.five_hour is None
    assert expired.weekly is usage.weekly
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert expired.error == "cached limit window expired: 5h; refresh required"


@pytest.mark.parametrize(
    ("credits", "allowed", "limit_reached"),
    (
        (LimitWindow(name="credits", remaining=74, source="json:credits"), None, None),
        (LimitWindow(name="credits", source="invalid:credits"), None, None),
        (LimitWindow(name="credits", source="invalid:credits"), False, True),
    ),
    ids=("resetless-balance", "unreadable-optional-credit", "ordinary-explicitly-denied"),
)
def test_app_server_cache_preserves_valid_ordinary_observation_without_paid_credit(
    credits, allowed, limit_reached
):
    captured = datetime(2026, 12, 5, 20, 45, tzinfo=UTC)
    window = LimitWindow(
        name="weekly",
        remaining=0 if limit_reached else 72,
        reset_at=captured + timedelta(days=2),
    )
    usage = AccountUsage(
        account_id="scope-example",
        label="Scope example",
        captured_at=captured,
        status=AccountStatus.OK,
        weekly=window,
        credits=credits,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(window,),
            allowed=allowed,
            limit_reached=limit_reached,
        ),
        backend_configured="app-server",
        backend_used="app-server",
    )

    cached = expire_reset_windows(usage, reference_at=captured + timedelta(seconds=1))

    assert cached.credits is None
    assert cached.weekly == window
    assert cached.main == usage.main
    assert cached.status == AccountStatus.OK
    assert cached.stale is False
    assert cached.error is None
    expired = expire_reset_windows(usage, reference_at=captured + timedelta(days=2))
    assert expired.credits is None
    assert expired.stale is True
    assert expired.status == AccountStatus.PARTIAL


def test_expire_reset_windows_drops_expired_credit_value():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    usage = AccountUsage(
        account_id="credit-expired",
        label="Credit expired",
        captured_at=reference_at,
        status=AccountStatus.OK,
        credits=LimitWindow(
            name="credits",
            remaining=35,
            reset_at=reference_at - timedelta(seconds=1),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.credits is None
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert expired.error == "cached limit window expired: credits; refresh required"


@pytest.mark.parametrize(
    ("credits", "captured_at", "reference_at"),
    (
        pytest.param(
            LimitWindow(name="credits", remaining=794, source="json:credits"),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="absolute",
        ),
        pytest.param(
            LimitWindow(name="credits", percent=80, source="json:credits"),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="percent",
        ),
        pytest.param(
            LimitWindow(name="credits", percent=80, source="json:credits"),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 14, 0, tzinfo=ZoneInfo("Europe/Berlin")),
            id="same-instant-different-timezone",
        ),
    ),
)
def test_expire_reset_windows_keeps_valid_resetless_credit_at_capture(
    credits,
    captured_at,
    reference_at,
):
    usage = AccountUsage(
        account_id="fresh-credit",
        label="Fresh credit",
        captured_at=captured_at,
        status=AccountStatus.OK,
        credits=credits,
    )

    current = expire_reset_windows(usage, reference_at=reference_at)

    assert current is usage


@pytest.mark.parametrize(
    ("credits", "captured_at", "reference_at"),
    (
        pytest.param(
            LimitWindow(name="credits", remaining=794, source="json:credits"),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 12, 0, 0, 1, tzinfo=UTC),
            id="one-microsecond-later",
        ),
        pytest.param(
            LimitWindow(name="credits", source="invalid:credits"),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="invalid-sentinel",
        ),
        pytest.param(
            LimitWindow(
                name="credits",
                remaining=80,
                source="invalid:credits",
            ),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="sentinel-with-valid-looking-value",
        ),
        pytest.param(
            LimitWindow(name="credits", remaining=-1, source="json:credits"),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="invalid-value",
        ),
    ),
)
def test_resetless_credit_expires_unless_fresh_and_valid(
    credits,
    captured_at,
    reference_at,
):
    assert _cached_window_expired(
        credits,
        captured_at=captured_at,
        reference_at=reference_at,
        expected_kind="credits",
    ) is True


@pytest.mark.parametrize(
    ("captured_at", "reference_at"),
    (
        pytest.param(
            None,
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="missing-capture",
        ),
        pytest.param(
            _RaisingAstimezone(2026, 8, 26, 12, 0, tzinfo=UTC),
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="broken-capture",
        ),
        pytest.param(
            datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            _RaisingAstimezone(2026, 8, 26, 12, 0, tzinfo=UTC),
            id="broken-reference",
        ),
    ),
)
def test_resetless_credit_expires_with_missing_or_broken_time(
    captured_at,
    reference_at,
):
    assert _cached_window_expired(
        LimitWindow(name="credits", percent=80, source="json:credits"),
        captured_at=captured_at,
        reference_at=reference_at,
        expected_kind="credits",
    ) is True


def test_scheduler_keeps_fresh_resetless_app_server_credit(
    tmp_path,
    monkeypatch,
):
    import codex_usage.app_server as app_server_module
    from codex_usage.config import AppConfig
    from codex_usage.models import Account
    from codex_usage.scheduler import fetch_all

    captured = datetime.now(UTC)
    primary_reset_at = int((captured + timedelta(hours=4)).timestamp())
    weekly_reset_at = int((captured + timedelta(days=6)).timestamp())
    auth_path = tmp_path / "codex-home" / "auth.json"
    auth_metadata = {
        "auth_last_refresh": None,
        "auth_access_expires_at": None,
        "auth_id_expires_at": None,
    }
    monkeypatch.setattr(
        app_server_module,
        "_auth_context",
        lambda _account: (
            auth_path,
            auth_metadata,
            "provider-user",
            "provider-account",
            "pro",
            "account@example.test",
        ),
    )
    monkeypatch.setattr(
        app_server_module,
        "_read_rate_limits",
        lambda *_args, **_kwargs: {
            "rateLimits": {
                "primary": {
                    "usedPercent": 20,
                    "windowDurationMins": 300,
                    "resetsAt": primary_reset_at,
                },
                "secondary": {
                    "usedPercent": 40,
                    "windowDurationMins": 10_080,
                    "resetsAt": weekly_reset_at,
                },
            },
            "account": {"credits": {"balance": "794"}},
        },
    )
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    account = Account(
        id="app-server-credit",
        label="App server credit",
        profile_dir=str(tmp_path / "profile"),
        auth_json_path=str(auth_path),
        backend="app-server",
    )

    usages = fetch_all(AppConfig(accounts=(account,)), (account,))

    assert len(usages) == 1
    assert usages[0].error is None
    assert usages[0].status is AccountStatus.OK
    assert usages[0].credits is not None
    assert usages[0].credits.remaining == 794
    assert usages[0].credits.source == "json:credits"
    assert usages[0].main is not None and usages[0].main.has_valid_usage
    assert usages[0].stale is False


def test_expire_reset_windows_handles_dynamic_core_and_model_pools():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="dynamic",
        label="Dynamic",
        captured_at=reference_at,
        status=AccountStatus.OK,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(
                LimitWindow(
                    name="30d",
                    duration_seconds=2_592_000,
                    remaining=80,
                    reset_at=reference_at - timedelta(seconds=1),
                ),
            ),
        ),
        models=(
            UsagePool(
                key="gpt-5.3-codex-spark",
                display_name="Spark",
                windows=(
                    LimitWindow(
                        name="weekly",
                        duration_seconds=604800,
                        remaining=90,
                        reset_at=reference_at + timedelta(hours=1),
                    ),
                ),
            ),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.main is not None
    assert expired.main.windows == ()
    assert expired.main.available is False
    assert expired.models[0].windows == usage.models[0].windows
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert "30d" in (expired.error or "")


def test_expire_reset_windows_drops_malformed_none_model_pool():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="malformed-model",
        label="Malformed model",
        captured_at=captured_at,
        status=AccountStatus.OK,
        models=(None,),  # type: ignore[arg-type]
    )

    expired = expire_reset_windows(usage, reference_at=captured_at)

    assert expired.models == ()
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert expired.error == "model pool catalog invalid"


def test_expire_reset_windows_drops_malformed_pool_windows():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    usage = AccountUsage(
        account_id="malformed-main",
        label="Malformed main",
        captured_at=captured_at,
        status=AccountStatus.OK,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=[None],  # type: ignore[arg-type]
        ),
    )

    expired = expire_reset_windows(usage, reference_at=captured_at)

    assert expired.main is not None
    assert expired.main.windows == ()
    assert expired.main.available is False
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True


@pytest.mark.parametrize("captured_at", [None, [], {}])
def test_expire_reset_windows_fails_closed_on_malformed_capture(captured_at):
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    usage = AccountUsage(
        account_id="malformed-capture",
        label="Malformed capture",
        captured_at=captured_at,  # type: ignore[arg-type]
        status=AccountStatus.OK,
        five_hour=LimitWindow(name="5h", remaining=90),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.five_hour is None
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True


def test_expire_reset_windows_drops_malformed_main_pool():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    usage = AccountUsage(
        account_id="malformed-main",
        label="Malformed main",
        captured_at=captured_at,
        status=AccountStatus.OK,
        main=[],  # type: ignore[arg-type]
    )

    expired = expire_reset_windows(usage, reference_at=captured_at)

    assert expired.main is None
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True


@pytest.mark.parametrize("pool_key", [[], ""])
def test_expire_reset_windows_drops_malformed_model_pool_key(pool_key):
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    usage = AccountUsage(
        account_id="malformed-model-key",
        label="Malformed model key",
        captured_at=captured_at,
        status=AccountStatus.OK,
        models=(
            UsagePool(
                key=pool_key,  # type: ignore[arg-type]
                display_name="Malformed",
                windows=(LimitWindow(name="weekly", remaining=90),),
            ),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=captured_at)

    assert expired.models == ()
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert expired.error == "model pool catalog invalid"


def test_merge_current_with_last_success_ignores_malformed_main_pool():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    usage = AccountUsage(
        account_id="malformed-main",
        label="Malformed main",
        captured_at=captured_at,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-malformed-main",
        main=[],  # type: ignore[arg-type]
    )
    last_success = AccountUsage(
        account_id="malformed-main",
        label="Malformed main",
        captured_at=captured_at - timedelta(minutes=1),
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-malformed-main",
        five_hour=LimitWindow(name="5h", remaining=80),
        weekly=LimitWindow(name="weekly", remaining=90),
    )

    merged = merge_current_with_last_success(usage, last_success)

    assert merged is usage


def test_merge_current_with_last_success_ignores_malformed_last_main_pool():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    current = AccountUsage(
        account_id="malformed-last-main",
        label="Malformed last main",
        captured_at=captured_at,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-malformed-last-main",
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(LimitWindow(name="5h", remaining=80),),
            availability_sources=("usage",),
        ),
    )
    last_success = AccountUsage(
        account_id="malformed-last-main",
        label="Malformed last main",
        captured_at=captured_at - timedelta(minutes=1),
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-malformed-last-main",
        main=[],  # type: ignore[arg-type]
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current


def test_merge_current_with_last_success_ignores_malformed_browser_window():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    current = AccountUsage(
        account_id="malformed-browser-window",
        label="Malformed browser window",
        captured_at=captured_at,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-malformed-browser-window",
        backend_account_id="account-malformed-browser-window",
        five_hour=[],  # type: ignore[arg-type]
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(LimitWindow(name="5h", remaining=80),),
            availability_sources=("usage",),
        ),
    )
    last_success = AccountUsage(
        account_id="malformed-browser-window",
        label="Malformed browser window",
        captured_at=captured_at - timedelta(minutes=1),
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-malformed-browser-window",
        backend_account_id="account-malformed-browser-window",
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(LimitWindow(name="5h", remaining=70),),
            availability_sources=("usage",),
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current


@pytest.mark.parametrize("malformed_side", ["current", "last_success"])
def test_merge_current_with_last_success_rejects_unhashable_model_pool_key(
    malformed_side,
):
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=UTC)
    common = dict(
        account_id="malformed-model-key",
        label="Malformed model key",
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-malformed-model-key",
        five_hour=LimitWindow(name="5h", remaining=80),
    )
    valid_pool = UsagePool(key="model", display_name="Model", windows=())
    malformed_pool = UsagePool(key=[], display_name="Malformed", windows=())  # type: ignore[arg-type]
    current = AccountUsage(
        captured_at=captured_at,
        models=(malformed_pool if malformed_side == "current" else valid_pool,),
        **common,
    )
    last_success = AccountUsage(
        captured_at=captured_at - timedelta(minutes=1),
        models=(malformed_pool if malformed_side == "last_success" else valid_pool,),
        **common,
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current


def test_expire_reset_windows_rejects_overlong_model_catalog(monkeypatch):
    import codex_usage.state as state_module

    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    main = UsagePool(
        key="main",
        display_name="Codex",
        windows=(
            LimitWindow(
                name="5h",
                duration_seconds=18_000,
                remaining=80,
                reset_at=reference_at + timedelta(hours=1),
            ),
        ),
    )
    usage = AccountUsage(
        account_id="overlong-models",
        label="Overlong models",
        captured_at=reference_at,
        status=AccountStatus.OK,
        main=main,
        models=tuple(
            UsagePool(key=f"model-{index}", display_name="Model")
            for index in range(3)
        ),
    )
    monkeypatch.setattr(state_module, "MAX_MODEL_POOLS", 2)

    evaluated = expire_reset_windows(usage, reference_at=reference_at)

    assert evaluated.main is main
    assert evaluated.models == ()
    assert evaluated.status == AccountStatus.PARTIAL
    assert evaluated.stale is True
    assert evaluated.cache_invalidated is True
    assert evaluated.error == "model pool catalog invalid"


def test_expire_reset_windows_keeps_named_dynamic_window_without_duration():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    window = LimitWindow(
        name="30d",
        remaining=80,
        reset_at=reference_at + timedelta(days=10),
    )
    usage = AccountUsage(
        account_id="dynamic",
        label="Dynamic",
        captured_at=reference_at,
        status=AccountStatus.OK,
        main=UsagePool(key="main", display_name="Codex", windows=(window,)),
    )

    evaluated = expire_reset_windows(
        usage,
        reference_at=reference_at + timedelta(days=1),
    )

    assert evaluated is usage


def test_expire_reset_windows_rejects_dynamic_reset_without_identity():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="unknown-window",
        label="Unknown Window",
        captured_at=captured_at,
        status=AccountStatus.OK,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(
                LimitWindow(
                    name="future",
                    remaining=90,
                    reset_at=captured_at + timedelta(days=365),
                ),
            ),
        ),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=captured_at + timedelta(minutes=1),
    )

    assert expired.main is not None
    assert expired.main.windows == ()
    assert expired.main.available is False
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert "future" in (expired.error or "")


def test_expire_reset_windows_does_not_stale_core_for_expired_spark_only():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="dynamic",
        label="Dynamic",
        captured_at=reference_at,
        status=AccountStatus.OK,
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(
                LimitWindow(
                    name="weekly",
                    duration_seconds=604800,
                    remaining=80,
                    reset_at=reference_at + timedelta(hours=1),
                ),
            ),
        ),
        models=(
            UsagePool(
                key="gpt-5.3-codex-spark",
                display_name="Spark",
                windows=(
                    LimitWindow(
                        name="weekly",
                        duration_seconds=604800,
                        remaining=90,
                        reset_at=reference_at - timedelta(seconds=1),
                    ),
                ),
            ),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.status == AccountStatus.OK
    assert expired.stale is False
    assert expired.main is usage.main
    assert expired.models[0].windows == ()
    assert expired.models[0].available is False


def test_expire_reset_windows_expires_resetless_windows_by_duration():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    reference_at = captured_at + timedelta(hours=6)
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(
            name="5h",
            remaining=38,
            raw='{"limit_window_seconds": 18000}',
        ),
        weekly=LimitWindow(
            name="weekly",
            remaining=72,
            raw='{"limit_window_seconds": 604800}',
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.five_hour is None
    assert expired.weekly is usage.weekly
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert expired.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_keeps_inferred_inactive_five_hour_value():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    reference_at = captured_at + timedelta(hours=6)
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        status=AccountStatus.PARTIAL,
        five_hour=LimitWindow(
            name="5h",
            used=0,
            limit=100,
            remaining=100,
            percent=100,
            source="inferred:inactive-five-hour:direct",
        ),
        weekly=LimitWindow(name="weekly", remaining=72),
    )

    evaluated = expire_reset_windows(usage, reference_at=reference_at)

    assert evaluated.five_hour is usage.five_hour
    assert evaluated.weekly is usage.weekly
    assert evaluated.status == AccountStatus.PARTIAL
    assert evaluated.stale is False


def test_expire_reset_windows_drops_inferred_value_with_legacy_reset():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    reference_at = captured_at + timedelta(hours=2)
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        status=AccountStatus.PARTIAL,
        five_hour=LimitWindow(
            name="5h",
            used=0,
            limit=100,
            remaining=100,
            percent=100,
            reset_at=captured_at + timedelta(hours=1),
            source="inferred:inactive-five-hour:direct",
        ),
    )

    evaluated = expire_reset_windows(usage, reference_at=reference_at)

    assert evaluated.five_hour is None
    assert evaluated.status == AccountStatus.PARTIAL
    assert evaluated.stale is True
    assert evaluated.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_counts_resetless_duration_as_elapsed_time_across_dst():
    timezone = ZoneInfo("Europe/Berlin")
    captured_at = datetime(2026, 3, 29, 0, 0, tzinfo=timezone)
    reference_at = datetime(2026, 3, 29, 5, 30, tzinfo=timezone)
    usage = AccountUsage(
        account_id="dst",
        label="DST",
        captured_at=captured_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(name="5h", remaining=90),
    )

    evaluated = expire_reset_windows(usage, reference_at=reference_at)

    assert evaluated.five_hour is usage.five_hour
    assert evaluated.status == AccountStatus.OK
    assert evaluated.stale is False


def test_expire_reset_windows_rejects_resetless_unclassified_windows():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(name="", remaining=38),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=captured_at + timedelta(minutes=1),
    )

    assert expired.five_hour is None
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert expired.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_rejects_wrong_raw_duration_for_slot():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(
            name="5h",
            remaining=38,
            reset_at=captured_at + timedelta(days=30),
            raw='{"limit_window_seconds":2592000}',
        ),
        weekly=LimitWindow(name="weekly", remaining=72),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=captured_at + timedelta(minutes=1),
    )

    assert expired.five_hour is None
    assert expired.weekly is usage.weekly
    assert expired.status == AccountStatus.PARTIAL
    assert expired.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_ignores_overflowing_raw_duration():
    captured_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="overflow-raw",
        label="Overflow Raw",
        captured_at=captured_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(
            name="",
            remaining=38,
            raw=f'{{"limit_window_seconds": {10**309}}}',
        ),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=captured_at + timedelta(minutes=1),
    )

    assert expired.five_hour is None
    assert expired.status == AccountStatus.PARTIAL
    assert expired.stale is True
    assert expired.error == "cached limit window expired: 5h; refresh required"


@pytest.mark.parametrize(
    "raw",
    (
        '{"limit_window_seconds": 315360001}',
        f'{{"limit_window_seconds": {10**309}}}',
    ),
)
def test_state_ignores_oversized_raw_window_duration(raw):
    assert _window_duration_seconds(LimitWindow(name="5h", raw=raw)) is None


def test_expire_reset_windows_uses_values_capture_for_mixed_cache():
    captured_at = datetime(2026, 7, 12, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    values_captured_at = captured_at - timedelta(hours=2)
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        values_captured_at=values_captured_at,
        status=AccountStatus.PARTIAL,
        five_hour=LimitWindow(
            name="5h",
            remaining=38,
            raw='{"limit_window_seconds": 18000}',
        ),
        weekly=LimitWindow(
            name="weekly",
            remaining=72,
            raw='{"limit_window_seconds": 604800}',
        ),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=captured_at + timedelta(hours=4),
    )

    assert expired.five_hour is None
    assert expired.weekly is usage.weekly
    assert expired.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_ignores_future_values_capture():
    captured_at = datetime(2026, 7, 12, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        values_captured_at=captured_at + timedelta(days=365),
        status=AccountStatus.PARTIAL,
        five_hour=LimitWindow(
            name="5h",
            remaining=38,
            raw='{"limit_window_seconds": 18000}',
        ),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=captured_at + timedelta(hours=6),
    )

    assert expired.five_hour is None
    assert expired.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_localizes_naive_reset_timestamp(monkeypatch):
    monkeypatch.setattr("codex_usage.state.LOCAL_TZ", ZoneInfo("Europe/Berlin"))
    captured_at = datetime(2026, 7, 12, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(
            name="5h",
            remaining=38,
            reset_at=datetime(2026, 7, 12, 9, 0),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=captured_at)

    assert expired.five_hour is None
    assert expired.status == AccountStatus.PARTIAL
    assert expired.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_drops_invalid_reset_timestamp():
    captured_at = datetime(2026, 7, 12, 10, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        status=AccountStatus.OK,
        five_hour=LimitWindow(name="5h", remaining=38, reset_at="invalid"),
    )

    expired = expire_reset_windows(usage, reference_at=captured_at)

    assert expired.five_hour is None
    assert expired.status == AccountStatus.PARTIAL
    assert expired.error == "cached limit window expired: 5h; refresh required"


def test_expire_reset_windows_clears_expired_blocked_state():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="blocked",
        label="Blocked",
        captured_at=reference_at - timedelta(minutes=1),
        status=AccountStatus.BLOCKED,
        error="usage limit reached: 5h, weekly",
        blocked_until=reference_at - timedelta(seconds=1),
        blocked_reason="usage limit reached: 5h, weekly",
        five_hour=LimitWindow(
            name="5h",
            remaining=0,
            reset_at=reference_at - timedelta(minutes=2),
        ),
        weekly=LimitWindow(
            name="weekly",
            remaining=0,
            reset_at=reference_at - timedelta(minutes=1),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.status == AccountStatus.PARTIAL
    assert expired.blocked_until is None
    assert expired.blocked_reason is None
    assert expired.error == "cached limit window expired: 5h, weekly; refresh required"
    assert expired.five_hour is None
    assert expired.weekly is None
    assert expired.stale is True


def test_expire_reset_windows_clears_blocked_state_with_naive_blocked_until(monkeypatch):
    monkeypatch.setattr("codex_usage.state.LOCAL_TZ", ZoneInfo("Europe/Berlin"))
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="blocked",
        label="Blocked",
        captured_at=reference_at - timedelta(minutes=1),
        status=AccountStatus.BLOCKED,
        error="usage limit reached: weekly",
        blocked_until=(reference_at - timedelta(seconds=1)).replace(tzinfo=None),
        blocked_reason="usage limit reached: weekly",
        weekly=LimitWindow(
            name="weekly",
            remaining=0,
            reset_at=reference_at - timedelta(minutes=1),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.status == AccountStatus.PARTIAL
    assert expired.blocked_until is None
    assert expired.blocked_reason is None
    assert expired.weekly is None


def test_expire_reset_windows_keeps_invalid_blocked_state_fail_closed():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="blocked",
        label="Blocked",
        captured_at=reference_at,
        status=AccountStatus.BLOCKED,
        blocked_until="invalid",
        blocked_reason="usage limit reached",
    )

    evaluated = expire_reset_windows(usage, reference_at=reference_at)

    assert evaluated is usage
    assert evaluated.status == AccountStatus.BLOCKED


def test_expire_reset_windows_keeps_blocked_state_with_valid_model_window():
    reference_at = datetime(2026, 7, 12, 9, 40, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="blocked",
        label="Blocked",
        captured_at=reference_at - timedelta(minutes=1),
        status=AccountStatus.BLOCKED,
        error="usage limit reached: weekly",
        blocked_until=reference_at - timedelta(seconds=1),
        blocked_reason="usage limit reached: weekly",
        models=(
            UsagePool(
                key="gpt-5.3-codex-spark",
                display_name="Spark",
                windows=(
                    LimitWindow(
                        name="weekly",
                        remaining=90,
                        reset_at=reference_at + timedelta(hours=1),
                    ),
                ),
            ),
        ),
    )

    expired = expire_reset_windows(usage, reference_at=reference_at)

    assert expired.status == AccountStatus.BLOCKED
    assert expired.blocked_until == usage.blocked_until
    assert expired.blocked_reason == usage.blocked_reason
    assert expired.models[0].windows == usage.models[0].windows


def test_load_usage_snapshot_ignores_invalid_json(tmp_path):
    (tmp_path / "privat.json").write_text("{not-json", encoding="utf-8")

    assert load_usage_snapshot("privat", tmp_path) is None


def test_load_usage_snapshot_ignores_group_readable_file(tmp_path):
    usage = AccountUsage(
        account_id="private",
        label="Private",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="direct",
        five_hour=LimitWindow(name="5h", remaining=90),
    )
    save_usage_snapshot(usage, tmp_path)
    path = tmp_path / "private.json"
    path.chmod(0o640)

    assert load_usage_snapshot("private", tmp_path) is None


def test_load_usage_snapshot_ignores_hard_linked_file(tmp_path):
    usage = AccountUsage(
        account_id="linked",
        label="Linked",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="direct",
        five_hour=LimitWindow(name="5h", remaining=90),
    )
    save_usage_snapshot(usage, tmp_path)
    path = tmp_path / "linked.json"
    os.link(path, tmp_path / "linked-copy.json")

    assert path.stat().st_nlink == 2
    assert load_usage_snapshot("linked", tmp_path) is None


def test_load_state_generation_rejects_hard_link(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    remove_account_state("generation")
    path = tmp_path / "data" / "codex-usage" / "generations" / "generation.json"
    os.link(path, path.with_name("generation-copy.json"))

    with pytest.raises(ValueError, match="state generation"):
        load_state_generation("generation")


def test_load_usage_snapshot_ignores_deeply_nested_json(tmp_path):
    nested_json = "[" * 2_000 + "]" * 2_000
    (tmp_path / "privat.json").write_text(nested_json, encoding="utf-8")

    assert load_usage_snapshot("privat", tmp_path) is None


def test_remove_account_state_deletes_current_snapshot_and_debug(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
        weekly=LimitWindow(name="weekly", remaining=34),
    )
    save_current_usage(usage)
    save_usage_snapshot(usage)
    debug_dir = tmp_path / "data" / "codex-usage" / "debug"
    debug_dir.mkdir(parents=True, mode=0o700)
    (debug_dir / "privat-last-ingest.json").write_text("{}", encoding="utf-8")

    remove_account_state("privat")

    assert not (tmp_path / "data" / "codex-usage" / "current" / "privat.json").exists()
    assert not (tmp_path / "data" / "codex-usage" / "snapshots" / "privat.json").exists()
    assert not (debug_dir / "privat-last-ingest.json").exists()


@pytest.mark.parametrize(
    ("changes", "retained", "fresh_until"),
    (
        ({}, True, "2026-12-03T10:15:00Z"),
        ({"model_capability_catalog": ()}, False, "2026-12-03T10:15:00Z"),
        ({"model_capability_probe": "gpt-6-luna"}, False, "2026-12-03T10:15:00Z"),
        ({"backend_account_id": "test-reactivated"}, False, "2026-12-03T10:15:00Z"),
        ({"stale": True}, False, "2026-12-03T10:15:00Z"),
        ({"captured_at": datetime(2026, 12, 3, 10, 15, tzinfo=UTC)}, False, "2026-12-03T10:15:00Z"),
        ({"captured_at": datetime(2026, 12, 3, 10, 45, tzinfo=UTC)}, True, "2026-12-03T11:00:00Z"),
        ({"captured_at": datetime(2026, 12, 3, 11, 0, tzinfo=UTC)}, False, "2026-12-03T11:00:00Z"),
    ),
)
def test_current_save_keeps_only_fresh_observations_for_the_same_visible_model(
    tmp_path, changes, retained, fresh_until
):
    observed = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    entry = {
        "account_id": "test-account",
        "model_id": "gpt-6-luna",
        "runner_id": "codex_cli",
        "catalog_observed_at": "2026-12-03T10:00:00Z",
        "catalog_fresh_until": fresh_until,
        "catalog_visible": True,
        "meter_visible": True,
        "runner_invocable": True,
        "supported_in_api": True,
    }
    original = AccountUsage(
        account_id="test-account",
        label="Test",
        captured_at=observed,
        backend_configured="app-server",
        backend_used="app-server",
        backend_account_id="test-backend",
        weekly=LimitWindow(name="weekly", percent=75, duration_seconds=604_800),
        model_capability_observations=(entry,),
    )
    current = tmp_path / "current"
    path = state_module.save_current_usage(original, current)
    following = replace(
        original,
        **{
            "captured_at": observed + timedelta(minutes=5),
            "model_capability_observations": (),
            "model_capability_catalog": ("gpt-6-luna",),
            **changes,
        },
    )
    state_module.save_current_usage(following, current)
    assert json.loads(path.read_bytes()).get("model_capability_observations", []) == (
        [entry] if retained else []
    )


def test_current_writer_and_remover_share_one_source_then_account_order(
    tmp_path,
    monkeypatch,
):
    """Would time out cyclically if removal acquired Account before Source.

    The two child processes use the real state APIs, account flock and
    Source flock. Their test-only barriers make the old inverse order visible:
    the writer owns Source when the remover owns Account. A correct remover
    waits at Source before Account, then observes the writer's completed state
    and serially removes it without changing the independent evidence pointer.
    """
    data_home = tmp_path / "data"
    data_home.mkdir(mode=0o700)
    data_home.chmod(0o700)
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    integration = data_home / "codex-usage" / "integration"
    integration.mkdir(parents=True, mode=0o700)
    integration.chmod(0o700)
    pointer = integration / "current.json"
    pointer_before = b"independent-evidence-pointer"
    pointer.write_bytes(pointer_before)
    pointer.chmod(0o600)

    context = multiprocessing.get_context("fork")
    source_held = context.Event()
    remover_account_held = context.Event()
    results = context.Queue()
    writer = context.Process(
        target=_save_current_after_source_lock_in_process,
        args=(str(data_home), source_held, remover_account_held, results),
    )
    remover = context.Process(
        target=_remove_account_state_in_process,
        args=(str(data_home), remover_account_held, results),
    )
    try:
        writer.start()
        assert source_held.wait(5), "writer did not reach the source-before-account seam"
        remover.start()
        writer.join(10)
        remover.join(10)
        assert not writer.is_alive(), "writer did not complete"
        assert not remover.is_alive(), "remover did not complete"
        assert writer.exitcode == 0
        assert remover.exitcode == 0
        outcomes = sorted((results.get(timeout=2), results.get(timeout=2)))
    finally:
        for process in (writer, remover):
            if process.is_alive():
                process.terminate()
                process.join(5)

    assert outcomes[0][:2] == ("remover", "ok")
    assert outcomes[1][:2] == ("writer", "ok")
    assert not (data_home / "codex-usage" / "current" / "interleaving.json").exists()
    assert load_state_generation("interleaving") == 1
    assert pointer.read_bytes() == pointer_before


def test_remove_account_state_rejects_hardlinked_current_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="linked",
        label="Linked",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
    )
    save_current_usage(usage)
    current_path = tmp_path / "data" / "codex-usage" / "current" / "linked.json"
    hardlink_path = tmp_path / "linked-copy.json"
    os.link(current_path, hardlink_path)

    with pytest.raises(ValueError, match="hard-linked"):
        remove_account_state("linked")

    assert current_path.exists()
    assert hardlink_path.exists()


def test_state_transaction_cleanup_rejects_unexpected_directory(tmp_path):
    transaction = tmp_path / "transaction"
    transaction.mkdir(mode=0o700)
    nested = transaction / "unexpected"
    nested.mkdir(mode=0o700)
    sentinel = nested / "sentinel"
    sentinel.write_text("keep", encoding="utf-8")

    with pytest.raises(ValueError, match="unexpected state transaction entry"):
        _remove_state_transaction_dir(transaction)

    assert sentinel.exists()


def test_state_transaction_cleanup_rejects_symlink_directory_without_touching_target(
    tmp_path,
):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    sentinel = outside / "sentinel"
    sentinel.write_text("keep", encoding="utf-8")
    transaction = tmp_path / "transaction"
    transaction.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="transaction directory"):
        _remove_state_transaction_dir(transaction)

    assert sentinel.exists()


def test_state_transaction_cleanup_validates_before_deleting_backups(tmp_path, monkeypatch):
    transaction = tmp_path / "transaction"
    transaction.mkdir(mode=0o700)
    backup = transaction / "00-privat.json"
    backup.write_text("backup", encoding="utf-8")
    unexpected = transaction / "unexpected"
    unexpected.mkdir(mode=0o700)
    sentinel = unexpected / "sentinel"
    sentinel.write_text("keep", encoding="utf-8")
    original_iterdir = Path.iterdir

    def ordered_iterdir(path):
        if path == transaction:
            return iter((backup, unexpected))
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", ordered_iterdir)

    with pytest.raises(ValueError, match="unexpected state transaction entry"):
        _remove_state_transaction_dir(transaction)

    assert backup.exists()
    assert sentinel.exists()


def test_state_transaction_cleanup_rejects_too_many_entries(tmp_path, monkeypatch):
    transaction = tmp_path / "transaction"
    transaction.mkdir(mode=0o700)
    files = []
    for index in range(3):
        path = transaction / f"{index:02d}-backup"
        path.write_text("backup", encoding="utf-8")
        files.append(path)
    monkeypatch.setattr("codex_usage.state.MAX_STATE_TRANSACTION_ENTRIES", 2)

    with pytest.raises(ValueError, match="too many state transaction entries"):
        _remove_state_transaction_dir(transaction)

    assert all(path.exists() for path in files)


def test_remove_account_state_reuses_held_account_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
    )
    save_current_usage(usage)
    assert load_current_usage("privat") is not None

    with account_lock("privat"):
        remove_account_state("privat", lock_held=True)

    assert load_current_usage("privat") is None


def test_remove_account_state_deferred_transaction_can_rollback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
    )
    save_current_usage(usage)
    state_path = tmp_path / "data" / "codex-usage" / "current" / "privat.json"
    before = state_path.read_bytes()

    with source_lock(default_state_dir(), create_root=True):
        with account_lock("privat"):
            transaction = remove_account_state(
                "privat",
                lock_held=True,
                defer_commit=True,
            )
            assert transaction is not None
            assert not state_path.exists()
            transaction.rollback()

    assert state_path.read_bytes() == before


def test_state_rollback_preserves_backup_when_restore_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
    )
    save_current_usage(usage)
    save_usage_snapshot(usage)

    with source_lock(default_state_dir(), create_root=True):
        with account_lock("privat"):
            transaction = remove_account_state(
                "privat",
                lock_held=True,
                defer_commit=True,
            )
            assert transaction is not None
            failed_path, failed_backup = transaction.moved[0]
            restored_path, _ = transaction.moved[1]
            transaction_dir = transaction.transaction_dir
            original_rename = Path.rename

            def fail_one_restore(path, target):
                if path == failed_backup:
                    raise OSError("backup restore failed")
                return original_rename(path, target)

            monkeypatch.setattr(Path, "rename", fail_one_restore)

            with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed"):
                transaction.rollback()

    assert transaction_dir is not None
    assert transaction_dir.is_dir()
    assert failed_backup.is_file()
    assert not failed_path.exists()
    assert restored_path.is_file()


def test_state_early_rollback_preserves_backup_when_restore_fails(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
    )
    save_current_usage(usage)
    save_usage_snapshot(usage)
    original_rename = Path.rename
    failed_backups: list[Path] = []

    def fail_one_restore(path, target):
        if ".privat.state-delete-" in path.parent.name and not failed_backups:
            failed_backups.append(path)
            raise OSError("early backup restore failed")
        return original_rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_one_restore)
    monkeypatch.setattr(
        "codex_usage.state._increment_state_generation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("generation write failed")
        ),
    )

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed"):
        remove_account_state("privat")

    assert len(failed_backups) == 1
    failed_backup = failed_backups[0]
    assert failed_backup.parent.is_dir()
    assert failed_backup.is_file()


def test_remove_account_state_deferred_transaction_can_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    save_current_usage(
        AccountUsage(
            account_id="privat",
            label="Privat",
            captured_at=datetime.now(UTC),
            five_hour=LimitWindow(name="5h", remaining=12),
        )
    )

    with source_lock(default_state_dir(), create_root=True):
        with account_lock("privat"):
            transaction = remove_account_state(
                "privat",
                lock_held=True,
                defer_commit=True,
            )
            assert transaction is not None
            transaction.commit()

    assert load_current_usage("privat") is None


def test_remove_account_state_rolls_back_when_later_file_removal_fails(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
        weekly=LimitWindow(name="weekly", remaining=34),
    )
    save_current_usage(usage)
    save_usage_snapshot(usage)
    state_root = tmp_path / "data" / "codex-usage"
    debug_dir = state_root / "debug"
    debug_dir.mkdir(parents=True, mode=0o700)
    (debug_dir / "privat-last-ingest.json").write_text("{}", encoding="utf-8")
    current_path = state_root / "current" / "privat.json"
    snapshot_path = state_root / "snapshots" / "privat.json"
    debug_path = debug_dir / "privat-last-ingest.json"
    originals = {
        path: path.read_bytes() for path in (current_path, snapshot_path, debug_path)
    }
    generation = load_state_generation("privat")
    original_rename = Path.rename

    def fail_current_rename(path, target):
        if path == current_path:
            raise OSError("current removal staging failed")
        return original_rename(path, target)

    monkeypatch.setattr(Path, "rename", fail_current_rename)

    with pytest.raises(OSError, match="current removal staging failed"):
        remove_account_state("privat")

    assert {path: path.read_bytes() for path in originals} == originals
    assert load_state_generation("privat") == generation


def test_remove_account_state_keeps_files_when_generation_invalidation_fails(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
    )
    save_current_usage(usage)
    save_usage_snapshot(usage)

    def fail_generation(*_args, **_kwargs):
        raise OSError("generation write failed")

    monkeypatch.setattr("codex_usage.state._increment_state_generation", fail_generation)

    with pytest.raises(OSError, match="generation write failed"):
        remove_account_state("privat")

    assert (tmp_path / "data" / "codex-usage" / "current" / "privat.json").exists()
    assert (tmp_path / "data" / "codex-usage" / "snapshots" / "privat.json").exists()


def test_remove_account_state_fails_closed_when_generation_directory_cannot_be_secured(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        five_hour=LimitWindow(name="5h", remaining=12),
    )
    save_current_usage(usage)
    save_usage_snapshot(usage)
    generation_dir = tmp_path / "data" / "codex-usage" / "generations"
    original_fchmod = os.fchmod

    def fail_generation_fchmod(fd, mode):
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path == generation_dir:
            raise OSError("simulated generation chmod failure")
        return original_fchmod(fd, mode)

    monkeypatch.setattr("codex_usage.private_io.os.fchmod", fail_generation_fchmod)

    with pytest.raises(ValueError, match="secure state generation directory"):
        remove_account_state("privat")

    assert (tmp_path / "data" / "codex-usage" / "current" / "privat.json").exists()
    assert (tmp_path / "data" / "codex-usage" / "snapshots" / "privat.json").exists()


def test_stale_state_generation_cannot_recreate_removed_account_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    captured_at = datetime(2026, 7, 12, 12, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    generation = load_state_generation("race")
    usage = AccountUsage(
        account_id="race",
        label="Race",
        captured_at=captured_at,
        backend_configured="direct",
        backend_used="direct",
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
        state_generation=generation,
    )
    save_current_usage(usage)
    save_usage_snapshot(usage)

    remove_account_state("race")

    assert load_state_generation("race") == generation + 1
    save_current_usage(usage)
    save_usage_snapshot(usage)
    assert load_current_usage("race") is None
    assert load_usage_snapshot("race") is None

    fresh = replace(
        usage,
        captured_at=captured_at + timedelta(minutes=5),
        state_generation=load_state_generation("race"),
    )
    save_current_usage(fresh)
    save_usage_snapshot(fresh)
    assert load_current_usage("race") == fresh
    assert load_usage_snapshot("race") == fresh


@pytest.mark.parametrize("malformed_window", ([], "not-an-object", 42))
def test_load_usage_snapshot_ignores_malformed_window_shape(tmp_path, malformed_window):
    payload = {
        "account": "partial",
        "label": "Partial",
        "captured_at": "2026-06-08T04:20:00+02:00",
        "status": "partial",
        "five_hour": malformed_window,
        "weekly": {"name": "weekly", "remaining": 55},
    }
    _write_trusted_snapshot(tmp_path / "partial.json", payload)

    loaded = load_usage_snapshot("partial", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is None
    assert loaded.weekly is not None
    assert loaded.weekly.remaining == 55


@pytest.mark.parametrize("malformed_window", ([], "not-an-object", 42))
def test_load_usage_snapshot_marks_non_object_window_shape_stale(
    malformed_window,
):
    loaded = usage_from_dict(
        {
            "account": "malformed-window",
            "label": "Malformed window",
            "captured_at": "2026-06-08T04:20:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": False,
            "five_hour": malformed_window,
            "weekly": {"name": "weekly", "remaining": 55},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.cache_invalidated is False
    assert loaded.five_hour is None
    assert loaded.weekly is not None and loaded.weekly.remaining == 55
    assert loaded.error == "invalid cached limit window slot: five_hour"


def test_load_usage_snapshot_marks_malformed_main_pool_stale():
    loaded = usage_from_dict(
        {
            "account": "malformed-main",
            "label": "Malformed main",
            "captured_at": "2026-06-08T04:20:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": False,
            "main": [],
            "five_hour": {"name": "5h", "remaining": 97},
            "weekly": {"name": "weekly", "remaining": 55},
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.cache_invalidated is True
    assert loaded.five_hour is None
    assert loaded.weekly is None
    assert loaded.main is None
    assert loaded.error == "invalid cached usage pool: main"


@pytest.mark.parametrize(
    "windows",
    [
        [{"name": "unknown", "remaining": 90}],
        [
            {"name": "weekly", "remaining": 90},
            {"name": "w", "remaining": 80},
        ],
    ],
)
def test_usage_state_disables_pool_with_invalid_window_identity(windows):
    loaded = usage_from_dict(
        {
            "account": "invalid-window-identity",
            "label": "Invalid window identity",
            "captured_at": "2026-07-16T04:20:00+02:00",
            "status": "partial",
            "stale": False,
            "cache_invalidated": False,
            "five_hour": {"name": "5h", "remaining": 97},
            "weekly": {"name": "weekly", "remaining": 55},
            "main": {
                "key": "main",
                "available": True,
                "windows": windows,
                "exhausted": True,
                "availability_sources": ["usage"],
            },
        }
    )

    assert loaded.main is not None
    assert loaded.main.available is False
    assert loaded.five_hour is not None
    assert loaded.weekly is not None


@pytest.mark.parametrize(
    "malformed_models",
    ([], None, {"gpt-5.3-codex-spark": []}),
)
def test_load_usage_snapshot_invalidates_malformed_model_pools(malformed_models):
    loaded = usage_from_dict(
        {
            "account": "malformed-models",
            "label": "Malformed models",
            "captured_at": "2026-06-08T04:20:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": False,
            "main": {
                "key": "main",
                "display_name": "Codex",
                "available": True,
                "windows": [
                    {"name": "5h", "remaining": 97, "duration_seconds": 18000},
                    {
                        "name": "weekly",
                        "remaining": 55,
                        "duration_seconds": 604800,
                    },
                ],
            },
            "models": malformed_models,
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.cache_invalidated is True
    assert loaded.five_hour is None
    assert loaded.weekly is None
    assert loaded.main is None
    assert loaded.models == ()
    assert loaded.error == "invalid cached model pools: models"


def test_load_usage_snapshot_rejects_case_ambiguous_model_pools():
    pool = {
        "key": "gpt-5.3-codex-spark",
        "display_name": "Spark",
        "available": True,
        "windows": [{"name": "weekly", "remaining": 90, "duration_seconds": 604800}],
        "exhausted": False,
    }
    loaded = usage_from_dict(
        {
            "account": "ambiguous-models",
            "label": "Ambiguous models",
            "captured_at": "2026-06-08T04:20:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": False,
            "main": {
                "key": "main",
                "display_name": "Codex",
                "available": True,
                "windows": [
                    {"name": "weekly", "remaining": 80, "duration_seconds": 604800}
                ],
            },
            "models": {
                "gpt-5.3-codex-spark": pool,
                "GPT-5.3-CODEX-SPARK": {
                    **pool,
                    "key": "GPT-5.3-CODEX-SPARK",
                },
            },
        }
    )

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.cache_invalidated is True
    assert loaded.main is None
    assert loaded.models == ()
    assert loaded.error == "invalid cached model pools: models"


def test_load_usage_snapshot_drops_window_stored_in_wrong_slot(tmp_path):
    payload = {
        "account": "wrong-slot",
        "label": "Wrong Slot",
        "captured_at": "2026-06-08T04:20:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {
            "name": "weekly",
            "remaining": 17,
            "reset_at": "2026-06-15T04:20:00+02:00",
        },
        "weekly": {"name": "weekly", "remaining": 55},
    }
    _write_trusted_snapshot(tmp_path / "wrong-slot.json", payload)

    loaded = load_usage_snapshot("wrong-slot", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is None
    assert loaded.weekly is not None and loaded.weekly.remaining == 55
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit window slot: five_hour"


def test_load_usage_snapshot_drops_conflicting_window_name_and_duration():
    loaded = usage_from_dict(
        {
            "account": "conflicting-window",
            "label": "Conflicting Window",
            "captured_at": "2026-06-08T04:20:00+02:00",
            "status": "ok",
            "stale": False,
            "cache_invalidated": False,
            "five_hour": {
                "name": "30d",
                "duration_seconds": 18000,
                "remaining": 17,
            },
            "weekly": {"name": "weekly", "remaining": 55},
        }
    )

    assert loaded.five_hour is None
    assert loaded.weekly is not None and loaded.weekly.remaining == 55
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit window slot: five_hour"


def test_load_usage_snapshot_rejects_boolean_window_numbers(tmp_path):
    payload = {
        "account": "boolean-values",
        "label": "Boolean values",
        "captured_at": "2026-06-08T04:20:00+02:00",
        "status": "partial",
        "five_hour": {
            "name": "5h",
            "used": False,
            "limit": True,
            "remaining": True,
            "percent": False,
        },
    }
    _write_trusted_snapshot(tmp_path / "boolean-values.json", payload)

    loaded = load_usage_snapshot("boolean-values", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.used is None
    assert loaded.five_hour.limit is None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.percent is None


def test_load_usage_snapshot_ignores_integer_overflow_in_window_number(tmp_path):
    payload = {
        "account": "overflow-values",
        "label": "Overflow values",
        "captured_at": "2026-06-08T04:20:00+02:00",
        "status": "partial",
        "five_hour": {
            "name": "5h",
            "used": 10**309,
        },
        "weekly": {
            "name": "weekly",
            "remaining": 55,
        },
    }
    _write_trusted_snapshot(tmp_path / "overflow-values.json", payload)

    loaded = load_usage_snapshot("overflow-values", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.used is None
    assert loaded.weekly is not None and loaded.weekly.remaining == 55


def test_load_usage_snapshot_drops_denominatorless_absolute_remaining(tmp_path):
    payload = {
        "account": "absolute-remaining",
        "label": "Absolute remaining",
        "captured_at": "2026-06-08T04:20:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "remaining": 690},
        "weekly": {"name": "weekly", "remaining": 55},
    }
    _write_trusted_snapshot(tmp_path / "absolute-remaining.json", payload)

    loaded = load_usage_snapshot("absolute-remaining", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"
    assert loaded.weekly is not None and loaded.weekly.remaining == 55


@pytest.mark.parametrize("remaining", [0, 50, 690])
def test_load_usage_snapshot_discards_unqualified_remaining_with_non_positive_limit(
    tmp_path,
    remaining,
):
    payload = {
        "account": "invalid-zero-limit",
        "label": "Invalid zero limit",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {
            "name": "5h",
            "used": 0,
            "limit": 0,
            "remaining": remaining,
        },
    }
    _write_trusted_snapshot(tmp_path / "invalid-zero-limit.json", payload)

    loaded = load_usage_snapshot("invalid-zero-limit", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.used is None
    assert loaded.five_hour.limit is None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.percent is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


def test_load_usage_snapshot_preserves_explicit_percent_with_non_positive_limit(
    tmp_path,
):
    payload = {
        "account": "explicit-zero-limit-percent",
        "label": "Explicit zero limit percent",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {
            "name": "5h",
            "used": 0,
            "limit": 0,
            "remaining": 690,
            "percent": 69,
        },
    }
    _write_trusted_snapshot(tmp_path / "explicit-zero-limit-percent.json", payload)

    loaded = load_usage_snapshot("explicit-zero-limit-percent", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.used is None
    assert loaded.five_hour.limit is None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.percent == 69
    assert loaded.status == AccountStatus.OK


def test_load_usage_snapshot_marks_negative_remaining_beside_explicit_percent_stale(
    tmp_path,
):
    payload = {
        "account": "negative-remaining-with-percent",
        "label": "Negative remaining with percent",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {
            "name": "5h",
            "limit": 0,
            "remaining": -1,
            "percent": 50,
        },
    }
    _write_trusted_snapshot(
        tmp_path / "negative-remaining-with-percent.json",
        payload,
    )

    loaded = load_usage_snapshot("negative-remaining-with-percent", tmp_path)

    assert loaded is not None
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.error == "invalid cached limit value: five_hour"


def test_load_usage_snapshot_discards_standalone_non_positive_limit(tmp_path):
    payload = {
        "account": "standalone-zero-limit",
        "label": "Standalone zero limit",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "limit": 0, "remaining": 50},
    }
    _write_trusted_snapshot(tmp_path / "standalone-zero-limit.json", payload)

    loaded = load_usage_snapshot("standalone-zero-limit", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.used is None
    assert loaded.five_hour.limit is None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.percent is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


@pytest.mark.parametrize("percent", [-1, 101, 690])
def test_load_usage_snapshot_discards_out_of_range_percent(percent, tmp_path):
    payload = {
        "account": "invalid-percent",
        "label": "Invalid percent",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "percent": percent},
    }
    _write_trusted_snapshot(tmp_path / "invalid-percent.json", payload)

    loaded = load_usage_snapshot("invalid-percent", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.percent is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


def test_load_usage_snapshot_marks_invalid_percent_beside_remaining_stale(tmp_path):
    payload = {
        "account": "invalid-percent-with-remaining",
        "label": "Invalid percent with remaining",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "remaining": 97, "percent": 101},
    }
    _write_trusted_snapshot(
        tmp_path / "invalid-percent-with-remaining.json",
        payload,
    )

    loaded = load_usage_snapshot("invalid-percent-with-remaining", tmp_path)

    assert loaded is not None
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.error == "invalid cached limit value: five_hour"


def test_load_usage_snapshot_discards_valid_values_beside_invalid_numeric_field(tmp_path):
    payload = {
        "account": "invalid-numeric",
        "label": "Invalid numeric",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {
            "name": "5h",
            "remaining": 97,
            "percent": "NaN",
        },
    }
    _write_trusted_snapshot(tmp_path / "invalid-numeric.json", payload)

    loaded = load_usage_snapshot("invalid-numeric", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.percent is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


@pytest.mark.parametrize("field", ["allowed", "limit_reached", "exhausted"])
def test_load_usage_snapshot_disables_pool_with_invalid_control_flag(tmp_path, field):
    pool = {
        "key": "gpt-5.3-codex-spark",
        "display_name": "Spark",
        "available": True,
        "windows": [
            {
                "name": "weekly",
                "remaining": 90,
                "duration_seconds": 604800,
            }
        ],
        "exhausted": False,
        field: "false",
    }
    payload = {
        "account": "invalid-pool-flag",
        "label": "Invalid pool flag",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "models": {"gpt-5.3-codex-spark": pool},
    }
    _write_trusted_snapshot(tmp_path / "invalid-pool-flag.json", payload)

    loaded = load_usage_snapshot("invalid-pool-flag", tmp_path)

    assert loaded is not None
    spark = loaded.model_pool("gpt-5.3-codex-spark")
    assert spark is not None
    assert spark.available is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True


@pytest.mark.parametrize(
    "sources",
    [
        None,
        "rate_limits",
        [""],
        ["rate_limits", 42],
        ["rate_limits"] * 9,
    ],
)
def test_load_usage_snapshot_rejects_malformed_pool_sources(tmp_path, sources):
    payload = {
        "account": "invalid-pool-sources",
        "label": "Invalid pool sources",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "models": {
            "gpt-5.3-codex-spark": {
                "key": "gpt-5.3-codex-spark",
                "display_name": "Spark",
                "available": True,
                "windows": [
                    {
                        "name": "weekly",
                        "remaining": 90,
                        "duration_seconds": 604800,
                    }
                ],
                "exhausted": False,
                "availability_sources": sources,
            }
        },
    }
    _write_trusted_snapshot(tmp_path / "invalid-pool-sources.json", payload)

    loaded = load_usage_snapshot("invalid-pool-sources", tmp_path)

    assert loaded is not None
    assert loaded.models == ()
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True
    assert loaded.error == "invalid cached model pools: models"


@pytest.mark.parametrize("field", ["label", "window_name", "pool_display_name"])
def test_load_usage_snapshot_rejects_non_string_snapshot_text(tmp_path, field):
    payload = {
        "account": "invalid-snapshot-text",
        "label": "Invalid snapshot text",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "backend_configured": "direct",
        "backend_used": "direct",
        "backend_user_id": "user-test",
        "backend_account_id": "account-test",
        "five_hour": {"name": "5h", "remaining": 90},
        "weekly": {"name": "weekly", "remaining": 80},
        "models": {
            "gpt-5.3-codex-spark": {
                "key": "gpt-5.3-codex-spark",
                "display_name": "Spark",
                "available": True,
                "windows": [
                    {
                        "name": "weekly",
                        "remaining": 70,
                        "duration_seconds": 604800,
                    }
                ],
                "exhausted": False,
                "availability_sources": ["rate_limits"],
            }
        },
    }
    if field == "label":
        payload["label"] = 0
    elif field == "window_name":
        payload["five_hour"]["name"] = {}
    else:
        payload["models"]["gpt-5.3-codex-spark"]["display_name"] = []
    _write_trusted_snapshot(tmp_path / "invalid-snapshot-text.json", payload)

    assert load_usage_snapshot("invalid-snapshot-text", tmp_path) is None


@pytest.mark.parametrize("value", [0, False, [], {}])
def test_load_usage_snapshot_rejects_non_string_reset_timestamp(tmp_path, value):
    payload = {
        "account": "invalid-reset-type",
        "label": "Invalid reset type",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "backend_configured": "direct",
        "backend_used": "direct",
        "backend_user_id": "user-test",
        "backend_account_id": "account-test",
        "five_hour": {"name": "5h", "remaining": 90, "reset_at": value},
        "weekly": {"name": "weekly", "remaining": 80},
    }
    _write_trusted_snapshot(tmp_path / "invalid-reset-type.json", payload)

    assert load_usage_snapshot("invalid-reset-type", tmp_path) is None


def test_load_usage_snapshot_rejects_normalized_window_source(tmp_path):
    payload = {
        "account": "invalid-window-source",
        "label": "Invalid window source",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "backend_configured": "direct",
        "backend_used": "direct",
        "five_hour": {
            "name": "5h",
            "remaining": 100,
            "source": " inferred:inactive-five-hour:direct",
        },
    }
    _write_trusted_snapshot(tmp_path / "invalid-window-source.json", payload)

    assert load_usage_snapshot("invalid-window-source", tmp_path) is None


def test_inferred_inactive_five_hour_marker_requires_known_backend():
    window = LimitWindow(
        name="5h",
        remaining=100,
        source="inferred:inactive-five-hour:unknown",
    )

    assert _is_inferred_inactive_five_hour(window) is False


@pytest.mark.parametrize(
    "source_urls",
    ["https://example.test", ["https://ok", 7], ["https://ok"] * 21],
)
def test_load_usage_snapshot_rejects_malformed_source_urls(tmp_path, source_urls):
    payload = {
        "account": "invalid-source-urls",
        "label": "Invalid source URLs",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "backend_configured": "direct",
        "backend_used": "direct",
        "backend_user_id": "user-test",
        "backend_account_id": "account-test",
        "five_hour": {"name": "5h", "remaining": 90},
        "weekly": {"name": "weekly", "remaining": 80},
        "source_urls": source_urls,
    }
    _write_trusted_snapshot(tmp_path / "invalid-source-urls.json", payload)

    assert load_usage_snapshot("invalid-source-urls", tmp_path) is None


def test_load_usage_snapshot_honors_exhausted_pool_flag(tmp_path):
    payload = {
        "account": "exhausted-pool",
        "label": "Exhausted pool",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "models": {
            "gpt-5.3-codex-spark": {
                "key": "gpt-5.3-codex-spark",
                "display_name": "Spark",
                "available": True,
                "exhausted": True,
                "windows": [
                    {"name": "weekly", "remaining": 90, "duration_seconds": 604800}
                ],
            }
        },
    }
    _write_trusted_snapshot(tmp_path / "exhausted-pool.json", payload)

    loaded = load_usage_snapshot("exhausted-pool", tmp_path)

    assert loaded is not None
    spark = loaded.model_pool("gpt-5.3-codex-spark")
    assert spark is not None
    assert spark.available is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True


def test_load_usage_snapshot_rejects_numeric_string_values(tmp_path):
    payload = {
        "account": "numeric-string",
        "label": "Numeric string",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "remaining": "90"},
    }
    _write_trusted_snapshot(tmp_path / "numeric-string.json", payload)

    loaded = load_usage_snapshot("numeric-string", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


def test_load_usage_snapshot_discards_values_with_invalid_values_timestamp(tmp_path):
    captured = datetime(2026, 7, 13, 18, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    payload = AccountUsage(
        account_id="invalid-values-timestamp",
        label="Invalid values timestamp",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(LimitWindow(name="weekly", remaining=90),),
        ),
        values_captured_at=captured,
    ).as_dict()
    payload["values_captured_at"] = "not-a-timestamp"

    loaded = usage_from_dict(payload)

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True
    assert loaded.stale is True
    assert loaded.five_hour is None
    assert loaded.weekly is None
    assert loaded.main is None
    assert loaded.models == ()
    assert loaded.error == "invalid cached values timestamp"


def test_load_usage_snapshot_discards_negative_used(tmp_path):
    payload = {
        "account": "negative-used",
        "label": "Negative used",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {
            "name": "5h",
            "used": -1,
            "limit": 100,
            "remaining": 80,
            "percent": 97,
        },
    }
    _write_trusted_snapshot(tmp_path / "negative-used.json", payload)

    loaded = load_usage_snapshot("negative-used", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.used is None
    assert loaded.five_hour.limit == 100
    assert loaded.five_hour.percent is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


def test_load_usage_snapshot_rejects_negative_remaining(tmp_path):
    payload = {
        "account": "negative-remaining",
        "label": "Negative remaining",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "limit": 100, "remaining": -1},
    }
    _write_trusted_snapshot(tmp_path / "negative-remaining.json", payload)

    loaded = load_usage_snapshot("negative-remaining", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


@pytest.mark.parametrize(
    "remaining",
    [-1, 101, 120],
)
def test_load_usage_snapshot_rejects_remaining_conflicts_with_percent(
    tmp_path,
    remaining,
):
    payload = {
        "account": "invalid-remaining-percent",
        "label": "Invalid remaining percent",
        "captured_at": "2026-07-13T18:00:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {
            "name": "5h",
            "used": 20,
            "limit": 100,
            "remaining": remaining,
            "percent": 97,
        },
    }
    _write_trusted_snapshot(tmp_path / "invalid-remaining-percent.json", payload)

    loaded = load_usage_snapshot("invalid-remaining-percent", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.used is None
    assert loaded.five_hour.limit == 100
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.percent is None
    assert loaded.five_hour.has_usage_value is False
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.error == "invalid cached limit value: five_hour"


def test_load_usage_snapshot_keeps_percent_when_absolute_remaining_is_ambiguous(tmp_path):
    payload = {
        "account": "percent-remaining",
        "label": "Percent remaining",
        "captured_at": "2026-06-08T04:20:00+02:00",
        "status": "ok",
        "stale": False,
        "cache_invalidated": False,
        "five_hour": {"name": "5h", "remaining": 690, "percent": 69},
    }
    _write_trusted_snapshot(tmp_path / "percent-remaining.json", payload)

    loaded = load_usage_snapshot("percent-remaining", tmp_path)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining is None
    assert loaded.five_hour.percent == 69
    assert loaded.status == AccountStatus.OK


def test_load_usage_snapshot_ignores_symlink(tmp_path):
    target = tmp_path / "target.json"
    target.write_text(
        """
{
  "account": "privat",
  "label": "Privat",
  "captured_at": "2026-06-08T04:20:00+02:00",
  "status": "ok"
}
""",
        encoding="utf-8",
    )
    (tmp_path / "privat.json").symlink_to(target)

    assert load_usage_snapshot("privat", tmp_path) is None


def test_save_usage_snapshot_rejects_unsafe_account_id(tmp_path):
    snapshot_dir = tmp_path / "snapshots"
    usage = AccountUsage(
        account_id="../escape",
        label="Escape",
        captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin")),
    )

    with pytest.raises(ValueError, match="account id"):
        save_usage_snapshot(usage, snapshot_dir)

    assert not (tmp_path / "escape.json").exists()


def test_save_usage_snapshot_rejects_symlinked_data_home(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    data_home = tmp_path / "data-home"
    data_home.symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin")),
    )

    with pytest.raises(ValueError, match="symlink ancestors"):
        save_usage_snapshot(usage)

    assert not (outside / "codex-usage").exists()


def test_save_and_load_usage_snapshot_preserves_blocked_state(tmp_path):
    snapshot_dir = tmp_path / "snapshots"
    blocked_until = datetime(2026, 6, 8, 6, 50, tzinfo=ZoneInfo("Europe/Berlin"))
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin")),
        status=AccountStatus.BLOCKED,
        error="usage limit reached",
        blocked_until=blocked_until,
        blocked_reason="usage limit reached: weekly",
        auth_last_refresh=datetime(2026, 7, 9, 23, 17, tzinfo=ZoneInfo("Europe/Berlin")),
        auth_access_expires_at=datetime(2026, 7, 19, 23, 17, tzinfo=ZoneInfo("Europe/Berlin")),
    )

    path = save_usage_snapshot(usage, snapshot_dir)
    loaded = load_usage_snapshot("privat", snapshot_dir)

    assert path.name == "privat.json"
    assert loaded is not None
    assert loaded.status == AccountStatus.BLOCKED
    assert loaded.blocked_until == blocked_until
    assert loaded.blocked_reason == "usage limit reached: weekly"
    assert loaded.auth_last_refresh == datetime(
        2026, 7, 9, 23, 17, tzinfo=ZoneInfo("Europe/Berlin")
    )
    assert loaded.auth_access_expires_at == datetime(
        2026, 7, 19, 23, 17, tzinfo=ZoneInfo("Europe/Berlin")
    )


def test_load_legacy_snapshot_localizes_naive_datetimes(tmp_path):
    payload = {
        "account": "legacy",
        "label": "Legacy",
        "captured_at": "2099-06-08T04:20:00",
        "status": "blocked",
        "backend_configured": "direct",
        "backend_used": "direct",
        "blocked_until": "2099-06-08T06:50:00",
        "five_hour": {
            "name": "5h",
            "remaining": 0,
            "reset_at": "2099-06-08T05:05:00",
        },
        "auth_last_refresh": "2099-06-07T23:17:00",
    }
    (tmp_path / "legacy.json").write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / "legacy.json").chmod(0o600)

    loaded = load_usage_snapshot("legacy", tmp_path)

    assert loaded is not None
    assert loaded.captured_at.tzinfo is not None
    assert loaded.captured_at.utcoffset() is not None
    assert loaded.blocked_until is not None
    assert loaded.blocked_until.tzinfo is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.reset_at is not None
    assert loaded.five_hour.reset_at.tzinfo is not None
    assert loaded.auth_last_refresh is not None
    assert loaded.auth_last_refresh.tzinfo is not None


def test_login_required_status_does_not_restore_last_success_values(tmp_path):
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current_dir = tmp_path / "current"
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.LOGIN_REQUIRED,
        error="token expired",
        backend_configured="app-server",
        backend_used="app-server",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        backend_configured="app-server",
        backend_used="app-server",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=70),
        weekly=LimitWindow(name="weekly", remaining=80),
    )

    save_current_usage(current, current_dir)
    loaded = load_current_usage("privat", current_dir)
    assert loaded is not None
    merged = merge_current_with_last_success(loaded, last_success)

    assert merged.status == AccountStatus.LOGIN_REQUIRED
    assert merged.five_hour is None
    assert merged.weekly is None
    assert merged.values_captured_at is None
    assert merged.stale is True
    assert merged.cache_invalidated is True
    assert merged.backend_used == "app-server"


def test_login_required_merge_clears_credit_window():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.LOGIN_REQUIRED,
        credits=LimitWindow(name="credits", remaining=35, duration_seconds=2_592_000),
    )

    merged = merge_current_with_last_success(
        current,
        AccountUsage(account_id="privat", label="Privat", captured_at=captured),
    )

    assert merged.credits is None
    assert merged.cache_invalidated is True
    assert merged.stale is True


def test_api_account_never_restores_subscription_values():
    subscription = AccountUsage(
        account_id="work",
        label="Work",
        captured_at=datetime(2026, 8, 15, 10, tzinfo=UTC),
        five_hour=LimitWindow(name="5h", remaining=75),
        credits=LimitWindow(name="credits", remaining=35),
        usage_resets=UsageResetState(2, True, False),
    )
    current = replace(subscription, status=AccountStatus.API_KEY)
    merged = merge_current_with_last_success(current, subscription)

    assert merged.status == AccountStatus.API_KEY
    assert merged.main is None and merged.five_hour is None and merged.credits is None
    assert merged.cache_invalidated and not merged.usage_resets.known
    for payload in (current.as_dict(), merged.as_dict()):
        assert payload["status"] == "api_key"
        assert payload["five_hour"] is None and payload["credits"] is None
        assert payload["usage_resets"]["known"] is False


def test_transient_authenticated_error_retains_only_known_reset_count():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.ERROR,
        error="failed to fetch codex rate limits: network down",
        backend_configured="app-server",
        backend_used="app-server",
        cache_invalidated=True,
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured - timedelta(minutes=1),
        backend_configured="app-server",
        backend_used="app-server",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        weekly=LimitWindow(name="weekly", remaining=80),
        usage_resets=UsageResetState(1, True, False),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.status == AccountStatus.PARTIAL
    assert merged.cache_invalidated is False
    assert merged.stale is True
    assert merged.five_hour is None
    assert merged.weekly is None
    assert merged.usage_resets == UsageResetState(1, True, False)
    reloaded = usage_from_dict(merged.as_dict())
    assert reloaded.usage_resets == UsageResetState(1, True, False)


def test_transient_error_does_not_retain_reset_from_invalidated_snapshot():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.ERROR,
        backend_configured="app-server",
        backend_used="app-server",
        cache_invalidated=True,
    )
    invalidated = replace(
        current,
        status=AccountStatus.PARTIAL,
        cache_invalidated=True,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        usage_resets=UsageResetState(1, True, False),
    )

    merged = merge_current_with_last_success(current, invalidated)

    assert merged is current
    assert merged.status == AccountStatus.ERROR
    assert merged.cache_invalidated is True
    assert merged.usage_resets == UsageResetState(None, False, False)


def test_invalidated_state_discards_embedded_limit_windows():
    payload = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin")),
        status=AccountStatus.OK,
        five_hour=LimitWindow(name="5h", remaining=80),
        weekly=LimitWindow(name="weekly", remaining=60),
        values_captured_at=datetime(2026, 6, 8, 4, 19, tzinfo=ZoneInfo("Europe/Berlin")),
        cache_invalidated=True,
    ).as_dict()
    payload["five_hour"] = {"name": "5h", "remaining": 80}
    payload["weekly"] = {"name": "weekly", "remaining": 60}
    payload["values_captured_at"] = "2026-06-08T04:19:00+02:00"

    loaded = usage_from_dict(payload)

    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.cache_invalidated is True
    assert loaded.five_hour is None
    assert loaded.weekly is None
    assert loaded.values_captured_at is None
    assert loaded.stale is True


@pytest.mark.parametrize("backend", ("direct", "app-server"))
def test_authenticated_error_does_not_restore_last_success_values(backend):
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.ERROR,
        error="backend response has ambiguous account identity",
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        cache_invalidated=True,
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured - timedelta(minutes=1),
        status=AccountStatus.OK,
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=70),
        weekly=LimitWindow(name="weekly", remaining=80),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.five_hour is None
    assert merged.weekly is None


@pytest.mark.parametrize("backend", ("direct", "app-server"))
def test_authenticated_transient_error_keeps_last_success_values(backend):
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.ERROR,
        error="direct fetch failed: network error",
        backend_configured=backend,
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured - timedelta(minutes=1),
        status=AccountStatus.OK,
        backend_configured=backend,
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=70),
        weekly=LimitWindow(name="weekly", remaining=80),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour == last_success.five_hour
    assert merged.weekly == last_success.weekly
    assert merged.stale is True


def test_merge_current_with_last_success_fills_missing_window():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            remaining=97,
            reset_at=captured + timedelta(hours=5),
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour == current.five_hour
    assert merged.weekly == last_success.weekly
    assert merged.values_captured_at == captured
    assert merged.stale is True


def test_merge_current_with_last_success_fills_missing_credit_window():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            remaining=97,
            reset_at=captured + timedelta(hours=5),
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        weekly=LimitWindow(name="weekly", remaining=55),
        credits=LimitWindow(
            name="credits",
            remaining=35,
            reset_at=captured + timedelta(days=1),
            duration_seconds=2_592_000,
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.credits == last_success.credits
    assert merged.weekly == last_success.weekly
    assert merged.stale is True


def test_browser_merge_does_not_age_fresh_resetless_window_with_old_counterpart():
    timezone = ZoneInfo("Europe/Berlin")
    current_capture = datetime(2026, 7, 12, 10, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=current_capture,
        status=AccountStatus.PARTIAL,
        backend_used="browser",
        five_hour=LimitWindow(name="5h", remaining=80),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=current_capture - timedelta(hours=1),
        status=AccountStatus.OK,
        backend_used="browser",
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)
    evaluated = expire_reset_windows(
        merged,
        reference_at=current_capture + timedelta(hours=4, minutes=30),
    )

    assert merged.weekly is None
    assert merged.values_captured_at is None
    assert evaluated.five_hour is not None
    assert evaluated.five_hour.remaining == 80


def test_browser_pool_only_merge_does_not_restore_legacy_counterpart():
    timezone = ZoneInfo("Europe/Berlin")
    current_capture = datetime(2026, 7, 12, 10, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="pool-only",
        label="Pool only",
        captured_at=current_capture,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-pool-only",
        backend_account_id="account-pool-only",
        main=UsagePool(
            key="main",
            display_name="Codex",
            windows=(
                LimitWindow(name="5h", duration_seconds=18_000, remaining=80),
            ),
        ),
    )
    last_success = AccountUsage(
        account_id="pool-only",
        label="Pool only",
        captured_at=current_capture - timedelta(hours=1),
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-pool-only",
        backend_account_id="account-pool-only",
        five_hour=LimitWindow(name="5h", remaining=70),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is None
    assert merged.main is current.main


def test_browser_merge_does_not_expire_fresh_resetful_window_with_old_counterpart():
    timezone = ZoneInfo("Europe/Berlin")
    current_capture = datetime(2026, 7, 12, 10, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=current_capture,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            remaining=80,
            reset_at=current_capture + timedelta(hours=5),
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=current_capture - timedelta(hours=1),
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        weekly=LimitWindow(
            name="weekly",
            remaining=55,
            reset_at=current_capture + timedelta(days=6, hours=23),
        ),
    )

    merged = merge_current_with_last_success(current, last_success)
    evaluated = expire_reset_windows(
        merged,
        reference_at=current_capture + timedelta(minutes=1),
    )

    assert evaluated.five_hour is not None
    assert evaluated.five_hour.remaining == 80
    assert evaluated.weekly is not None
    assert evaluated.weekly.remaining == 55


@pytest.mark.parametrize(
    "window",
    [
        LimitWindow(name="weekly", remaining=55),
        LimitWindow(name="", remaining=55),
        LimitWindow(
            name="5h",
            remaining=55,
            raw='{"limit_window_seconds":2592000}',
        ),
    ],
)
def test_merge_does_not_restore_wrong_window_kind_into_missing_five_hour(window):
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=window,
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is None
    assert merged.weekly is None
    assert merged.stale is False


def test_merge_drops_cached_windows_after_their_reset():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 6, 8, 16, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 15, 0, tzinfo=timezone),
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            remaining=97,
            reset_at=datetime(2026, 6, 8, 15, 30, tzinfo=timezone),
        ),
        weekly=LimitWindow(
            name="weekly",
            remaining=55,
            reset_at=datetime(2026, 6, 9, 15, 30, tzinfo=timezone),
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is None
    assert merged.weekly is not None
    assert merged.weekly.remaining == 55
    assert merged.values_captured_at == last_success.captured_at
    assert merged.stale is True


def test_merge_drops_window_without_reset_after_window_duration():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 6, 8, 16, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 10, 0, tzinfo=timezone),
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is None
    assert merged.weekly is not None
    assert merged.weekly.remaining == 55
    assert merged.stale is True


def test_merge_uses_values_capture_for_resetless_window_expiry():
    timezone = ZoneInfo("Europe/Berlin")
    current_capture = datetime(2026, 6, 8, 16, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=current_capture,
        status=AccountStatus.PARTIAL,
        backend_used="browser",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 15, 0, tzinfo=timezone),
        values_captured_at=datetime(2026, 6, 8, 10, 0, tzinfo=timezone),
        status=AccountStatus.OK,
        backend_used="browser",
        five_hour=LimitWindow(name="5h", remaining=97),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.five_hour is None


def test_authoritative_empty_direct_limits_do_not_restore_old_values():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_used="direct",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged == current


@pytest.mark.parametrize("backend_used", [[], {}])
def test_authoritative_empty_limits_rejects_unhashable_backend(backend_used):
    usage = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime.now(UTC),
        status=AccountStatus.PARTIAL,
        backend_used=backend_used,
    )

    assert _authoritative_empty_limits(usage) is False


@pytest.mark.parametrize("backend_used", [[], {}])
def test_missing_window_restore_rejects_unhashable_backend(backend_used):
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        status=AccountStatus.PARTIAL,
        backend_used=backend_used,
    )

    assert _allow_missing_window_restore(usage) is True


def test_cache_invalidated_browser_limits_do_not_restore_old_values():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.ERROR,
        backend_used="browser",
        cache_invalidated=True,
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
        backend_used="browser",
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged == current


@pytest.mark.parametrize("backend", ("direct", "app-server"))
def test_partial_authenticated_limits_do_not_restore_missing_window(backend):
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        weekly=LimitWindow(name="weekly", remaining=55),
        status=AccountStatus.PARTIAL,
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=70),
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is None
    assert merged.weekly == current.weekly
    assert merged.stale is False


def test_merge_rejects_identified_current_data_from_unknown_cached_account():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_used="direct",
        backend_user_id="user-current",
        backend_account_id="account-current",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is None
    assert merged.weekly is None
    assert merged.stale is False


def test_merge_rejects_authenticated_snapshots_without_identity_proof():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        weekly=LimitWindow(name="weekly", remaining=55),
        status=AccountStatus.PARTIAL,
        backend_used="direct",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=70),
        backend_used="direct",
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged == current


def test_backend_identity_rejects_browser_identityless_snapshots():
    account_a = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin")),
        status=AccountStatus.OK,
        backend_configured="browser",
        backend_used="browser",
        five_hour=LimitWindow(name="5h", remaining=80),
    )
    account_b = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin")),
        status=AccountStatus.OK,
        backend_configured="browser",
        backend_used="browser",
        five_hour=LimitWindow(name="5h", remaining=70),
    )

    assert backend_identity_matches(account_a, account_b) is False


def test_backend_identity_rejects_browser_user_only_against_account_bound_snapshot():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    user_only = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_configured="browser",
        backend_used="browser",
        backend_user_id="shared-user",
        backend_account_id=None,
    )
    account_bound = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_configured="browser",
        backend_used="browser",
        backend_user_id="shared-user",
        backend_account_id="other-account",
    )

    assert backend_identity_matches(user_only, account_bound) is False


def test_merge_rejects_browser_identityless_cache_restore():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="browser",
        backend_used="browser",
        five_hour=LimitWindow(name="5h", remaining=60),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_configured="browser",
        backend_used="browser",
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.weekly is None


def test_merge_rejects_browser_auth_mixed_identityless_restore():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="browser",
        backend_used="browser",
        backend_user_id=None,
        backend_account_id=None,
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.weekly is None


def test_merge_rejects_different_identified_backend_account():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_user_id="user-shared",
        backend_account_id="account-current",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
        backend_user_id="user-shared",
        backend_account_id="account-other",
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is None
    assert merged.weekly is None


def test_merge_accepts_same_account_id_when_backend_user_id_format_differs():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="api-user",
        backend_account_id="account-uuid",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        backend_configured="direct",
        backend_used="browser",
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
        backend_user_id=None,
        backend_account_id="account-uuid",
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour == last_success.five_hour
    assert merged.weekly == last_success.weekly


def test_merge_rejects_same_account_id_with_conflicting_backend_users():
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=ZoneInfo("Europe/Berlin"))
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_user_id="user-current",
        backend_account_id="account-shared",
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
        backend_user_id="user-previous",
        backend_account_id="account-shared",
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged == current


def test_merge_current_with_last_success_preserves_usage_under_reset_only_window():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 6, 8, 4, 20, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            reset_at=datetime(2026, 6, 8, 8, 0, tzinfo=timezone),
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            remaining=97,
            reset_at=datetime(2026, 6, 8, 7, 0, tzinfo=timezone),
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour is not None
    assert merged.five_hour.remaining == 97
    assert merged.five_hour.reset_at == datetime(2026, 6, 8, 8, 0, tzinfo=timezone)
    assert merged.values_captured_at == captured
    assert merged.stale is True


def test_merge_does_not_reuse_reset_from_a_different_window_duration():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 7, 12, 4, 20, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_used="direct",
        five_hour=LimitWindow(
            name="5h",
            used=20,
            limit=100,
            remaining=80,
            raw=(
                '$.rate_limit.primary_window {"used_percent": 20, '
                '"limit_window_seconds": 18000}'
            ),
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured - timedelta(minutes=5),
        five_hour=LimitWindow(
            name="5h",
            used=5,
            limit=100,
            remaining=95,
            reset_at=captured + timedelta(days=30),
            raw=(
                '$.rate_limit.primary_window {"used_percent": 5, '
                '"limit_window_seconds": 2592000}'
            ),
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour == current.five_hour
    assert merged.five_hour is not None
    assert merged.five_hour.reset_at is None
    assert merged.stale is False


def test_merge_rejects_known_window_kind_against_unknown_current_kind():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 7, 12, 4, 20, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        five_hour=LimitWindow(
            name="",
            reset_at=captured + timedelta(days=7),
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured - timedelta(minutes=5),
        five_hour=LimitWindow(
            name="5h",
            remaining=95,
            reset_at=captured + timedelta(hours=5),
            raw='{"limit_window_seconds": 18000}',
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.five_hour is not None
    assert merged.five_hour.remaining is None


def test_merge_does_not_restore_known_other_duration_into_browser_window():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 7, 12, 4, 20, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            reset_at=captured + timedelta(hours=5),
            source="dom-text",
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured - timedelta(minutes=5),
        status=AccountStatus.OK,
        backend_used="direct",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(
            name="5h",
            used=5,
            limit=100,
            remaining=95,
            percent=95,
            reset_at=captured + timedelta(days=30),
            raw='{"limit_window_seconds": 2592000}',
            source="json",
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.five_hour == current.five_hour
    assert merged.five_hour is not None
    assert merged.five_hour.used is None
    assert merged.five_hour.reset_at == captured + timedelta(hours=5)


def test_merge_current_usage_does_not_restore_expired_reset_time():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 6, 8, 16, 0, tzinfo=timezone)
    current_window = LimitWindow(name="5h", remaining=80)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        five_hour=current_window,
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 15, 0, tzinfo=timezone),
        five_hour=LimitWindow(
            name="5h",
            remaining=97,
            reset_at=datetime(2026, 6, 8, 15, 30, tzinfo=timezone),
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.five_hour == current_window
    assert merged.five_hour.reset_at is None
    assert merged.stale is False


@pytest.mark.parametrize(
    ("field", "name", "reset_delta"),
    (
        ("five_hour", "5h", timedelta(hours=10)),
        ("weekly", "weekly", timedelta(days=10)),
    ),
)
def test_merge_does_not_restore_reset_beyond_window_duration(field, name, reset_delta):
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 6, 8, 10, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured + timedelta(minutes=5),
        status=AccountStatus.PARTIAL,
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        **{
            field: LimitWindow(
                name=name,
                remaining=80,
                reset_at=captured + reset_delta,
            )
        },
    )

    merged = merge_current_with_last_success(current, last_success)

    assert getattr(merged, field) is None
    assert merged.stale is False


def test_merge_does_not_restore_values_under_expired_reset_only_window():
    timezone = ZoneInfo("Europe/Berlin")
    captured = datetime(2026, 6, 8, 16, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        five_hour=LimitWindow(
            name="5h",
            reset_at=datetime(2026, 6, 8, 15, 30, tzinfo=timezone),
        ),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 15, 0, tzinfo=timezone),
        five_hour=LimitWindow(
            name="5h",
            remaining=97,
            reset_at=datetime(2026, 6, 8, 17, 0, tzinfo=timezone),
        ),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged is current
    assert merged.five_hour is not None
    assert merged.five_hour.remaining is None
    assert merged.five_hour.reset_at == datetime(
        2026, 6, 8, 15, 30, tzinfo=timezone
    )
    assert merged.stale is False


def test_save_usage_snapshot_preserves_values_when_partial_snapshot_arrives(tmp_path):
    timezone = ZoneInfo("Europe/Berlin")
    snapshot_dir = tmp_path / "snapshots"
    previous_capture = datetime(2026, 6, 8, 4, 20, tzinfo=timezone)
    save_usage_snapshot(
        AccountUsage(
            account_id="privat",
            label="Privat",
            captured_at=previous_capture,
            backend_configured="browser",
            backend_used="browser",
            backend_user_id="user-privat",
            backend_account_id="account-privat",
            five_hour=LimitWindow(
                name="5h",
                remaining=97,
                reset_at=datetime(2026, 6, 8, 8, 0, tzinfo=timezone),
            ),
            weekly=LimitWindow(
                name="weekly",
                remaining=55,
                reset_at=datetime(2026, 6, 14, 16, 0, tzinfo=timezone),
            ),
        ),
        snapshot_dir,
    )

    save_usage_snapshot(
        AccountUsage(
            account_id="privat",
            label="Privat",
            captured_at=datetime(2026, 6, 8, 4, 25, tzinfo=timezone),
            status=AccountStatus.PARTIAL,
            backend_configured="browser",
            backend_used="browser",
            backend_user_id="user-privat",
            backend_account_id="account-privat",
            five_hour=LimitWindow(
                name="5h",
                reset_at=datetime(2026, 6, 8, 8, 5, tzinfo=timezone),
            ),
            error="usage limits not found",
        ),
        snapshot_dir,
    )

    loaded = load_usage_snapshot("privat", snapshot_dir)

    assert loaded is not None
    assert loaded.status == AccountStatus.PARTIAL
    assert loaded.stale is True
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining == 97
    assert loaded.five_hour.reset_at == datetime(2026, 6, 8, 8, 5, tzinfo=timezone)
    assert loaded.weekly is not None
    assert loaded.weekly.remaining == 55
    assert loaded.captured_at == datetime(2026, 6, 8, 4, 25, tzinfo=timezone)
    assert loaded.values_captured_at == previous_capture


def test_save_usage_snapshot_rejects_unproven_existing_values(tmp_path):
    timezone = ZoneInfo("Europe/Berlin")
    snapshot_dir = tmp_path / "snapshots"
    save_usage_snapshot(
        AccountUsage(
            account_id="privat",
            label="Privat",
            captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=timezone),
            weekly=LimitWindow(name="weekly", remaining=55),
        ),
        snapshot_dir,
    )

    save_usage_snapshot(
        AccountUsage(
            account_id="privat",
            label="Privat",
            captured_at=datetime(2026, 6, 8, 4, 25, tzinfo=timezone),
            status=AccountStatus.PARTIAL,
            backend_configured="direct",
            backend_used="direct",
            backend_account_id="account-privat",
            five_hour=LimitWindow(name="5h", remaining=80),
        ),
        snapshot_dir,
    )

    loaded = load_usage_snapshot("privat", snapshot_dir)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining == 80
    assert loaded.weekly is None


def test_merge_does_not_restore_old_reset_into_inferred_inactive_five_hour():
    timezone = ZoneInfo("Europe/Berlin")
    captured_at = datetime(2026, 7, 13, 3, 0, tzinfo=timezone)
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at,
        five_hour=LimitWindow(
            name="5h",
            used=0,
            limit=100,
            remaining=100,
            percent=100,
            reset_at=None,
            source="inferred:inactive-five-hour:direct",
        ),
        weekly=LimitWindow(name="weekly", remaining=90),
        status=AccountStatus.PARTIAL,
        backend_used="direct",
        backend_account_id="account-a",
    )
    previous = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured_at - timedelta(minutes=5),
        five_hour=LimitWindow(
            name="5h",
            used=20,
            limit=100,
            remaining=80,
            percent=80,
            reset_at=captured_at + timedelta(hours=2),
            raw='{"limit_window_seconds":18000}',
            source="direct",
        ),
        weekly=LimitWindow(name="weekly", remaining=90),
        status=AccountStatus.OK,
        backend_used="direct",
        backend_account_id="account-a",
    )

    merged = merge_current_with_last_success(current, previous)

    assert merged.five_hour is current.five_hour
    assert merged.five_hour.reset_at is None


def test_save_usage_snapshot_preserves_reset_when_usage_arrives_without_reset(tmp_path):
    timezone = ZoneInfo("Europe/Berlin")
    snapshot_dir = tmp_path / "snapshots"
    previous_reset = datetime(2026, 6, 8, 8, 0, tzinfo=timezone)
    save_usage_snapshot(
        AccountUsage(
            account_id="privat",
            label="Privat",
            captured_at=datetime(2026, 6, 8, 4, 20, tzinfo=timezone),
            backend_configured="browser",
            backend_used="browser",
            backend_user_id="user-privat",
            backend_account_id="account-privat",
            five_hour=LimitWindow(name="5h", remaining=97, reset_at=previous_reset),
        ),
        snapshot_dir,
    )

    save_usage_snapshot(
        AccountUsage(
            account_id="privat",
            label="Privat",
            captured_at=datetime(2026, 6, 8, 4, 25, tzinfo=timezone),
            status=AccountStatus.PARTIAL,
            backend_configured="browser",
            backend_used="browser",
            backend_user_id="user-privat",
            backend_account_id="account-privat",
            five_hour=LimitWindow(name="5h", remaining=80),
            error="reset time missing",
        ),
        snapshot_dir,
    )

    loaded = load_usage_snapshot("privat", snapshot_dir)

    assert loaded is not None
    assert loaded.five_hour is not None
    assert loaded.five_hour.remaining == 80
    assert loaded.five_hour.reset_at == previous_reset
    assert loaded.stale is True


def test_save_usage_snapshot_preserves_dynamic_pool_resets(tmp_path):
    timezone = ZoneInfo("Europe/Berlin")
    snapshot_dir = tmp_path / "snapshots"
    previous_capture = datetime(2026, 7, 17, 4, 20, tzinfo=timezone)
    main_reset = datetime(2026, 8, 16, 4, 20, tzinfo=timezone)
    spark_reset = datetime(2026, 7, 24, 4, 20, tzinfo=timezone)
    identity = {
        "backend_configured": "direct",
        "backend_used": "direct",
        "backend_user_id": "user-dynamic",
        "backend_account_id": "account-dynamic",
    }

    save_usage_snapshot(
        AccountUsage(
            account_id="dynamic",
            label="Dynamic",
            captured_at=previous_capture,
            status=AccountStatus.OK,
            main=UsagePool(
                key="main",
                display_name="Codex",
                windows=(
                    LimitWindow(
                        name="30d",
                        duration_seconds=2_592_000,
                        remaining=80,
                        reset_at=main_reset,
                    ),
                ),
                availability_sources=("usage",),
            ),
            models=(
                UsagePool(
                    key="gpt-5.3-codex-spark",
                    display_name="Spark",
                    windows=(
                        LimitWindow(
                            name="weekly",
                            duration_seconds=604800,
                            remaining=70,
                            reset_at=spark_reset,
                        ),
                    ),
                    availability_sources=("usage",),
                ),
            ),
            **identity,
        ),
        snapshot_dir,
    )

    save_usage_snapshot(
        AccountUsage(
            account_id="dynamic",
            label="Dynamic",
            captured_at=previous_capture + timedelta(minutes=5),
            status=AccountStatus.OK,
            main=UsagePool(
                key="main",
                display_name="Codex",
                windows=(
                    LimitWindow(
                        name="30d",
                        duration_seconds=2_592_000,
                        remaining=75,
                    ),
                ),
                availability_sources=("usage",),
            ),
            models=(
                UsagePool(
                    key="gpt-5.3-codex-spark",
                    display_name="Spark",
                    windows=(
                        LimitWindow(
                            name="weekly",
                            duration_seconds=604800,
                            remaining=65,
                        ),
                    ),
                    availability_sources=("usage",),
                ),
            ),
            **identity,
        ),
        snapshot_dir,
    )

    loaded = load_usage_snapshot("dynamic", snapshot_dir)

    assert loaded is not None
    assert loaded.main is not None
    assert loaded.main.windows[0].remaining == 75
    assert loaded.main.windows[0].reset_at == main_reset
    assert loaded.models[0].windows[0].remaining == 65
    assert loaded.models[0].windows[0].reset_at == spark_reset
    assert loaded.stale is True


def test_merge_current_with_newer_success_prefers_success_snapshot():
    timezone = ZoneInfo("Europe/Berlin")
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 7, 11, 2, 0, tzinfo=timezone),
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=1),
        weekly=LimitWindow(name="weekly", remaining=2),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 7, 11, 3, 0, tzinfo=timezone),
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=97),
        weekly=LimitWindow(name="weekly", remaining=55),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged == last_success


def test_merge_current_with_newer_partial_snapshot_drops_older_resetless_counterpart():
    timezone = ZoneInfo("Europe/Berlin")
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 7, 11, 2, 0, tzinfo=timezone),
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=42),
    )
    last_success = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 7, 11, 3, 0, tzinfo=timezone),
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        weekly=LimitWindow(name="weekly", remaining=61),
    )

    merged = merge_current_with_last_success(current, last_success)

    assert merged.captured_at == last_success.captured_at
    assert merged.five_hour is None
    assert merged.weekly == last_success.weekly
    assert merged.values_captured_at is None
    assert merged.stale is False


def test_merge_newer_partial_snapshot_preserves_older_credit_window():
    timezone = ZoneInfo("Europe/Berlin")
    older_capture = datetime(2026, 7, 11, 2, 0, tzinfo=timezone)
    newer_capture = datetime(2026, 7, 11, 3, 0, tzinfo=timezone)
    older = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=older_capture,
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=42),
        credits=LimitWindow(
            name="credits",
            remaining=35,
            reset_at=older_capture + timedelta(days=1),
            duration_seconds=2_592_000,
        ),
    )
    newer = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=newer_capture,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", reset_at=newer_capture + timedelta(hours=5)),
    )

    merged = merge_current_with_last_success(older, newer)

    assert merged.credits == older.credits
    assert merged.five_hour is not None
    assert merged.five_hour.remaining == 42
    assert merged.five_hour.reset_at == newer.five_hour.reset_at


@pytest.mark.parametrize("backend", ("direct", "app-server"))
def test_merge_newer_authenticated_partial_does_not_restore_missing_windows(backend):
    timezone = ZoneInfo("Europe/Berlin")
    current = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 7, 11, 2, 0, tzinfo=timezone),
        status=AccountStatus.OK,
        backend_configured=backend,
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=42),
        weekly=LimitWindow(name="weekly", remaining=61),
    )
    newer = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 7, 11, 3, 0, tzinfo=timezone),
        status=AccountStatus.PARTIAL,
        error="weekly limit unavailable",
        backend_configured=backend,
        backend_used=backend,
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        weekly=LimitWindow(name="weekly", remaining=59),
    )

    merged = merge_current_with_last_success(current, newer)

    assert merged == newer


def test_save_current_usage_does_not_overwrite_newer_capture(tmp_path):
    current_dir = tmp_path / "current"
    newer = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 5, 0, tzinfo=ZoneInfo("Europe/Berlin")),
    )
    older = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2026, 6, 8, 4, 0, tzinfo=ZoneInfo("Europe/Berlin")),
    )

    save_current_usage(newer, current_dir)
    save_current_usage(older, current_dir)

    loaded = load_current_usage("privat", current_dir)
    assert loaded is not None
    assert loaded.captured_at == newer.captured_at


def test_equal_capture_prefers_configured_authenticated_backend_over_browser(tmp_path):
    current_dir = tmp_path / "current"
    captured = datetime(2026, 6, 8, 5, 0, tzinfo=ZoneInfo("Europe/Berlin"))
    direct = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.OK,
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=80),
        weekly=LimitWindow(name="weekly", remaining=60),
    )
    browser = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=captured,
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="browser",
        backend_user_id="user-privat",
        backend_account_id="account-privat",
        five_hour=LimitWindow(name="5h", remaining=10),
    )

    save_current_usage(direct, current_dir)
    save_current_usage(browser, current_dir)

    loaded = load_current_usage("privat", current_dir)
    assert loaded is not None
    assert loaded.backend_used == "direct"
    assert loaded.five_hour is not None and loaded.five_hour.remaining == 80
    assert loaded.weekly is not None and loaded.weekly.remaining == 60


def test_save_current_usage_normalizes_naive_capture_before_order_check(tmp_path):
    current_dir = tmp_path / "current"
    newer = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2099, 1, 2, 12, tzinfo=UTC),
        backend_configured="direct",
        backend_used="direct",
        weekly=LimitWindow(name="weekly", remaining=55),
    )
    older_naive = AccountUsage(
        account_id="privat",
        label="Privat",
        captured_at=datetime(2099, 1, 1, 0),
        backend_configured="direct",
        backend_used="direct",
    )

    save_current_usage(newer, current_dir)
    save_current_usage(older_naive, current_dir)

    loaded = load_current_usage("privat", current_dir)
    assert loaded is not None
    assert loaded.captured_at == newer.captured_at
    assert loaded.weekly == newer.weekly


def test_concurrent_current_writes_keep_the_newest_capture(tmp_path):
    current_dir = tmp_path / "current"
    captures = [
        datetime(2026, 6, 8, hour, tzinfo=ZoneInfo("Europe/Berlin"))
        for hour in (1, 2, 3, 4, 5)
    ]

    def save(captured_at):
        save_current_usage(
            AccountUsage(account_id="privat", label="Privat", captured_at=captured_at),
            current_dir,
        )

    with ThreadPoolExecutor(max_workers=len(captures)) as executor:
        list(executor.map(save, captures))

    loaded = load_current_usage("privat", current_dir)
    assert loaded is not None
    assert loaded.captured_at == max(captures)


def test_save_current_usage_fails_when_directory_chmod_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    current_dir = tmp_path / "current"
    original_fchmod = os.fchmod

    def fail_target_fchmod(fd, mode):
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path == current_dir:
            raise PermissionError("state directory chmod blocked")
        return original_fchmod(fd, mode)

    monkeypatch.setattr("codex_usage.private_io.os.fchmod", fail_target_fchmod)

    with pytest.raises(PermissionError, match="state directory chmod blocked"):
        save_current_usage(
            AccountUsage(account_id="privat", label="Privat", captured_at=datetime.now(UTC)),
            current_dir,
        )

    assert not (current_dir / "privat.json").exists()


def test_state_provenance_accepts_unknown_non_authenticated_backend_marker(monkeypatch):
    monkeypatch.setattr(state_module, "KNOWN_BACKENDS", frozenset(("direct", "legacy")))
    monkeypatch.setattr(state_module, "AUTHENTICATED_BACKENDS", frozenset(("direct",)))
    left = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="legacy",
    )
    right = replace(left, captured_at=left.captured_at - timedelta(seconds=1))

    assert backend_provenance_matches_configured(left, "direct") is True
    assert backend_provenance_matches(left, right) is True


def test_state_save_rejects_symlink_directory_after_ancestor_check_is_bypassed(
    tmp_path, monkeypatch
):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="snapshot directory must not be a symlink"):
        state_module._save_usage(usage, link)


def test_state_save_handles_unorderable_existing_capture(tmp_path, monkeypatch):
    class _TypeErrorOnGreater(datetime):
        def __gt__(self, _other):
            raise TypeError("synthetic capture comparison marker")

    existing = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=_TypeErrorOnGreater(2026, 1, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(state_module, "_load_usage", lambda *_args: existing)
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    path = state_module._save_usage(usage, tmp_path / "current")

    assert path == tmp_path / "current" / "account.json"
    assert path.exists()


def test_state_save_rejects_oversized_serialized_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(
        AccountUsage,
        "as_dict",
        lambda self: {"account": self.account_id, "blob": "x" * state_module.MAX_SNAPSHOT_BYTES},
    )
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="snapshot file too large"):
        state_module._save_usage(usage, tmp_path / "current")


def test_state_equal_capture_handles_comparison_and_backend_ties():
    class _TypeErrorOnNotEqual(datetime):
        def __ne__(self, _other):
            raise TypeError("synthetic capture comparison marker")

    timestamp = _TypeErrorOnNotEqual(2026, 1, 1, tzinfo=UTC)
    existing = AccountUsage(account_id="account", label="Account", captured_at=timestamp)
    incoming = replace(existing, captured_at=datetime(2026, 1, 1, tzinfo=UTC))
    assert state_module._equal_capture_prefers_existing(existing, incoming) is False

    same_backend = replace(existing, captured_at=datetime(2026, 1, 1, tzinfo=UTC))
    assert state_module._equal_capture_prefers_existing(same_backend, same_backend) is False

    cross_backend_left = replace(
        same_backend,
        backend_configured="app-server",
        backend_used="direct",
    )
    cross_backend_right = replace(
        same_backend,
        backend_configured="direct",
        backend_used="app-server",
    )
    assert state_module._equal_capture_prefers_existing(
        cross_backend_left, cross_backend_right
    ) is True


def test_state_backend_capture_priority_marks_authenticated_fallback():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="direct",
        backend_used="app-server",
    )

    assert _backend_capture_priority(usage) == 1


def test_state_transaction_closed_operations_are_noops(tmp_path):
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=None,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=state_module.ExitStack(),
        closed=True,
    )

    transaction.commit()
    transaction.rollback()

    closed_calls: list[str] = []

    class _Locks:
        def close(self):
            closed_calls.append("closed")

    open_transaction = state_module._StateDeleteTransaction(
        transaction_dir=None,
        moved=[],
        generation_path=tmp_path / "generation-open.json",
        generation_before=None,
        locks=_Locks(),  # type: ignore[arg-type]
    )
    open_transaction.commit()

    assert open_transaction.closed is True
    assert closed_calls == ["closed"]


def test_state_transaction_commit_groups_cleanup_and_rollback_errors(tmp_path, monkeypatch):
    transaction_dir = tmp_path / "transaction"
    transaction_dir.mkdir()
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=transaction_dir,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=state_module.ExitStack(),
    )

    def fail_cleanup(_path):
        raise RuntimeError("synthetic cleanup marker")

    def fail_rollback():
        raise ValueError("synthetic rollback marker")

    monkeypatch.setattr(state_module, "_remove_state_transaction_dir", fail_cleanup)
    transaction.rollback = fail_rollback  # type: ignore[method-assign]

    with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed"):
        transaction.commit()


def test_state_transaction_rollback_collects_generation_path_and_cleanup_errors(
    tmp_path, monkeypatch
):
    transaction_dir = tmp_path / "transaction"
    transaction_dir.mkdir()
    target = tmp_path / "target.json"
    backup = transaction_dir / "backup.json"
    target.write_text("appeared", encoding="utf-8")
    backup.write_text("backup", encoding="utf-8")
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=transaction_dir,
        moved=[(target, backup)],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=state_module.ExitStack(),
    )

    def fail_restore(*_args):
        raise RuntimeError("synthetic generation marker")

    def fail_cleanup(_path):
        raise ValueError("synthetic cleanup marker")

    monkeypatch.setattr(state_module, "_restore_generation_state", fail_restore)
    monkeypatch.setattr(state_module, "_remove_state_transaction_dir", fail_cleanup)

    with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed"):
        transaction.rollback()


def test_remove_account_state_requires_held_lock_for_deferred_commit():
    with pytest.raises(ValueError, match="held account lock"):
        remove_account_state("account", defer_commit=True)


def test_remove_account_state_commits_unheld_transaction(monkeypatch):
    class _Transaction:
        def __init__(self):
            self.committed = False

        def commit(self):
            self.committed = True

    transaction = _Transaction()
    monkeypatch.setattr(state_module, "account_state_lock", lambda _account: nullcontext())
    monkeypatch.setattr(
        state_module,
        "_remove_account_state_unlocked",
        lambda _account, *, defer_commit, source_lock_held: (
            transaction if source_lock_held and not defer_commit else None
        ),
    )

    assert remove_account_state("account") is None
    assert transaction.committed is True


def test_state_provenance_rejects_configured_backend_mismatch():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="app-server",
        backend_used="app-server",
    )

    assert backend_provenance_matches_configured(usage, "direct") is False


def test_state_fallback_proof_accepts_known_legacy_reason():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_configured="app-server",
        backend_used="direct",
        fallback_reason="previous direct limits retained after reset transition",
    )

    assert state_module._has_backend_fallback_proof(usage) is True


def test_state_transaction_commit_reraises_primary_after_successful_rollback(
    tmp_path, monkeypatch
):
    transaction_dir = tmp_path / "transaction"
    transaction_dir.mkdir()
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=transaction_dir,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=state_module.ExitStack(),
    )
    calls = 0

    def cleanup(path):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic cleanup marker")
        path.rmdir()

    monkeypatch.setattr(state_module, "_remove_state_transaction_dir", cleanup)

    with pytest.raises(RuntimeError, match="synthetic cleanup marker"):
        transaction.commit()
    assert transaction.closed is True


def test_state_transaction_rollback_reports_transaction_cleanup_failure(
    tmp_path, monkeypatch
):
    transaction_dir = tmp_path / "transaction"
    transaction_dir.mkdir()
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=transaction_dir,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=state_module.ExitStack(),
    )
    monkeypatch.setattr(
        state_module,
        "_remove_state_transaction_dir",
        lambda _path: (_ for _ in ()).throw(RuntimeError("synthetic cleanup marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed"):
        transaction.rollback()


def test_remove_state_rejects_non_directory_target(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    snapshot = root / "snapshots"
    snapshot.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: root / "current")
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())

    with pytest.raises(ValueError, match="snapshot path directory must be a real directory"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_rejects_symlink_target_file(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    target = root / "other.json"
    target.write_text("target", encoding="utf-8")
    (snapshot / "account.json").symlink_to(target)
    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())

    with pytest.raises(ValueError, match="snapshot path must be a regular file"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_rejects_directory_target_file(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").mkdir()
    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())

    with pytest.raises(ValueError, match="snapshot path must be a regular file"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_rejects_non_regular_target_file(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    os.mkfifo(snapshot / "account.json")
    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())

    with pytest.raises(ValueError, match="snapshot path must be a regular file"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_groups_transaction_rollback_errors(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").write_text("snapshot", encoding="utf-8")

    class _BrokenTransaction:
        def __init__(self, **_kwargs):
            pass

        def commit(self):
            raise RuntimeError("synthetic commit marker")

        def rollback(self):
            raise ValueError("synthetic rollback marker")

    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(state_module, "_StateDeleteTransaction", _BrokenTransaction)

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_reraises_primary_after_transaction_rollback(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").write_text("snapshot", encoding="utf-8")

    class _Transaction:
        def __init__(self, **_kwargs):
            pass

        def commit(self):
            raise RuntimeError("synthetic commit marker")

        def rollback(self):
            return None

    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(state_module, "_StateDeleteTransaction", _Transaction)

    with pytest.raises(RuntimeError, match="synthetic commit marker"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_groups_generation_restore_error(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").write_text("snapshot", encoding="utf-8")
    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(
        state_module,
        "_increment_state_generation",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("synthetic increment marker")),
    )
    monkeypatch.setattr(
        state_module,
        "_restore_generation_state",
        lambda *_args: (_ for _ in ()).throw(ValueError("synthetic restore marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_groups_path_appearance_during_rollback(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    path = snapshot / "account.json"
    path.write_text("snapshot", encoding="utf-8")

    def fail_increment(_account, _root):
        path.write_text("appeared", encoding="utf-8")
        raise RuntimeError("synthetic increment marker")

    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(state_module, "_increment_state_generation", fail_increment)

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed"):
        state_module._remove_account_state_unlocked("account")


def test_remove_state_groups_transaction_cleanup_error(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").write_text("snapshot", encoding="utf-8")
    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(
        state_module,
        "_increment_state_generation",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("synthetic increment marker")),
    )
    monkeypatch.setattr(
        state_module,
        "_remove_state_transaction_dir",
        lambda _path: (_ for _ in ()).throw(ValueError("synthetic cleanup marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed"):
        state_module._remove_account_state_unlocked("account")


def test_state_generation_capture_and_restore_paths(tmp_path):
    path = tmp_path / "generations" / "account.json"
    path.parent.mkdir()
    text = json.dumps({"account": "account", "generation": 3})
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)

    captured = state_module._capture_generation_state(path, "account")
    assert captured == (text, 0o600)

    missing = tmp_path / "missing.json"
    missing.mkdir()
    with pytest.raises(ValueError, match="state generation must be a regular file"):
        state_module._restore_generation_state(missing, None)

    restored = tmp_path / "restored.json"
    state_module._restore_generation_state(restored, (text, 0o600))
    assert restored.read_text(encoding="utf-8") == text


def test_state_generation_read_rejects_dangling_symlink_and_account_mismatch(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)
    dangling = tmp_path / "dangling.json"
    dangling.symlink_to(tmp_path / "missing.json")
    with pytest.raises(ValueError, match="state generation must be a regular file"):
        state_module._read_state_generation(dangling, "account")

    mismatch = tmp_path / "mismatch.json"
    mismatch.write_text(json.dumps({"account": "other", "generation": 1}), encoding="utf-8")
    mismatch.chmod(0o600)
    with pytest.raises(ValueError, match="state generation account mismatch"):
        state_module._read_state_generation(mismatch, "account")


def test_state_generation_increment_rejects_symlink_directory(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (root / "generations").symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)

    with pytest.raises(ValueError, match="state generation directory must not be a symlink"):
        state_module._increment_state_generation("account", root)


def test_load_usage_rejects_non_object_and_wrong_account_payloads(tmp_path):
    path = tmp_path / "account.json"
    path.write_text("[]", encoding="utf-8")
    path.chmod(0o600)
    assert state_module._load_usage("account", tmp_path) is None

    _write_trusted_snapshot(
        path,
        {
            "account": "other",
            "label": "Other",
            "captured_at": "2026-07-16T04:00:00+00:00",
            "status": "partial",
            "stale": False,
            "cache_invalidated": False,
        },
    )
    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_rejects_state_generation_mismatch(tmp_path):
    snapshot_dir = tmp_path / "snapshots"
    generation_dir = tmp_path / "generations"
    snapshot_dir.mkdir()
    generation_dir.mkdir()
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
        status=AccountStatus.PARTIAL,
        backend_configured="direct",
        backend_used="direct",
        state_generation=1,
    )
    payload = usage.as_dict()
    payload["state_generation"] = 1
    _write_trusted_snapshot(snapshot_dir / "account.json", payload)
    generation_path = generation_dir / "account.json"
    generation_path.write_text(
        json.dumps({"account": "account", "generation": 2}), encoding="utf-8"
    )
    generation_path.chmod(0o600)

    assert state_module._load_usage("account", snapshot_dir) is None


def test_expire_state_handles_model_pool_property_failure():
    class _FlakyPool(UsagePool):
        def __init__(
            self,
            key="flaky",
            display_name="Flaky",
            windows=(),
            available=True,
            allowed=None,
            limit_reached=None,
            metered_feature=None,
            availability_sources=(),
        ):
            object.__setattr__(self, "_key_calls", 0)
            super().__init__(
                key=key,
                display_name=display_name,
                windows=windows,
                available=available,
                allowed=allowed,
                limit_reached=limit_reached,
                metered_feature=metered_feature,
                availability_sources=availability_sources,
            )

        @property
        def key(self):
            calls = object.__getattribute__(self, "_key_calls")
            object.__setattr__(self, "_key_calls", calls + 1)
            if calls == 0:
                raise AttributeError("synthetic pool key marker")
            return object.__getattribute__(self, "_stored_key")

        @key.setter
        def key(self, value):
            object.__setattr__(self, "_stored_key", value)

    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
        models=(_FlakyPool(windows=(object(),)),),
    )

    expired = expire_reset_windows(
        usage,
        reference_at=datetime(2026, 7, 16, 4, 30, tzinfo=UTC),
    )

    assert expired.models
    assert expired.status == AccountStatus.PARTIAL
    assert "model pool catalog invalid" in (expired.error or "")


def test_expire_state_appends_invalid_catalog_to_expired_core_error():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
        five_hour=LimitWindow(
            name="5h",
            remaining=80,
            reset_at=datetime(2026, 7, 16, 3, tzinfo=UTC),
        ),
        models=(object(),),  # type: ignore[arg-type]
    )

    expired = expire_reset_windows(
        usage,
        reference_at=datetime(2026, 7, 16, 4, 30, tzinfo=UTC),
    )

    assert expired.five_hour is None
    assert expired.error == (
        "cached limit window expired: 5h; refresh required; model pool catalog invalid"
    )


def test_expire_state_clears_expired_blocked_state():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
        status=AccountStatus.BLOCKED,
        blocked_until=datetime(2026, 7, 16, 3, tzinfo=UTC),
        blocked_reason="temporary",
    )

    expired = expire_reset_windows(
        usage,
        reference_at=datetime(2026, 7, 16, 4, 30, tzinfo=UTC),
    )

    assert expired.status == AccountStatus.PARTIAL
    assert expired.blocked_until is None
    assert expired.blocked_reason is None
    assert expired.error == "cached blocked state expired; refresh required"


def test_expire_pool_windows_handles_empty_and_invalid_window_entries():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
    )
    empty = UsagePool(key="main", display_name="Main", windows=())
    assert state_module._expire_pool_windows(
        empty,
        usage=usage,
        values_captured_at=usage.captured_at,
        reference_at=usage.captured_at,
        expired_names=[],
    ) == (empty, False)

    malformed = UsagePool(
        key="spark",
        display_name="Spark",
        windows=(object(), object()),  # type: ignore[arg-type]
    )
    names = []
    updated, changed = state_module._expire_pool_windows(
        malformed,
        usage=usage,
        values_captured_at=usage.captured_at,
        reference_at=usage.captured_at,
        expired_names=names,
        name_prefix="spark",
    )
    assert changed is True
    assert updated is not None and updated.windows == ()
    assert names == ["spark:invalid"]


@pytest.mark.parametrize(
    ("field", "value", "expected_error"),
    (
        ("values_captured_at", "not-a-timestamp", "invalid cached values timestamp"),
        ("state_generation", None, "invalid cached state generation"),
        (
            "backend_user_id",
            123,
            "invalid cached backend identity: backend_user_id",
        ),
    ),
)
def test_usage_from_dict_keeps_non_ok_status_for_invalid_metadata(
    field, value, expected_error
):
    captured = datetime(2026, 7, 16, 4, tzinfo=UTC)
    payload = AccountUsage(
        account_id="invalid-metadata",
        label="Invalid metadata",
        captured_at=captured,
        status=AccountStatus.ERROR,
        values_captured_at=captured,
        state_generation=1,
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user",
        backend_account_id="account",
    ).as_dict()
    payload[field] = value

    loaded = usage_from_dict(payload)

    assert loaded.status is AccountStatus.ERROR
    assert loaded.error == expected_error


def test_usage_from_dict_marks_invalid_stale_flag():
    loaded = usage_from_dict(
        {
            "account": "invalid-stale",
            "label": "Invalid stale",
            "captured_at": "2026-07-16T04:00:00+00:00",
            "status": "partial",
            "stale": "false",
            "cache_invalidated": False,
            "five_hour": {"name": "5h", "remaining": 90},
        }
    )

    assert loaded.stale is True
    assert "invalid cached stale flag" in (loaded.error or "")


def test_merge_current_with_last_success_returns_current_without_previous():
    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
    )

    assert merge_current_with_last_success(current, None) is current


def test_merge_rejects_complete_cross_configured_backend_snapshots():
    captured = datetime(2026, 7, 16, 4, tzinfo=UTC)
    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=captured,
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user",
        backend_account_id="account-id",
        five_hour=LimitWindow(name="5h", remaining=90),
    )
    previous = replace(
        current,
        backend_configured="app-server",
        backend_used="app-server",
        captured_at=captured - timedelta(minutes=1),
    )

    assert merge_current_with_last_success(current, previous) is current


def test_merge_newer_partial_usage_path_combines_reset_only_values():
    older = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
        backend_configured="browser",
        backend_used="browser",
        backend_user_id="user",
        backend_account_id="account-id",
        five_hour=LimitWindow(
            name="5h",
            remaining=80,
            reset_at=datetime(2026, 7, 16, 8, tzinfo=UTC),
        ),
    )
    newer = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, 1, tzinfo=UTC),
        status=AccountStatus.PARTIAL,
        backend_configured="browser",
        backend_used="browser",
        backend_user_id="user",
        backend_account_id="account-id",
        five_hour=LimitWindow(
            name="5h",
            reset_at=datetime(2026, 7, 16, 9, tzinfo=UTC),
        ),
    )

    merged = state_module._merge_newer_partial_usage(older, newer)

    assert merged.stale is True
    assert merged.five_hour is not None
    assert merged.five_hour.remaining == 80
    assert merged.five_hour.reset_at == datetime(2026, 7, 16, 9, tzinfo=UTC)


def test_merge_handles_unorderable_capture_timestamp():
    class _TypeErrorOnGreater(datetime):
        def __gt__(self, _other):
            raise TypeError("synthetic capture comparison marker")

    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-id",
    )
    previous = replace(
        current,
        captured_at=_TypeErrorOnGreater(2026, 7, 16, 3, tzinfo=UTC),
    )

    assert merge_current_with_last_success(current, previous) is current


def test_merge_selects_newer_partial_path_from_public_merge():
    current = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
        backend_configured="direct",
        backend_used="direct",
        backend_user_id="user",
        backend_account_id="account-id",
        main=UsagePool(key="main", display_name="Main", windows=()),
    )
    newer = replace(
        current,
        captured_at=datetime(2026, 7, 16, 4, 1, tzinfo=UTC),
        status=AccountStatus.PARTIAL,
        error="partial",
    )

    merged = merge_current_with_last_success(current, newer)

    assert merged is newer


def test_merge_newer_partial_usage_returns_newer_when_no_values_change():
    older = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime(2026, 7, 16, 4, tzinfo=UTC),
    )
    newer = replace(older, captured_at=datetime(2026, 7, 16, 4, 1, tzinfo=UTC))

    assert state_module._merge_newer_partial_usage(older, newer) is newer


def test_state_complete_usage_checks_legacy_window_pair_without_main():
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
    )
    object.__setattr__(usage, "main", None)
    object.__setattr__(usage, "five_hour", LimitWindow(name="5h", remaining=90))
    object.__setattr__(usage, "weekly", LimitWindow(name="weekly", remaining=80))

    assert state_module._has_complete_usage_windows(usage) is True


def test_merge_pool_windows_rejects_ambiguous_window_identity():
    current = UsagePool(
        key="main",
        display_name="Main",
        windows=(
            LimitWindow(name="weekly", remaining=90),
            LimitWindow(name="7d", remaining=80),
        ),
    )
    previous = UsagePool(
        key="main",
        display_name="Main",
        windows=(LimitWindow(name="weekly", remaining=70),),
    )

    assert state_module._merge_pool_windows_with_last_success(
        current,
        previous,
        reference_at=datetime.now(UTC),
        current_captured_at=datetime.now(UTC),
        last_success_captured_at=datetime.now(UTC),
        preserve_missing_value=True,
    ) is current


def test_merge_pool_windows_returns_current_when_window_merge_returns_none(
    monkeypatch,
):
    current = UsagePool(
        key="main",
        display_name="Main",
        windows=(LimitWindow(name="weekly", remaining=90),),
    )
    previous = UsagePool(
        key="main",
        display_name="Main",
        windows=(LimitWindow(name="weekly", remaining=70),),
    )
    monkeypatch.setattr(
        state_module,
        "_merge_window_with_last_success",
        lambda *_args, **_kwargs: None,
    )

    assert state_module._merge_pool_windows_with_last_success(
        current,
        previous,
        reference_at=datetime.now(UTC),
        current_captured_at=datetime.now(UTC),
        last_success_captured_at=datetime.now(UTC),
        preserve_missing_value=True,
    ) is current


def test_merge_model_pools_rejects_non_tuple_and_none_pool_merge(monkeypatch):
    current = (UsagePool(key="spark", display_name="Spark"),)
    previous = (UsagePool(key="spark", display_name="Spark"),)
    assert state_module._merge_model_pools_with_last_success(
        [],
        previous,
        reference_at=datetime.now(UTC),
        current_captured_at=None,
        last_success_captured_at=None,
        preserve_missing_value=True,
    ) == []

    monkeypatch.setattr(
        state_module,
        "_merge_pool_windows_with_last_success",
        lambda *_args, **_kwargs: None,
    )
    assert state_module._merge_model_pools_with_last_success(
        current,
        previous,
        reference_at=datetime.now(UTC),
        current_captured_at=None,
        last_success_captured_at=None,
        preserve_missing_value=True,
    ) is current


def test_merge_window_rejects_kind_duration_and_inferred_mismatches():
    reference = datetime(2026, 7, 16, 4, tzinfo=UTC)
    weekly = LimitWindow(name="weekly", remaining=90)
    five_hour = LimitWindow(name="5h", remaining=80)
    assert state_module._merge_window_with_last_success(
        weekly,
        five_hour,
        reference_at=reference,
        expected_kind="weekly",
    ) is weekly
    assert state_module._merge_window_with_last_success(
        LimitWindow(name="5h", duration_seconds=604800, remaining=90),
        five_hour,
        reference_at=reference,
    ).remaining == 90
    inferred = LimitWindow(
        name="5h",
        remaining=100,
        source="inferred:inactive-five-hour:direct",
    )
    assert state_module._merge_window_with_last_success(
        inferred,
        LimitWindow(name="5h", remaining=80, reset_at=reference + timedelta(hours=1)),
        reference_at=reference,
    ) is inferred


def test_merge_window_respects_preserve_missing_and_expiry_guards():
    reference = datetime(2026, 7, 16, 4, tzinfo=UTC)
    current = LimitWindow(name="5h", reset_at=reference + timedelta(hours=1))
    previous = LimitWindow(name="5h", remaining=80)
    assert state_module._merge_window_with_last_success(
        current,
        previous,
        reference_at=reference,
        preserve_missing_value=False,
    ) is current

    expired_current = replace(current, reset_at=reference - timedelta(minutes=1))
    assert state_module._merge_window_with_last_success(
        expired_current,
        previous,
        reference_at=reference,
    ) is expired_current

    current_with_usage = LimitWindow(name="5h", remaining=80)
    expired_previous = LimitWindow(
        name="5h",
        remaining=70,
        reset_at=reference - timedelta(minutes=1),
    )
    assert state_module._merge_window_with_last_success(
        current_with_usage,
        expired_previous,
        reference_at=reference,
        last_success_captured_at=reference - timedelta(hours=1),
    ) is current_with_usage

    resetless_current = LimitWindow(name="5h")
    expired_resetless = LimitWindow(name="5h", remaining=70)
    assert state_module._merge_window_with_last_success(
        resetless_current,
        expired_resetless,
        reference_at=reference,
        last_success_captured_at=reference - timedelta(days=1),
    ) is resetless_current

    fresh_previous = LimitWindow(name="5h", remaining=70)
    assert state_module._merge_window_with_last_success(
        resetless_current,
        fresh_previous,
        reference_at=reference,
        current_captured_at=reference,
        last_success_captured_at=reference,
    ) is fresh_previous

    resetful_current = LimitWindow(
        name="5h", reset_at=reference + timedelta(hours=1)
    )
    assert state_module._merge_window_with_last_success(
        resetful_current,
        expired_resetless,
        reference_at=reference,
        current_captured_at=reference,
        last_success_captured_at=reference - timedelta(days=1),
    ) is resetful_current


def test_state_window_identity_and_duration_guards(monkeypatch):
    weekly_wrong_duration = LimitWindow(
        name="weekly", duration_seconds=18_000, remaining=90
    )
    assert state_module._window_identity_key(weekly_wrong_duration) is None
    overlong = LimitWindow(
        name=f"{state_module.MAX_WINDOW_SECONDS + 1}s",
        duration_seconds=state_module.MAX_WINDOW_SECONDS + 1,
    )
    assert state_module._window_identity_key(overlong) is None
    assert state_module._window_identity_key(
        LimitWindow(name="", duration_seconds=1)
    ) == 1

    unknown = LimitWindow(name="custom", duration_seconds=1)
    assert state_module._window_duration_matches(weekly_wrong_duration, unknown) is False
    assert state_module._window_duration_matches(
        LimitWindow(name="5h", remaining=90),
        LimitWindow(name="weekly", remaining=80),
    ) is False
    monkeypatch.setattr(state_module, "_window_kind", lambda _window: "weekly")
    assert state_module._window_identity_key(
        LimitWindow(name="", duration_seconds=1)
    ) is None
    monkeypatch.setattr(state_module, "WINDOW_DURATIONS", {"weekly": 1})
    assert state_module._window_duration_matches(
        LimitWindow(name="weekly", duration_seconds=604800, remaining=90),
        LimitWindow(name="weekly", duration_seconds=604800, remaining=80),
    ) is False


def test_state_window_kind_handles_unknown_identity_and_raw_duration():
    assert state_module._window_kind(None) is None
    assert state_module._window_kind(
        LimitWindow(name="5h", duration_seconds=604800)
    ) is None
    assert state_module._window_kind(
        LimitWindow(name="weekly", duration_seconds=18_000)
    ) is None
    assert state_module._window_kind(
        LimitWindow(name="", duration_seconds=18_000)
    ) == "five_hour"


def test_state_window_duration_and_expiry_defensive_guards(monkeypatch):
    reference = datetime(2026, 7, 16, 4, tzinfo=UTC)
    assert state_module._window_duration_seconds(LimitWindow(name="5h", raw="{}")) is None

    def fail_float(_value):
        raise ValueError("synthetic float marker")

    monkeypatch.setattr(state_module, "float", fail_float, raising=False)
    assert state_module._window_duration_seconds(
        LimitWindow(name="", raw='{"limit_window_seconds": 18000}')
    ) is None

    assert state_module._window_reset_expired(None, reference) is False
    assert state_module._cached_window_expired(
        object(), captured_at=reference, reference_at=reference
    ) is True
    resetful = LimitWindow(name="5h", remaining=90, reset_at=reference + timedelta(hours=1))
    assert state_module._cached_window_expired(
        resetful, captured_at=None, reference_at=reference
    ) is True
    resetless = LimitWindow(name="5h", remaining=90)
    assert state_module._cached_window_expired(
        resetless, captured_at=None, reference_at=reference
    ) is True

    monkeypatch.setattr(
        state_module,
        "_localize_datetime",
        lambda _value: (_ for _ in ()).throw(RuntimeError("synthetic localization marker")),
    )
    assert state_module._cached_window_expired(
        resetless, captured_at=reference, reference_at=reference
    ) is True


def test_state_localize_datetime_handles_timezone_without_offset():
    class _NoOffset(tzinfo):
        def utcoffset(self, _value):
            return None

    localized = _localize_datetime(datetime(2026, 7, 16, 4, tzinfo=_NoOffset()))

    assert localized.tzinfo is state_module.LOCAL_TZ


def test_backend_identity_rejects_browser_snapshot_without_right_identity():
    left = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now(UTC),
        backend_used="browser",
        backend_user_id="user",
    )
    right = replace(left, backend_user_id=None, backend_account_id=None)

    assert backend_identity_matches(left, right) is False


def test_state_pool_parser_rejects_window_shape_and_availability_type():
    base = {
        "key": "main",
        "windows": [],
        "available": True,
    }
    assert state_module._pool_from_dict({**base, "windows": "invalid"}) is None
    assert state_module._pool_from_dict(
        {**base, "windows": [{"name": "", "duration_seconds": 0}]}
    ) is None
    assert state_module._pool_from_dict({**base, "available": "true"}) is None


def test_state_snapshot_small_helpers_cover_empty_and_invalid_values():
    assert state_module._snapshot_window_name(None) == ""
    assert state_module._snapshot_window_name("") == ""
    assert state_module._window_had_invalid_cached_value(
        {"remaining": 101},
        LimitWindow(name="5h", limit=100, remaining=50),
    ) is False
    assert state_module._optional_bool(True) is True
    assert state_module._optional_bool("true") is None
    with pytest.raises(ValueError, match="captured_at must be a datetime"):
        _saved_datetime(None)


@pytest.mark.parametrize("value", ["main\u0080", "main\u009f"])
def test_state_snapshot_identity_rejects_c1_controls(value):
    assert state_module._optional_snapshot_identity(value, limit=120) is None


def test_state_configured_provenance_rejects_backend_configured_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "backend_configured" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic configured backend hook")
            return super().__getattribute__(name)

    usage = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
    )
    object.__setattr__(usage, "ready", True)

    assert backend_provenance_matches_configured(usage, "direct") is False


def test_state_configured_provenance_rejects_backend_used_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "backend_used" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic used backend hook")
            return super().__getattribute__(name)

    usage = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
    )
    object.__setattr__(usage, "ready", True)

    assert backend_provenance_matches_configured(usage, "direct") is False


def test_state_configured_provenance_guard_fails_closed(monkeypatch):
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
    )

    def raise_guard(_usage):
        raise RuntimeError("synthetic provenance guard")

    monkeypatch.setattr(state_module, "_backend_provenance_fields_valid", raise_guard)

    assert backend_provenance_matches_configured(usage, "direct") is False


def test_state_backend_provenance_guard_fails_closed(monkeypatch):
    usage = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
    )

    def raise_guard(_usage):
        raise RuntimeError("synthetic provenance guard")

    monkeypatch.setattr(state_module, "_backend_provenance_is_complete", raise_guard)

    assert backend_provenance_matches(usage, usage) is False


def test_state_provenance_fields_guard_rejects_configured_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "backend_configured" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic configured backend hook")
            return super().__getattribute__(name)

    usage = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
    )
    object.__setattr__(usage, "ready", True)

    assert state_module._backend_provenance_fields_valid(usage) is False


def test_state_provenance_complete_guard_rejects_configured_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "backend_configured" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic configured backend hook")
            return super().__getattribute__(name)

    usage = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
    )
    object.__setattr__(usage, "ready", True)

    assert state_module._backend_provenance_is_complete(usage) is False


def test_state_fallback_proof_rejects_reason_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "fallback_reason" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic fallback reason hook")
            return super().__getattribute__(name)

    usage = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="app-server",
        backend_used="direct",
    )
    object.__setattr__(usage, "ready", True)

    assert state_module._has_backend_fallback_proof(usage) is False


def test_state_backend_provenance_matches_rejects_left_backend_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "backend_used" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic left backend hook")
            return super().__getattribute__(name)

    left = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
    )
    right = replace(left)
    object.__setattr__(left, "ready", True)

    assert backend_provenance_matches(left, right) is False


def test_state_backend_identity_matches_rejects_left_backend_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "backend_used" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic left backend hook")
            return super().__getattribute__(name)

    left = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-id",
    )
    right = replace(left)
    object.__setattr__(left, "ready", True)

    assert backend_identity_matches(left, right) is False


def test_state_backend_identity_matches_rejects_right_account_hook():
    class BrokenUsage(AccountUsage):
        ready = False

        def __getattribute__(self, name):
            if name == "backend_account_id" and object.__getattribute__(self, "ready"):
                raise RuntimeError("synthetic right account hook")
            return super().__getattribute__(name)

    left = AccountUsage(
        account_id="account",
        label="Account",
        captured_at=datetime.now().astimezone(),
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-id",
    )
    right = BrokenUsage(
        account_id="account",
        label="Account",
        captured_at=left.captured_at,
        backend_configured="direct",
        backend_used="direct",
        backend_account_id="account-id",
    )
    object.__setattr__(right, "ready", True)

    assert backend_identity_matches(left, right) is False


def test_state_backend_value_guard_rejects_equality_hook():
    class BrokenValue(str):
        def __eq__(self, _other):
            raise RuntimeError("synthetic backend equality hook")

    assert (
        state_module._backend_value_valid(BrokenValue("direct"), state_module.KNOWN_BACKENDS)
        is False
    )


def test_state_backend_value_guard_rejects_hash_hook():
    class BrokenValue(str):
        def __hash__(self):
            raise RuntimeError("synthetic backend hash hook")

    assert (
        state_module._backend_value_valid(BrokenValue("direct"), state_module.KNOWN_BACKENDS)
        is False
    )


class _StateLocksCloseFailure:
    def __init__(self, message="synthetic lock close marker"):
        self.message = message

    def close(self):
        raise RuntimeError(self.message)


def test_state_transaction_commit_lock_close_failure_marks_closed(tmp_path):
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=None,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=_StateLocksCloseFailure(),  # type: ignore[arg-type]
    )

    with pytest.raises(RuntimeError, match="lock close"):
        transaction.commit()

    assert transaction.closed is True


def test_state_transaction_commit_cleanup_and_lock_close_failure_marks_closed(
    tmp_path,
):
    transaction_dir = tmp_path / "transaction"
    transaction_dir.mkdir()
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=transaction_dir,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=_StateLocksCloseFailure(),  # type: ignore[arg-type]
    )

    with pytest.raises(RuntimeError, match="lock close"):
        transaction.commit()

    assert transaction.closed is True
    assert not transaction_dir.exists()


def test_state_transaction_rollback_lock_close_failure_is_grouped(tmp_path):
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=None,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=_StateLocksCloseFailure(),  # type: ignore[arg-type]
    )

    with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed") as exc:
        transaction.rollback()

    assert any("lock close" in str(error) for error in exc.value.exceptions)
    assert transaction.closed is True


def test_state_transaction_rollback_keeps_generation_and_lock_errors(tmp_path, monkeypatch):
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=None,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=_StateLocksCloseFailure(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        state_module,
        "_restore_generation_state",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("generation rollback marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed") as exc:
        transaction.rollback()

    messages = [str(error) for error in exc.value.exceptions]
    assert any("generation rollback marker" in message for message in messages)
    assert any("lock close" in message for message in messages)
    assert transaction.closed is True


def test_state_transaction_rollback_keeps_cleanup_and_lock_errors(tmp_path, monkeypatch):
    transaction_dir = tmp_path / "transaction"
    transaction_dir.mkdir()
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=transaction_dir,
        moved=[],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=_StateLocksCloseFailure(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        state_module,
        "_remove_state_transaction_dir",
        lambda _path: (_ for _ in ()).throw(RuntimeError("transaction cleanup marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed") as exc:
        transaction.rollback()

    messages = [str(error) for error in exc.value.exceptions]
    assert any("transaction cleanup marker" in message for message in messages)
    assert any("lock close" in message for message in messages)
    assert transaction.closed is True


def test_state_transaction_rollback_keeps_restore_and_lock_errors(tmp_path, monkeypatch):
    target = tmp_path / "target.json"
    backup = tmp_path / "backup.json"
    backup.write_text("backup", encoding="utf-8")
    transaction = state_module._StateDeleteTransaction(
        transaction_dir=None,
        moved=[(target, backup)],
        generation_path=tmp_path / "generation.json",
        generation_before=None,
        locks=_StateLocksCloseFailure(),  # type: ignore[arg-type]
    )
    original_rename = Path.rename

    def fail_restore(path, destination):
        if path == backup:
            raise OSError("backup restore marker")
        return original_rename(path, destination)

    monkeypatch.setattr(Path, "rename", fail_restore)

    with pytest.raises(BaseExceptionGroup, match="state deletion rollback failed") as exc:
        transaction.rollback()

    messages = [str(error) for error in exc.value.exceptions]
    assert any("backup restore marker" in message for message in messages)
    assert any("lock close" in message for message in messages)
    assert transaction.closed is True


def test_state_early_rollback_keeps_primary_and_lock_close_errors(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    snapshot = root / "snapshots"
    snapshot.write_text("not a directory", encoding="utf-8")

    class FailingExitStack(state_module.ExitStack):
        def close(self):
            raise RuntimeError("lock close marker")

    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: root / "current")
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(state_module, "ExitStack", FailingExitStack)

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed") as exc:
        state_module._remove_account_state_unlocked("account")

    messages = [str(error) for error in exc.value.exceptions]
    assert any("snapshot path directory" in message for message in messages)
    assert any("lock close marker" in message for message in messages)


def test_state_early_generation_failure_keeps_lock_close_error(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").write_text("snapshot", encoding="utf-8")

    class FailingExitStack(state_module.ExitStack):
        def close(self):
            raise RuntimeError("lock close marker")

    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(state_module, "ExitStack", FailingExitStack)
    monkeypatch.setattr(
        state_module,
        "_increment_state_generation",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("generation increment marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed") as exc:
        state_module._remove_account_state_unlocked("account")

    messages = [str(error) for error in exc.value.exceptions]
    assert any("generation increment marker" in message for message in messages)
    assert any("lock close marker" in message for message in messages)


def test_state_early_rollback_restore_failure_keeps_lock_close_error(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").write_text("snapshot", encoding="utf-8")

    class FailingExitStack(state_module.ExitStack):
        def close(self):
            raise RuntimeError("lock close marker")

    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(state_module, "ExitStack", FailingExitStack)
    monkeypatch.setattr(
        state_module,
        "_increment_state_generation",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("generation increment marker")),
    )
    monkeypatch.setattr(
        state_module,
        "_restore_generation_state",
        lambda *_args: (_ for _ in ()).throw(ValueError("generation restore marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed") as exc:
        state_module._remove_account_state_unlocked("account")

    messages = [str(error) for error in exc.value.exceptions]
    assert any("generation increment marker" in message for message in messages)
    assert any("generation restore marker" in message for message in messages)
    assert any("lock close marker" in message for message in messages)


def test_state_early_cleanup_failure_keeps_lock_close_error(tmp_path, monkeypatch):
    root = tmp_path / "state"
    snapshot = root / "snapshots"
    current = root / "current"
    debug = root / "debug"
    for directory in (root, snapshot, current, debug):
        directory.mkdir()
    (snapshot / "account.json").write_text("snapshot", encoding="utf-8")

    class FailingExitStack(state_module.ExitStack):
        def close(self):
            raise RuntimeError("lock close marker")

    monkeypatch.setattr(state_module, "default_state_dir", lambda: root)
    monkeypatch.setattr(state_module, "default_snapshot_dir", lambda: snapshot)
    monkeypatch.setattr(state_module, "default_current_dir", lambda: current)
    monkeypatch.setattr(state_module, "private_path_lock", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(state_module, "ExitStack", FailingExitStack)
    monkeypatch.setattr(
        state_module,
        "_increment_state_generation",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("generation increment marker")),
    )
    monkeypatch.setattr(
        state_module,
        "_remove_state_transaction_dir",
        lambda _path: (_ for _ in ()).throw(ValueError("transaction cleanup marker")),
    )

    with pytest.raises(BaseExceptionGroup, match="state cleanup rollback failed") as exc:
        state_module._remove_account_state_unlocked("account")

    messages = [str(error) for error in exc.value.exceptions]
    assert any("generation increment marker" in message for message in messages)
    assert any("transaction cleanup marker" in message for message in messages)
    assert any("lock close marker" in message for message in messages)


def test_state_generation_maps_generic_ancestor_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        state_module,
        "assert_no_symlink_ancestors",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic generation ancestor marker")
        ),
    )

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(tmp_path / "generation.json", "account")


def test_state_generation_maps_generic_exists_error(monkeypatch):
    class BrokenPath:
        def exists(self):
            raise RuntimeError("synthetic generation exists marker")

    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_a, **_k: None)

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(BrokenPath(), "account")


def test_state_generation_maps_generic_symlink_error(monkeypatch):
    class BrokenPath:
        def exists(self):
            return False

        def is_symlink(self):
            raise RuntimeError("synthetic generation symlink marker")

    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_a, **_k: None)

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(BrokenPath(), "account")


def test_state_generation_maps_generic_reader_error(tmp_path, monkeypatch):
    path = tmp_path / "generation.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        state_module,
        "read_private_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic generation reader marker")
        ),
    )

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(path, "account")


def test_state_generation_maps_generic_stat_error(tmp_path, monkeypatch):
    path = tmp_path / "generation.json"
    path.write_text("{}", encoding="utf-8")

    class BrokenStat:
        @property
        def st_nlink(self):
            raise RuntimeError("synthetic generation stat marker")

    monkeypatch.setattr(
        state_module,
        "read_private_text",
        lambda *_args, **_kwargs: ("{}", BrokenStat()),
    )

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(path, "account")


def test_state_generation_maps_generic_parser_error(tmp_path, monkeypatch):
    path = tmp_path / "generation.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setattr(
        state_module,
        "loads_strict",
        lambda _text: (_ for _ in ()).throw(
            RuntimeError("synthetic generation parser marker")
        ),
    )

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(path, "account")


def test_state_generation_maps_generic_account_getter(tmp_path, monkeypatch):
    path = tmp_path / "generation.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o600)

    class BrokenPayload(dict):
        def get(self, _key, _default=None):
            raise RuntimeError("synthetic generation payload marker")

    monkeypatch.setattr(state_module, "loads_strict", lambda _text: BrokenPayload())

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(path, "account")


def test_state_generation_maps_generic_generation_getter(tmp_path, monkeypatch):
    path = tmp_path / "generation.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o600)

    class BrokenPayload(dict):
        def get(self, key, default=None):
            if key == "account":
                return "account"
            raise RuntimeError("synthetic generation value marker")

    monkeypatch.setattr(state_module, "loads_strict", lambda _text: BrokenPayload())

    with pytest.raises(ValueError, match="state generation is invalid"):
        state_module._read_state_generation(path, "account")


def test_state_generation_increment_maps_generic_ancestor_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        state_module,
        "assert_no_symlink_ancestors",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic generation directory ancestor marker")
        ),
    )

    with pytest.raises(ValueError, match="state generation directory is invalid"):
        state_module._increment_state_generation("account", tmp_path)


def test_state_generation_increment_maps_generic_directory_metadata_error(
    tmp_path, monkeypatch
):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_a, **_k: None)
    original_is_symlink = Path.is_symlink
    generation_dir = root / "generations"

    def fail_generation_is_symlink(path):
        if path == generation_dir:
            raise RuntimeError("synthetic generation directory symlink marker")
        return original_is_symlink(path)

    monkeypatch.setattr(Path, "is_symlink", fail_generation_is_symlink)

    with pytest.raises(ValueError, match="state generation directory is invalid"):
        state_module._increment_state_generation("account", root)


def test_state_generation_increment_maps_generic_prepare_error(tmp_path, monkeypatch):
    monkeypatch.setattr(state_module, "assert_no_symlink_ancestors", lambda *_a, **_k: None)
    monkeypatch.setattr(
        state_module,
        "ensure_private_directory",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic generation directory prepare marker")
        ),
    )

    with pytest.raises(ValueError, match="could not secure state generation directory"):
        state_module._increment_state_generation("account", tmp_path)


def test_load_usage_maps_generic_directory_join_error():
    class BrokenDirectory:
        def __truediv__(self, _name):
            raise RuntimeError("synthetic snapshot path join marker")

    assert state_module._load_usage("account", BrokenDirectory()) is None


def test_load_usage_maps_generic_path_exists_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    original_exists = Path.exists

    def fail_exists(candidate):
        if candidate == path:
            raise RuntimeError("synthetic snapshot exists marker")
        return original_exists(candidate)

    monkeypatch.setattr(Path, "exists", fail_exists)

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_reader_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        state_module,
        "read_private_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic snapshot reader marker")
        ),
    )

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_stat_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    path.write_text("{}", encoding="utf-8")

    class BrokenStat:
        @property
        def st_nlink(self):
            raise RuntimeError("synthetic snapshot stat marker")

    monkeypatch.setattr(
        state_module,
        "read_private_text",
        lambda *_args, **_kwargs: ("{}", BrokenStat()),
    )

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_parser_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        state_module,
        "loads_strict",
        lambda _text: (_ for _ in ()).throw(
            RuntimeError("synthetic snapshot parser marker")
        ),
    )

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_payload_getter(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    path.write_text("{}", encoding="utf-8")

    class BrokenPayload(dict):
        def get(self, _key, _default=None):
            raise RuntimeError("synthetic snapshot payload marker")

    monkeypatch.setattr(state_module, "loads_strict", lambda _text: BrokenPayload())

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_usage_parser_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    _write_trusted_snapshot(path, {"account": "account"})
    monkeypatch.setattr(
        state_module,
        "usage_from_dict",
        lambda _payload: (_ for _ in ()).throw(
            RuntimeError("synthetic snapshot usage marker")
        ),
    )

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_provenance_complete_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    _write_trusted_snapshot(path, {"account": "account"})
    monkeypatch.setattr(
        state_module,
        "_backend_provenance_is_complete",
        lambda _usage: (_ for _ in ()).throw(
            RuntimeError("synthetic snapshot provenance marker")
        ),
    )

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_configured_provenance_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    _write_trusted_snapshot(path, {"account": "account"})
    monkeypatch.setattr(state_module, "_backend_provenance_is_complete", lambda _usage: True)
    monkeypatch.setattr(
        state_module,
        "backend_provenance_matches_configured",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic configured provenance marker")
        ),
    )

    assert state_module._load_usage("account", tmp_path) is None


def test_load_usage_maps_generic_generation_reader_error(tmp_path, monkeypatch):
    path = tmp_path / "account.json"
    _write_trusted_snapshot(path, {"account": "account"})
    monkeypatch.setattr(
        state_module,
        "_read_state_generation",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic snapshot generation marker")
        ),
    )

    assert state_module._load_usage("account", tmp_path) is None
