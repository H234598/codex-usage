"""Import the installed Hive broker's one-use GPT1 model evidence."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from .app_server import HIVE_SOL_PROBE_MODELS, AppServerError, fetch_account_usage_app_server
from .direct import DirectAuthError, auth_identity_for_account
from .integration_snapshot import _main_pool_denied
from .json_utils import loads_strict
from .models import MODEL_CAPABILITY_TTL, Account
from .state import (
    _can_carry_model_observations,
    _optional_datetime,
    _save_usage,
    account_state_lock,
    backend_identity_matches,
    default_current_dir,
    load_current_usage,
)

_UNIT = "the-hive-home-broker.service"
_PREFIX = "HIVE_V1_NATIVE_COMPLETION "
_ACCOUNT = "GPT1"
_RUNNER = "codex_cli"
_TTL = timedelta(minutes=15)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_INVOCATION = re.compile(r"(?!0{32})[0-9a-f]{32}")
_BOOT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_DIGEST_FIELDS = (
    "release_manifest_sha256",
    "preparation_sha256",
    "approved_journal_sha256",
    "consumed_journal_sha256",
    "backend_account_sha256",
    "credential_binding_sha256",
)
_INVOCATION_FIELDS = ("activation_id", "turn_invocation_id", "resume_invocation_id")
_FIELDS = frozenset(
    (
        *_DIGEST_FIELDS,
        *_INVOCATION_FIELDS,
        "schema_version",
        "boot_id",
        "account_id",
        "catalog_observed_at",
        "model",
        "reasoning",
    )
)


class HiveV1CompletionError(ValueError):
    """The owner could not attach the completion to the current account."""


@dataclass(frozen=True)
class _Completion:
    observed_at: datetime
    backend_account_sha256: str
    model_id: str


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _utc_text(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _journal(boot_id: str) -> bytes:
    return subprocess.run(
        [
            "/usr/bin/journalctl",
            "--system",
            f"--boot={boot_id.replace('-', '')}",
            "--no-pager",
            "--output=json",
            "--output-fields=MESSAGE,_UID,_SYSTEMD_UNIT,_SYSTEMD_INVOCATION_ID,_BOOT_ID",
            f"--grep=^{_PREFIX}",
            "--lines=8",
            "_UID=0",
            f"_SYSTEMD_UNIT={_UNIT}",
        ],
        capture_output=True,
        timeout=5,
        check=True,
    ).stdout


def _completion_from_journal(
    raw: bytes, boot_id: str, approved_sha256: str, release_sha256: str, now: datetime
) -> _Completion:
    if not raw or len(raw) > 64 * 1024:
        raise ValueError
    candidates = []
    for line in raw.splitlines():
        event = loads_strict(line)
        if (
            type(event) is not dict
            or event.get("_BOOT_ID") != boot_id.replace("-", "")
            or event.get("_UID") != "0"
            or event.get("_SYSTEMD_UNIT") != _UNIT
            or not _matches(_INVOCATION, event.get("_SYSTEMD_INVOCATION_ID"))
            or not _matches(re.compile(r"[0-9]{1,20}"), event.get("__REALTIME_TIMESTAMP"))
        ):
            raise ValueError
        message = event.get("MESSAGE")
        if type(message) is not str or not message.startswith(_PREFIX):
            raise ValueError
        encoded = message.removeprefix(_PREFIX)
        record = loads_strict(encoded)
        if type(record) is not dict:
            raise ValueError
        if record.get("approved_journal_sha256") != approved_sha256:
            continue
        if (
            record.keys() != _FIELDS
            or json.dumps(record, sort_keys=True, separators=(",", ":")) != encoded
            or type(record["schema_version"]) is not int
            or record["schema_version"] != 1
            or record["boot_id"] != boot_id
            or record["release_manifest_sha256"] != release_sha256
            or record["consumed_journal_sha256"] == approved_sha256
            or record["account_id"] != _ACCOUNT
            or record["model"] not in HIVE_SOL_PROBE_MODELS
            or record["reasoning"] != "low"
            or not all(_matches(_DIGEST, record[key]) for key in _DIGEST_FIELDS)
            or not all(_matches(_INVOCATION, record[key]) for key in _INVOCATION_FIELDS)
            or record["turn_invocation_id"] == record["resume_invocation_id"]
            or event["_SYSTEMD_INVOCATION_ID"]
            in (record["turn_invocation_id"], record["resume_invocation_id"])
        ):
            raise ValueError
        observed_text = record["catalog_observed_at"]
        if type(observed_text) is not str:
            raise ValueError
        observed = datetime.fromisoformat(observed_text)
        emitted = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
            microseconds=int(event["__REALTIME_TIMESTAMP"])
        )
        if (
            observed.tzinfo is not UTC
            or _utc_text(observed) != observed_text
            or not now - _TTL < observed <= emitted <= now
        ):
            raise ValueError
        candidates.append(_Completion(observed, record["backend_account_sha256"], record["model"]))
    if len(candidates) != 1:
        raise ValueError
    return candidates[0]


def import_hive_v1_completion(account: Account, approved_sha256: str, release_sha256: str) -> bool:
    """Persist only model evidence, leaving ordinary quota with its existing owner."""
    if (
        account.id != _ACCOUNT
        or account.backend != "app-server"
        or not _matches(_DIGEST, approved_sha256)
        or not _matches(_DIGEST, release_sha256)
    ):
        raise HiveV1CompletionError("Ungültige Hive-Freigabe oder Kontobindung.")
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        if not _matches(_BOOT_ID, boot):
            raise ValueError
        raw = _journal(boot)
        completion = _completion_from_journal(
            raw, boot, approved_sha256, release_sha256, datetime.now(UTC)
        )
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as exc:
        raise HiveV1CompletionError(
            "Kein gültiger Hive-Abschluss im aktuellen Systemjournal."
        ) from exc

    with account_state_lock(_ACCOUNT):
        current = load_current_usage(_ACCOUNT)
        now = datetime.now(UTC)
        try:
            user_id, account_id = auth_identity_for_account(account)
            if (
                not account_id
                or sha256(account_id.encode("ascii")).hexdigest()
                != completion.backend_account_sha256
                or current is None
                or current.backend_account_id != account_id
                or (user_id and current.backend_user_id and current.backend_user_id != user_id)
                or not _can_carry_model_observations(current)
                or _main_pool_denied(current)
                or not now - _TTL < current.captured_at <= now
                or not now - _TTL < completion.observed_at <= now
            ):
                raise ValueError
        except (DirectAuthError, ValueError) as exc:
            raise HiveV1CompletionError(
                "Der Abschluss passt zu keinem aktuellen GPT1-Kontostand."
            ) from exc

        model_key = (completion.model_id, _RUNNER)
        observations = {
            (entry["model_id"], entry["runner_id"]): entry
            for entry in current.model_capability_observations
        }
        previous = observations.get(model_key)
        if previous is not None:
            observed = _optional_datetime(previous.get("catalog_observed_at"))
            if observed is not None and observed >= completion.observed_at:
                return False
        # A newer refresh can have seen catalog drift. Check the visible catalog
        # on the same account before restoring the original execution evidence.
        if current.captured_at > completion.observed_at:
            try:
                catalog = fetch_account_usage_app_server(account, timeout_seconds=15)
            except AppServerError as exc:
                raise HiveV1CompletionError(
                    "Der aktuelle GPT1-Modellkatalog ist nicht prüfbar."
                ) from exc
            if (
                not _can_carry_model_observations(catalog)
                or not backend_identity_matches(current, catalog)
                or _main_pool_denied(catalog)
                or catalog.captured_at < current.captured_at
                or completion.model_id not in (catalog.model_capability_catalog or ())
                or not datetime.now(UTC) - _TTL < current.captured_at
                or not datetime.now(UTC) - _TTL < completion.observed_at
            ):
                raise HiveV1CompletionError(
                    "Der neuere GPT1-Kontostand bestätigt das Modell aus dem Hive-Abschluss nicht."
                )
        observations[model_key] = {
            "account_id": _ACCOUNT,
            "model_id": completion.model_id,
            "runner_id": _RUNNER,
            "catalog_observed_at": _utc_text(completion.observed_at),
            "catalog_fresh_until": _utc_text(completion.observed_at + MODEL_CAPABILITY_TTL),
            "catalog_visible": True,
            "meter_visible": True,
            "runner_invocable": True,
            "supported_in_api": True,
        }
        usage = replace(
            current,
            model_capability_observations=tuple(observations[key] for key in sorted(observations)),
        )
        _save_usage(usage, default_current_dir())
        return True
