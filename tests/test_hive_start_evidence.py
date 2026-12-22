from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest

from codex_usage import hive_start_evidence as evidence
from codex_usage import state as usage_state
from codex_usage.cli import main
from codex_usage.config import AppConfig
from codex_usage.models import Account, AccountUsage, LimitWindow
from codex_usage.source_lock import _source_lock_is_held, source_lock

REQUEST = "a" * 32


@pytest.fixture
def ready_quota(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    (data / "codex-usage").mkdir(mode=0o700)
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setattr(
        "codex_usage.private_io.pwd.getpwuid",
        lambda _: SimpleNamespace(pw_dir=str(tmp_path)),
    )
    now = datetime.now(UTC)
    account = Account("GPT1", "GPT1", "/unused", backend="app-server")
    quota = AccountUsage(
        account_id=account.id,
        label=account.label,
        captured_at=now,
        weekly=LimitWindow("weekly", percent=20.0, reset_at=now + timedelta(days=1)),
        backend_used="app-server",
        backend_configured="app-server",
        backend_account_id="synthetic-account",
        backend_user_id="synthetic-user",
        state_generation=0,
    )
    storage = {"current": quota}
    monkeypatch.setattr(evidence, "default_state_dir", lambda: tmp_path)
    monkeypatch.setattr(evidence, "load_state_generation", lambda *args, **kwargs: 0)
    monkeypatch.setattr(evidence, "load_current_usage", lambda _: storage["current"])
    monkeypatch.setattr(
        evidence, "auth_identity_for_account", lambda _: ("synthetic-user", "synthetic-account")
    )
    return AppConfig(accounts=[account]), storage, tmp_path


def _with_proof(usage, model_id="gpt-6-sol"):
    observed = usage.captured_at
    return replace(
        usage,
        model_capability_observations=(
            {
                "account_id": "GPT1",
                "model_id": model_id,
                "runner_id": "codex_cli",
                "catalog_observed_at": observed.isoformat(),
                "catalog_fresh_until": (observed + timedelta(hours=1)).isoformat(),
                "catalog_visible": True,
                "meter_visible": True,
                "runner_invocable": True,
                "supported_in_api": True,
            },
        ),
    )


def test_start_probe_is_bound_to_one_request_even_after_a_failed_probe(ready_quota, monkeypatch):
    config, state, root = ready_quota
    calls = []

    def fetch(plan, accounts, **options):
        assert plan is config
        assert [account.id for account in accounts] == ["GPT1"]
        assert options == {"hive_model_probe": "gpt-6-sol", "save_snapshots": True}
        assert (root / "hive-start-evidence" / REQUEST).is_file()
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("synthetic transport failure")
        state["current"] = _with_proof(state["current"])

    monkeypatch.setattr(evidence, "fetch_all", fetch)
    with pytest.raises(RuntimeError, match="synthetic transport failure"):
        evidence.prepare_hive_start_evidence(config, REQUEST)
    assert evidence.prepare_hive_start_evidence(config, REQUEST) == "already_attempted"
    assert len(calls) == 1
    assert evidence.prepare_hive_start_evidence(config, "b" * 32) == "observed"
    assert len(calls) == 2


def test_selected_sol_needs_its_own_proof_and_cannot_recharge_the_request(
    ready_quota, monkeypatch
):
    config, state, root = ready_quota
    state["current"] = _with_proof(state["current"])
    calls = []

    def fetch(plan, accounts, **options):
        assert plan is config
        assert [account.id for account in accounts] == ["GPT1"]
        assert options == {"hive_model_probe": "gpt-6.2-sol", "save_snapshots": True}
        assert (root / "hive-start-evidence" / REQUEST).is_file()
        calls.append(True)
        state["current"] = _with_proof(state["current"], "gpt-6.2-sol")

    monkeypatch.setattr(evidence, "fetch_all", fetch)
    with pytest.raises(ValueError, match="Ungültiges Sol-Modell"):
        evidence.prepare_hive_start_evidence(config, REQUEST, model_id="gpt-6-luna")
    assert not (root / "hive-start-evidence").exists()
    assert evidence.prepare_hive_start_evidence(
        config, REQUEST, model_id="gpt-6.2-sol",
    ) == "observed"
    assert evidence.prepare_hive_start_evidence(config, REQUEST, model_id="gpt-6.2-sol") == "reused"
    assert evidence.prepare_hive_start_evidence(
        config, REQUEST, model_id="gpt-6-sol",
    ) == "already_attempted"
    assert calls == [True]


def test_root_account_mismatch_does_not_claim_or_probe(ready_quota, monkeypatch):
    config, state, root = ready_quota
    state["current"] = _with_proof(state["current"])
    monkeypatch.setattr(evidence, "fetch_all", lambda *args, **kwargs: pytest.fail("paid probe"))
    assert evidence.prepare_hive_start_evidence(
        config, REQUEST, backend_account_sha256="b" * 64
    ) == "account_mismatch"
    assert not (root / "hive-start-evidence").exists()


def test_new_sol_revision_requires_a_bound_request(ready_quota, monkeypatch):
    config, state, root = ready_quota
    revision = "gpt-6.12-sol"
    expected_account = evidence.sha256(b"synthetic-account").hexdigest()

    def fetch(plan, accounts, **options):
        assert plan is config
        assert [account.id for account in accounts] == ["GPT1"]
        assert options == {
            "hive_model_probe": revision,
            "hive_probe_account_sha256": expected_account,
            "save_snapshots": True,
        }
        assert (root / "hive-start-evidence" / REQUEST).is_file()
        state["current"] = _with_proof(state["current"], revision)

    monkeypatch.setattr(evidence, "fetch_all", fetch)
    with pytest.raises(ValueError, match="Ungültiges Sol-Modell"):
        evidence.prepare_hive_start_evidence(config, REQUEST, model_id=revision)
    assert not (root / "hive-start-evidence").exists()
    options = {"model_id": revision, "backend_account_sha256": expected_account}
    assert evidence.prepare_hive_start_evidence(config, REQUEST, **options) == "observed"
    assert evidence.prepare_hive_start_evidence(config, REQUEST, **options) == "reused"


def test_fresh_proof_for_a_changed_account_is_rejected(ready_quota, monkeypatch):
    config, state, _ = ready_quota

    def fetch(*_args, **_kwargs):
        state["current"] = replace(
            _with_proof(state["current"]), backend_account_id="changed-account"
        )
        monkeypatch.setattr(
            evidence, "auth_identity_for_account", lambda _: ("synthetic-user", "changed-account")
        )

    monkeypatch.setattr(evidence, "fetch_all", fetch)
    assert evidence.prepare_hive_start_evidence(
        config, REQUEST, backend_account_sha256=evidence.sha256(b"synthetic-account").hexdigest()
    ) == "account_mismatch"


def test_verify_only_requires_a_matching_proof_without_probing(ready_quota, monkeypatch):
    config, state, root = ready_quota
    expected_account = evidence.sha256(b"synthetic-account").hexdigest()
    monkeypatch.setattr(evidence, "fetch_all", lambda *args, **kwargs: pytest.fail("paid probe"))
    monkeypatch.setattr(evidence, "account_lock", lambda *args: pytest.fail("probe lock"))
    options = {"backend_account_sha256": expected_account, "verify_only": True}
    with pytest.raises(ValueError, match="source lock is unavailable"):
        evidence.prepare_hive_start_evidence(config, REQUEST, **options)
    with source_lock(root):
        pass
    before = set(root.iterdir())
    eligible = evidence._eligible_usage

    def checked_usage(account, now, *, source_lock_held):
        assert _source_lock_is_held(root)
        assert source_lock_held
        return eligible(account, now, source_lock_held=source_lock_held)

    monkeypatch.setattr(evidence, "_eligible_usage", checked_usage)
    assert evidence.prepare_hive_start_evidence(config, REQUEST, **options) == "proof_unavailable"
    assert not (root / "hive-start-evidence").exists()
    state["current"] = _with_proof(state["current"])
    assert evidence.prepare_hive_start_evidence(config, REQUEST, **options) == "reused"
    assert evidence.prepare_hive_start_evidence(
        config, REQUEST, backend_account_sha256="b" * 64, verify_only=True
    ) == "account_mismatch"
    assert set(root.iterdir()) == before


def test_verify_only_reads_the_actual_generation_without_account_state_lock(
    ready_quota, monkeypatch
):
    config, state, root = ready_quota
    generations = root / "generations"
    generations.mkdir(mode=0o700)
    generation = generations / "GPT1.json"
    generation.touch(mode=0o600)
    generation.write_text('{"account":"GPT1","generation":2}', encoding="utf-8")
    state["current"] = replace(_with_proof(state["current"]), state_generation=2)
    monkeypatch.setattr(usage_state, "default_state_dir", lambda: root)
    monkeypatch.setattr(evidence, "load_state_generation", usage_state.load_state_generation)
    monkeypatch.setattr(
        usage_state, "account_state_lock", lambda *_: pytest.fail("writable account lock")
    )
    monkeypatch.setattr(evidence, "fetch_all", lambda *args, **kwargs: pytest.fail("paid probe"))
    with source_lock(root):
        pass

    assert evidence.prepare_hive_start_evidence(config, REQUEST, verify_only=True) == "reused"
    state["current"] = replace(state["current"], state_generation=1)
    assert (
        evidence.prepare_hive_start_evidence(config, REQUEST, verify_only=True)
        == "quota_unavailable"
    )
    with pytest.raises(ValueError, match="requires held source lock"):
        usage_state.load_state_generation("GPT1", source_lock_held=True)


def test_reused_observation_never_turns_into_a_retry_charge(ready_quota, monkeypatch):
    config, state, _ = ready_quota
    original = state["current"]
    state["current"] = _with_proof(original)
    monkeypatch.setattr(evidence, "fetch_all", lambda *args, **kwargs: pytest.fail("paid probe"))
    assert evidence.prepare_hive_start_evidence(config, REQUEST) == "reused"
    state["current"] = original
    assert evidence.prepare_hive_start_evidence(config, REQUEST) == "already_attempted"


def test_concurrent_retries_share_the_one_durable_attempt(ready_quota, monkeypatch):
    config, _, _ = ready_quota
    ready = Barrier(2)
    calls = []
    monkeypatch.setattr(evidence, "fetch_all", lambda *args, **kwargs: calls.append(True))

    def prepare():
        ready.wait(timeout=5)
        return evidence.prepare_hive_start_evidence(config, REQUEST)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(prepare) for _ in range(2)]
        assert sorted(result.result(timeout=10) for result in results) == [
            "already_attempted", "unattested"
        ]
    assert calls == [True]


def test_invalid_request_and_wrong_account_do_not_claim_an_attempt(ready_quota, monkeypatch):
    config, state, root = ready_quota
    monkeypatch.setattr(evidence, "fetch_all", lambda *args, **kwargs: pytest.fail("paid probe"))
    with pytest.raises(ValueError, match="Ungültige"):
        evidence.prepare_hive_start_evidence(config, "../outside")
    state["current"] = replace(state["current"], backend_account_id="another-account")
    assert evidence.prepare_hive_start_evidence(config, REQUEST) == "quota_unavailable"
    assert not (root / "hive-start-evidence").exists()


def test_cli_exposes_the_explicit_start_request(tmp_path, monkeypatch, capsys):
    from codex_usage import cli

    config = AppConfig(accounts=[])
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    monkeypatch.setattr(
        evidence, "prepare_hive_start_evidence",
        lambda candidate, request, *, model_id, backend_account_sha256, verify_only: (
            "reused"
            if (
                candidate is config
                and request == REQUEST
                and model_id == "gpt-6.2-sol"
                and backend_account_sha256 == "c" * 64
                and verify_only
            )
            else ""
        ),
    )
    assert main(
        [
            "prepare-hive-start-evidence", "--request-id", REQUEST,
            "--model", "gpt-6.2-sol", "--backend-account-sha256", "c" * 64,
            "--verify-only",
        ]
    ) == 0
    assert capsys.readouterr().out == '{"status": "reused"}\n'
