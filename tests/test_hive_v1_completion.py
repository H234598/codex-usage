import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from codex_usage import hive_v1_completion as hive
from codex_usage import private_io
from codex_usage.integration_snapshot import read_current_usage_records_with_binding
from codex_usage.models import Account, AccountUsage, LimitWindow
from codex_usage.state import default_current_dir, load_current_usage, save_current_usage

APPROVED = "a" * 64
RELEASE = "b" * 64
ACCOUNT = "fixture-backend-account"


def test_journal_uses_systemd_boot_descriptor(monkeypatch):
    def run(command, **kwargs):
        assert "--boot=0123456789abcdef0123456789abcdef" in command
        assert kwargs["check"] is True
        return SimpleNamespace(stdout=b"entry")

    monkeypatch.setattr(hive.subprocess, "run", run)
    assert hive._journal("01234567-89ab-cdef-0123-456789abcdef") == b"entry"


def _event(boot, observed, model_id="gpt-6-sol"):
    record = {
        "schema_version": 1,
        "activation_id": "1" * 32,
        "boot_id": boot,
        "release_manifest_sha256": RELEASE,
        "preparation_sha256": "c" * 64,
        "approved_journal_sha256": APPROVED,
        "consumed_journal_sha256": "d" * 64,
        "account_id": "GPT1",
        "backend_account_sha256": sha256(ACCOUNT.encode()).hexdigest(),
        "credential_binding_sha256": "e" * 64,
        "catalog_observed_at": hive._utc_text(observed),
        "turn_invocation_id": "2" * 32,
        "resume_invocation_id": "3" * 32,
        "model": model_id,
        "reasoning": "low",
    }
    return {
        "_BOOT_ID": boot.replace("-", ""),
        "_UID": "0",
        "_SYSTEMD_UNIT": "the-hive-home-broker.service",
        "_SYSTEMD_INVOCATION_ID": "4" * 32,
        "__REALTIME_TIMESTAMP": str(int(observed.timestamp() * 1_000_000) + 1_000_000),
        "MESSAGE": hive._PREFIX + json.dumps(record, sort_keys=True, separators=(",", ":")),
    }


def _line(event):
    return json.dumps(event).encode() + b"\n"


@pytest.mark.parametrize(
    "change",
    (
        {"_UID": "1000"},
        {"_SYSTEMD_UNIT": "some-other.service"},
        {"_SYSTEMD_INVOCATION_ID": "2" * 32},
        {"_BOOT_ID": "1" * 32},
        {"__REALTIME_TIMESTAMP": "1"},
    ),
)
def test_native_completion_requires_trusted_current_root_journal_metadata(change):
    now = datetime.now(UTC)
    boot = "01234567-89ab-cdef-0123-456789abcdef"
    event = _event(boot, now - timedelta(seconds=2))
    with pytest.raises(ValueError):
        hive._completion_from_journal(_line(event | change), boot, APPROVED, RELEASE, now)


def test_native_completion_rejects_repeated_expired_and_different_approval():
    now = datetime.now(UTC)
    boot = "01234567-89ab-cdef-0123-456789abcdef"
    valid = _line(_event(boot, now - timedelta(seconds=2)))
    assert hive._completion_from_journal(valid, boot, APPROVED, RELEASE, now)
    with pytest.raises(ValueError):
        hive._completion_from_journal(valid * 2, boot, APPROVED, RELEASE, now)
    with pytest.raises(ValueError):
        hive._completion_from_journal(valid, boot, APPROVED, "1" * 64, now)
    with pytest.raises(ValueError):
        hive._completion_from_journal(valid, boot, "0" * 64, RELEASE, now)
    with pytest.raises(ValueError):
        hive._completion_from_journal(valid, boot, APPROVED, RELEASE, now + timedelta(minutes=15))


def test_native_completion_rejects_models_outside_the_bound_sol_route():
    now = datetime.now(UTC)
    boot = "01234567-89ab-cdef-0123-456789abcdef"
    event = _event(boot, now - timedelta(seconds=2), "gpt-6-luna")
    with pytest.raises(ValueError):
        hive._completion_from_journal(_line(event), boot, APPROVED, RELEASE, now)


@pytest.mark.parametrize("model_id", ("gpt-6-sol", "gpt-6.2-sol"))
def test_import_updates_only_the_current_model_evidence_for_matching_account(
    monkeypatch, tmp_path, model_id
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(
        private_io, "pwd", SimpleNamespace(getpwuid=lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    )
    now = datetime.now(UTC)
    observed = now - timedelta(seconds=2)
    monkeypatch.setattr(hive, "_journal", lambda boot: _line(_event(boot, observed, model_id)))
    account = Account("GPT1", "GPT1", "/unused", backend="app-server")
    current = AccountUsage(
        account_id=account.id,
        label=account.label,
        captured_at=now - timedelta(minutes=2),
        weekly=LimitWindow("weekly", percent=20.0, reset_at=now + timedelta(days=1)),
        backend_used="app-server",
        backend_configured="app-server",
        backend_account_id=ACCOUNT,
        backend_user_id="same-user",
    )
    save_current_usage(current)
    before = load_current_usage(account.id)

    monkeypatch.setattr(hive, "auth_identity_for_account", lambda _: ("same-user", "other"))
    with pytest.raises(hive.HiveV1CompletionError):
        hive.import_hive_v1_completion(account, APPROVED, RELEASE)
    assert load_current_usage(account.id) == before

    monkeypatch.setattr(hive, "auth_identity_for_account", lambda _: ("different-user", ACCOUNT))
    with pytest.raises(hive.HiveV1CompletionError):
        hive.import_hive_v1_completion(account, APPROVED, RELEASE)
    assert load_current_usage(account.id) == before

    monkeypatch.setattr(hive, "auth_identity_for_account", lambda _: ("same-user", ACCOUNT))
    assert hive.import_hive_v1_completion(account, APPROVED, RELEASE)
    after = load_current_usage(account.id)
    assert after.as_dict() == before.as_dict()
    assert after.state_generation == before.state_generation
    snapshot = read_current_usage_records_with_binding(default_current_dir())
    capabilities = snapshot.model_capabilities_at(now)
    assert capabilities == {
        "capability_schema_version": 1,
        "entries": [
            {
                "account_id": "GPT1",
                "model_id": model_id,
                "runner_id": "codex_cli",
                "catalog_observed_at": hive._utc_text(observed),
                "catalog_fresh_until": hive._utc_text(observed + timedelta(hours=1)),
                "catalog_visible": True,
                "meter_visible": True,
                "runner_invocable": True,
                "supported_in_api": True,
            },
        ],
    }
    assert not hive.import_hive_v1_completion(account, APPROVED, RELEASE)
    assert snapshot.model_capabilities_at(now + timedelta(minutes=15)) == capabilities
    assert snapshot.model_capabilities_at(observed + timedelta(hours=1)) is None

    refreshed = replace(current, captured_at=now, model_capability_catalog=())
    save_current_usage(refreshed)
    assert not load_current_usage(account.id).model_capability_observations
    monkeypatch.setattr(hive, "fetch_account_usage_app_server", lambda *_, **__: refreshed)
    with pytest.raises(hive.HiveV1CompletionError, match="neuere GPT1-Kontostand"):
        hive.import_hive_v1_completion(account, APPROVED, RELEASE)
    assert not load_current_usage(account.id).model_capability_observations

    confirmed = replace(refreshed, model_capability_catalog=(model_id,))
    monkeypatch.setattr(hive, "fetch_account_usage_app_server", lambda *_, **__: confirmed)
    assert hive.import_hive_v1_completion(account, APPROVED, RELEASE)
    restored = load_current_usage(account.id)
    assert restored.captured_at == refreshed.captured_at
    assert restored.model_capability_observations == tuple(capabilities["entries"])
