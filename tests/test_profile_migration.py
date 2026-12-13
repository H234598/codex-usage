import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from codex_usage import profile_layout, profile_migration
from codex_usage.models import Account
from codex_usage.profile_migration import (
    AuthMigrationItem,
    AuthMigrationPlan,
    apply_auth_migration,
    plan_auth_migration,
    rollback_auth_migration,
)


class _RaisingTimezone(tzinfo):
    def utcoffset(self, _value):
        raise RuntimeError("synthetic timezone marker")


def _account(tmp_path: Path, auth: Path | None = None) -> Account:
    return Account(
        id="alpha",
        label="Alpha",
        profile_dir=str(tmp_path / "profile"),
        auth_json_path=str(auth) if auth else None,
    )


def _write_applied_manifest(path: Path, items: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema_version": 1, "status": "applied", "items": items}),
        encoding="utf-8",
    )
    path.chmod(0o600)


def test_auth_migration_dry_run_finds_explicit_source_without_writing(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text('{"tokens":{"access_token":"secret"}}', encoding="utf-8")
    source.chmod(0o600)

    plan = plan_auth_migration((_account(tmp_path, source),))

    assert len(plan.items) == 1
    assert plan.items[0].status == "planned"
    assert plan.items[0].target == tmp_path / "profile" / "codex-home" / "auth.json"
    assert not plan.items[0].target.exists()
    assert plan.items[0].secret_marker is None


def test_auth_migration_dry_run_reports_missing_source(tmp_path):
    plan = plan_auth_migration((_account(tmp_path),))

    assert plan.items[0].source is None
    assert plan.items[0].status == "missing"
    assert plan.items[0].reason == "no unambiguous auth source"


def test_auth_migration_plan_requires_nonempty_tuple_and_account_objects(tmp_path):
    with pytest.raises(ValueError, match="accounts are required"):
        plan_auth_migration(())
    with pytest.raises(ValueError, match="account is invalid"):
        plan_auth_migration((object(),))  # type: ignore[arg-type]


def test_auth_migration_plan_rejects_multiple_search_sources(tmp_path):
    profile_source = tmp_path / "profile" / "auth.json"
    profile_source.parent.mkdir(parents=True)
    profile_source.write_text("{}", encoding="utf-8")
    profile_source.chmod(0o600)
    search_source = tmp_path / "search" / "auth.json"
    search_source.parent.mkdir()
    search_source.write_text("{}", encoding="utf-8")
    search_source.chmod(0o600)

    with pytest.raises(ValueError, match="multiple auth sources"):
        plan_auth_migration(
            (_account(tmp_path),), search_roots=(search_source.parent,)
        )


def test_auth_migration_deduplicates_identical_search_candidates(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    account = Account(
        id="alpha",
        label="Alpha",
        profile_dir=str(tmp_path),
    )

    plan = plan_auth_migration((account,), search_roots=(tmp_path,))

    assert plan.items[0].status == "planned"
    assert plan.items[0].source == source


def test_auth_migration_deduplicates_dotdot_search_candidates(tmp_path):
    search_root = tmp_path / "search"
    source = search_root / "alpha" / "auth.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    alias_parent = search_root / "nested"
    alias_parent.mkdir()
    account = Account(
        id="alpha",
        label="Alpha",
        profile_dir=str(tmp_path / "profile"),
    )

    plan = plan_auth_migration(
        (account,), search_roots=(search_root, alias_parent / "..")
    )

    assert plan.items[0].status == "planned"
    assert plan.items[0].source == source


def test_auth_migration_rejects_unknown_auth_home(tmp_path):
    account = _account(
        tmp_path,
        Path("~definitely-no-such-user-zzzz/auth.json"),
    )

    with pytest.raises(ValueError, match="auth source cannot be resolved"):
        plan_auth_migration((account,))


def test_auth_migration_plan_classifies_symlink_ancestor_source_as_conflict(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    source = outside / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(outside, target_is_directory=True)
    account = Account(
        id="alpha",
        label="Alpha",
        profile_dir=str(tmp_path / "profile"),
        auth_json_path=str(linked_root / "auth.json"),
    )

    plan = plan_auth_migration((account,))

    assert plan.items[0].status == "conflict"
    assert "symlink ancestors" in (plan.items[0].reason or "")


def test_auth_migration_plan_classifies_broken_search_symlink_as_conflict(tmp_path):
    search_root = tmp_path / "search"
    candidate = search_root / "alpha" / "auth.json"
    candidate.parent.mkdir(parents=True)
    candidate.symlink_to(tmp_path / "missing-auth.json")
    account = Account(
        id="alpha",
        label="Alpha",
        profile_dir=str(tmp_path / "profile"),
    )

    plan = plan_auth_migration((account,), search_roots=(search_root,))

    assert plan.items[0].status == "conflict"
    assert plan.items[0].reason == "auth source is a symlink"


def test_auth_migration_plan_does_not_classify_symlink_target_as_canonical(tmp_path):
    profile = tmp_path / "profile"
    target = profile / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    outside = tmp_path / "outside-auth.json"
    outside.write_text("{}", encoding="utf-8")
    outside.chmod(0o600)
    target.symlink_to(outside)

    plan = plan_auth_migration((_account(tmp_path, target),))

    assert plan.items[0].status == "conflict"
    assert plan.items[0].reason == "auth source is a symlink"


def test_auth_migration_plan_classifies_symlink_ancestor_target_as_conflict(tmp_path):
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    profile = tmp_path / "profile"
    profile.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (profile / "codex-home").symlink_to(outside, target_is_directory=True)

    plan = plan_auth_migration((_account(tmp_path, source),))

    assert plan.items[0].status == "conflict"
    assert "symlink ancestors" in (plan.items[0].reason or "")


def test_auth_migration_rejects_unrepresentable_created_at(tmp_path):
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(),
        created_at=datetime.min.replace(tzinfo=timezone(timedelta(hours=14))),
    )

    with pytest.raises(ValueError, match="migration plan"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")


def test_auth_migration_rejects_timezone_callbacks_that_raise(tmp_path):
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(),
        created_at=datetime(2026, 8, 16, 10, 0, tzinfo=_RaisingTimezone()),
    )

    with pytest.raises(ValueError, match="migration plan"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")


def test_auth_migration_plan_rejects_too_many_accounts(tmp_path):
    accounts = tuple(
        Account(
            id=f"account-{index}",
            label=f"Account {index}",
            profile_dir=str(tmp_path / f"profile-{index}"),
        )
        for index in range(profile_migration.MAX_MIGRATION_ITEMS + 1)
    )

    with pytest.raises(ValueError, match="at most"):
        plan_auth_migration(accounts)


@pytest.mark.parametrize("search_roots", [None, [], "invalid"])
def test_auth_migration_plan_rejects_non_tuple_search_roots(search_roots):
    with pytest.raises(ValueError, match="search roots"):
        plan_auth_migration(
            (Account(id="alpha", label="Alpha", profile_dir="/tmp/alpha"),),
            search_roots=search_roots,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("account_id", [None, [], "../escape", "__all_accounts__"])
def test_auth_migration_plan_rejects_invalid_account_id(tmp_path, account_id):
    account = Account(
        id=account_id,
        label="Alpha",
        profile_dir=str(tmp_path / "profile"),
    )

    with pytest.raises(ValueError, match="account id is invalid"):
        plan_auth_migration((account,))


def test_auth_migration_plan_rejects_duplicate_account_ids(tmp_path):
    first_source = tmp_path / "first-auth.json"
    second_source = tmp_path / "second-auth.json"
    first_source.write_text("{}", encoding="utf-8")
    second_source.write_text("{}", encoding="utf-8")
    first_source.chmod(0o600)
    second_source.chmod(0o600)
    first = Account(
        id="alpha",
        label="First",
        profile_dir=str(tmp_path / "first-profile"),
        auth_json_path=str(first_source),
    )
    second = Account(
        id="alpha",
        label="Second",
        profile_dir=str(tmp_path / "second-profile"),
        auth_json_path=str(second_source),
    )

    with pytest.raises(ValueError, match="duplicate account id"):
        plan_auth_migration((first, second))


def test_auth_migration_apply_rejects_duplicate_item_account_ids(tmp_path):
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(
            AuthMigrationItem(
                account_id="alpha",
                source=None,
                target=tmp_path / "first" / "auth.json",
                status="canonical",
            ),
            AuthMigrationItem(
                account_id="alpha",
                source=None,
                target=tmp_path / "second" / "auth.json",
                status="canonical",
            ),
        ),
        created_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="migration plan"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not (tmp_path / "migration" / "manifest.json").exists()


@pytest.mark.parametrize(
    "duplicate_field", ["source", "source-alias", "target", "target-alias"]
)
def test_auth_migration_apply_rejects_duplicate_item_resources(
    tmp_path, duplicate_field
):
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    first_source = source
    source_is_duplicate = duplicate_field.startswith("source")
    second_source = source if source_is_duplicate else tmp_path / "second.json"
    if second_source != source:
        second_source.write_text("{}", encoding="utf-8")
        second_source.chmod(0o600)
    if duplicate_field == "source-alias":
        source_alias_parent = tmp_path / "source-alias"
        source_alias_parent.mkdir()
        second_source = source_alias_parent / ".." / "source.json"
    first_target = tmp_path / "first" / "auth.json"
    target_is_duplicate = duplicate_field.startswith("target")
    second_target = (
        first_target
        if target_is_duplicate and duplicate_field == "target"
        else tmp_path / "target-alias" / ".." / "first" / "auth.json"
        if duplicate_field == "target-alias"
        else tmp_path / "second" / "auth.json"
    )
    first_target.parent.mkdir(parents=True)
    if duplicate_field == "target-alias":
        (tmp_path / "target-alias").mkdir()
    if second_target != first_target and duplicate_field != "target-alias":
        second_target.parent.mkdir(parents=True)
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(
            AuthMigrationItem(
                account_id="alpha",
                source=first_source,
                target=first_target,
                status="planned",
            ),
            AuthMigrationItem(
                account_id="beta",
                source=second_source,
                target=second_target,
                status="planned",
            ),
        ),
        created_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="migration plan"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not first_target.exists()
    assert not second_target.exists()
    assert not (tmp_path / "migration" / "manifest.json").exists()


@pytest.mark.parametrize("auth_json_path", [[], {}, 1, object()])
def test_auth_migration_plan_rejects_invalid_auth_source_type(
    tmp_path, auth_json_path
):
    account = Account(
        id="alpha",
        label="Alpha",
        profile_dir=str(tmp_path / "profile"),
        auth_json_path=auth_json_path,
    )

    with pytest.raises(ValueError, match="auth source is invalid"):
        plan_auth_migration((account,))


@pytest.mark.parametrize(
    "plan",
    [
        None,
        AuthMigrationPlan(
            migration_id="m-test",
            items=(None,),
            created_at=datetime.now(UTC),
        ),
        AuthMigrationPlan(
            migration_id="m-test",
            items=(
                AuthMigrationItem(
                    account_id="alpha",
                    source=None,
                    target=Path("relative/auth.json"),
                    status="canonical",
                ),
            ),
            created_at=datetime.now(UTC),
        ),
    ],
)
def test_auth_migration_apply_rejects_malformed_plan(tmp_path, plan):
    with pytest.raises(ValueError, match="migration plan"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")  # type: ignore[arg-type]


def test_auth_migration_apply_rejects_invalid_item_account_id(tmp_path):
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(
            AuthMigrationItem(
                account_id="../escape",
                source=None,
                target=tmp_path / "profile" / "codex-home" / "auth.json",
                status="canonical",
            ),
        ),
        created_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="migration plan"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")


def test_auth_migration_plan_rejects_existing_canonical_target(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{\"source\":true}", encoding="utf-8")
    source.chmod(0o600)
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{\"existing\":true}", encoding="utf-8")
    target.chmod(0o600)

    plan = plan_auth_migration((_account(tmp_path, source),))

    assert plan.items[0].status == "conflict"
    assert plan.items[0].reason == "canonical auth target already exists"


def test_auth_migration_plan_recognizes_canonical_dotdot_alias(tmp_path):
    profile = tmp_path / "profile"
    target = profile / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o600)
    alias = profile / "codex-home" / ".." / "codex-home" / "auth.json"

    plan = plan_auth_migration((_account(tmp_path, alias),))

    assert plan.items[0].status == "canonical"
    assert plan.items[0].source == alias


def test_auth_migration_plan_rejects_non_private_canonical_target(tmp_path):
    profile = tmp_path / "profile"
    target = profile / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o644)

    plan = plan_auth_migration((_account(tmp_path, target),))

    assert plan.items[0].status == "conflict"
    assert "canonical auth target" in (plan.items[0].reason or "")


def test_auth_migration_apply_rejects_non_private_canonical_target(tmp_path):
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o644)
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(
            AuthMigrationItem(
                account_id="alpha",
                source=target,
                target=target,
                status="canonical",
            ),
        ),
        created_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="canonical auth target"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not (tmp_path / "migration" / "manifest.json").exists()


def test_auth_migration_plan_rejects_malformed_canonical_target(tmp_path):
    profile = tmp_path / "profile"
    target = profile / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("not-json", encoding="utf-8")
    target.chmod(0o600)

    plan = plan_auth_migration((_account(tmp_path, target),))

    assert plan.items[0].status == "conflict"
    assert plan.items[0].reason == "canonical auth target is invalid"


def test_auth_migration_apply_accepts_canonical_item(tmp_path):
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o600)
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(
            AuthMigrationItem(
                account_id="alpha", source=None, target=target, status="canonical"
            ),
        ),
        created_at=datetime.now(UTC),
    )

    manifest = apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert manifest["items"] == [
        {
            "account_id": "alpha",
            "source": None,
            "target": str(target),
            "status": "canonical",
        }
    ]


def test_auth_migration_apply_rejects_unplanned_item(tmp_path):
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(
            AuthMigrationItem(
                account_id="alpha",
                source=None,
                target=tmp_path / "profile" / "codex-home" / "auth.json",
                status="missing",
            ),
        ),
        created_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="cannot apply auth migration"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")


def test_auth_migration_apply_rejects_malformed_canonical_target(tmp_path):
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("not-json", encoding="utf-8")
    target.chmod(0o600)
    plan = AuthMigrationPlan(
        migration_id="m-test",
        items=(
            AuthMigrationItem(
                account_id="alpha",
                source=target,
                target=target,
                status="canonical",
            ),
        ),
        created_at=datetime.now(UTC),
    )

    with pytest.raises(ValueError, match="canonical auth target is invalid"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not (tmp_path / "migration" / "manifest.json").exists()


def test_auth_migration_apply_and_rollback_keep_source_and_never_return_secret(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text('{"tokens":{"access_token":"secret"}}', encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest = tmp_path / "migration" / "manifest.json"

    applied = apply_auth_migration(plan, manifest)
    assert applied["status"] == "applied"
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    assert json.loads(target.read_text(encoding="utf-8"))["tokens"]["access_token"] == "secret"
    assert "secret" not in json.dumps(applied)

    rollback_auth_migration(manifest)
    assert not target.exists()
    assert source.exists()


def test_auth_migration_binds_manifest_directory_mode_to_checked_directory(
    tmp_path, monkeypatch
):
    source = tmp_path / "auth.json"
    source.write_text('{"source":true}', encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest_parent = tmp_path / "migration"
    manifest_parent.mkdir(mode=0o755)
    manifest = manifest_parent / "manifest.json"
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    original_chmod = Path.chmod

    def replace_target_before_path_chmod(path, mode):
        if path == manifest_parent:
            manifest_parent.rmdir()
            manifest_parent.symlink_to(outside, target_is_directory=True)
        return original_chmod(path, mode)

    monkeypatch.setattr(Path, "chmod", replace_target_before_path_chmod)
    apply_auth_migration(plan, manifest)

    assert manifest_parent.is_dir() and not manifest_parent.is_symlink()
    assert manifest_parent.stat().st_mode & 0o777 == 0o700
    assert outside.stat().st_mode & 0o777 == 0o755


def test_auth_migration_does_not_overwrite_existing_manifest(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text('{"source":true}', encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest = tmp_path / "migration" / "manifest.json"
    manifest.parent.mkdir(mode=0o700)
    original_manifest = '{"status":"applied","items":[]}'
    manifest.write_text(original_manifest, encoding="utf-8")
    manifest.chmod(0o600)

    with pytest.raises(ValueError, match="existing file"):
        apply_auth_migration(plan, manifest)

    assert manifest.read_text(encoding="utf-8") == original_manifest
    assert not plan.items[0].target.exists()


def test_auth_migration_apply_does_not_overwrite_target_added_after_plan(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{\"source\":true}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    target = plan.items[0].target
    target.parent.mkdir(parents=True)
    target.write_text("{\"existing\":true}", encoding="utf-8")
    target.chmod(0o600)

    with pytest.raises(ValueError, match="existing file"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert target.read_text(encoding="utf-8") == "{\"existing\":true}"


def test_auth_migration_apply_rejects_source_permissions_changed_after_plan(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    source.chmod(0o644)

    with pytest.raises(ValueError, match="auth source permissions"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not plan.items[0].target.exists()


def test_auth_migration_prevalidates_all_sources_before_first_write(tmp_path):
    first_source = tmp_path / "first-auth.json"
    second_source = tmp_path / "second-auth.json"
    first_source.write_text("{\"first\":true}", encoding="utf-8")
    second_source.write_text("{\"second\":true}", encoding="utf-8")
    first_source.chmod(0o600)
    second_source.chmod(0o600)
    first = _account(tmp_path, first_source)
    second = Account(
        id="beta",
        label="Beta",
        profile_dir=str(tmp_path / "beta-profile"),
        auth_json_path=str(second_source),
    )
    plan = plan_auth_migration((first, second))
    second_source.write_text("not-json", encoding="utf-8")

    with pytest.raises(ValueError):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not plan.items[0].target.exists()


def test_auth_migration_cleans_targets_written_before_runtime_failure(tmp_path, monkeypatch):
    first_source = tmp_path / "first-auth.json"
    second_source = tmp_path / "second-auth.json"
    first_source.write_text("{\"first\":true}", encoding="utf-8")
    second_source.write_text("{\"second\":true}", encoding="utf-8")
    first_source.chmod(0o600)
    second_source.chmod(0o600)
    first = _account(tmp_path, first_source)
    second = Account(
        id="beta",
        label="Beta",
        profile_dir=str(tmp_path / "beta-profile"),
        auth_json_path=str(second_source),
    )
    plan = plan_auth_migration((first, second))
    original_write = profile_migration.write_private_text
    canonical_writes = 0

    def fail_second_canonical_write(path, text, *, label, **kwargs):
        nonlocal canonical_writes
        if label == "canonical auth.json":
            canonical_writes += 1
            if canonical_writes == 2:
                raise OSError("simulated target write failure")
        return original_write(path, text, label=label, **kwargs)

    monkeypatch.setattr(
        "codex_usage.profile_migration.write_private_text",
        fail_second_canonical_write,
    )

    with pytest.raises(OSError, match="target write failure"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not plan.items[0].target.exists()


def test_auth_migration_applies_all_prevalidated_accounts(tmp_path):
    first_source = tmp_path / "first-auth.json"
    second_source = tmp_path / "second-auth.json"
    first_source.write_text("{\"first\":true}", encoding="utf-8")
    second_source.write_text("{\"second\":true}", encoding="utf-8")
    first_source.chmod(0o600)
    second_source.chmod(0o600)
    plan = plan_auth_migration(
        (
            _account(tmp_path, first_source),
            Account(
                id="beta",
                label="Beta",
                profile_dir=str(tmp_path / "beta-profile"),
                auth_json_path=str(second_source),
            ),
        )
    )

    manifest = apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert manifest["status"] == "applied"
    assert [item["status"] for item in manifest["items"]] == ["applied", "applied"]
    assert all(item.target.exists() for item in plan.items)


def test_auth_migration_rolls_back_layout_when_setup_fails(tmp_path, monkeypatch):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    original_ensure_directory = profile_layout._ensure_directory

    def fail_profile_jobs(path, label, **kwargs):
        if label == "profile jobs":
            raise OSError("simulated layout failure")
        return original_ensure_directory(path, label, **kwargs)

    monkeypatch.setattr(profile_layout, "_ensure_directory", fail_profile_jobs)

    with pytest.raises(OSError, match="layout failure"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not (tmp_path / "profile").exists()


def test_auth_migration_rolls_back_previous_profile_when_later_setup_fails(
    tmp_path, monkeypatch
):
    first_source = tmp_path / "first-auth.json"
    second_source = tmp_path / "second-auth.json"
    first_source.write_text("{\"first\":true}", encoding="utf-8")
    second_source.write_text("{\"second\":true}", encoding="utf-8")
    first_source.chmod(0o600)
    second_source.chmod(0o600)
    first = _account(tmp_path, first_source)
    second = Account(
        id="beta",
        label="Beta",
        profile_dir=str(tmp_path / "beta-profile"),
        auth_json_path=str(second_source),
    )
    plan = plan_auth_migration((first, second))
    original_ensure_profile_layout = profile_migration.ensure_profile_layout
    calls = 0

    def fail_second_layout(account, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated second layout failure")
        return original_ensure_profile_layout(account, **kwargs)

    monkeypatch.setattr(
        profile_migration,
        "ensure_profile_layout",
        fail_second_layout,
    )

    with pytest.raises(OSError, match="second layout failure"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not (tmp_path / "profile").exists()


def test_auth_migration_preserves_existing_profile_metadata(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    profile = tmp_path / "profile"
    profile.mkdir()
    metadata = profile / "profile.json"
    original_metadata = '{"account_id":"alpha","label":"Mein Konto","schema_version":1}\n'
    metadata.write_text(original_metadata, encoding="utf-8")
    metadata.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))

    apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert metadata.read_text(encoding="utf-8") == original_metadata


def test_auth_migration_rejects_existing_profile_metadata_symlink(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    profile = tmp_path / "profile"
    profile.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (profile / "profile.json").symlink_to(outside)
    plan = plan_auth_migration((_account(tmp_path, source),))

    with pytest.raises(ValueError, match="profile metadata"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")

    assert not plan.items[0].target.exists()


def test_auth_migration_rejects_manifest_path_equal_to_source(tmp_path):
    source = tmp_path / "auth.json"
    original_source = "{\"source\":true}\n"
    source.write_text(original_source, encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))

    with pytest.raises(ValueError, match="manifest path conflicts"):
        apply_auth_migration(plan, source)

    assert source.read_text(encoding="utf-8") == original_source


def test_auth_migration_rejects_manifest_path_equal_to_target(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{\"source\":true}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))

    with pytest.raises(ValueError, match="manifest path conflicts"):
        apply_auth_migration(plan, plan.items[0].target)

    assert not plan.items[0].target.exists()


def test_auth_migration_rejects_manifest_path_dotdot_alias(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    alias_parent = tmp_path / "nested"
    alias_parent.mkdir()
    plan = plan_auth_migration((_account(tmp_path, source),))

    with pytest.raises(ValueError, match="manifest path conflicts"):
        apply_auth_migration(plan, alias_parent / ".." / "auth.json")


def test_auth_migration_rejects_manifest_path_equal_to_profile_metadata(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    metadata = plan.items[0].target.parent.parent / "profile.json"

    with pytest.raises(ValueError, match="manifest path conflicts"):
        apply_auth_migration(plan, metadata)

    assert not plan.items[0].target.exists()



def test_auth_migration_rollback_rejects_oversized_target(tmp_path, monkeypatch):
    from codex_usage import profile_migration

    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest = tmp_path / "migration" / "manifest.json"
    apply_auth_migration(plan, manifest)

    target = tmp_path / "profile" / "codex-home" / "auth.json"
    monkeypatch.setattr(profile_migration, "MAX_AUTH_BYTES", 4)
    target.write_bytes(b"xxxxx")

    with pytest.raises(ValueError, match="too large"):
        rollback_auth_migration(manifest)


def test_auth_migration_rollback_accepts_canonical_item(tmp_path):
    manifest = tmp_path / "migration" / "manifest.json"
    _write_applied_manifest(manifest, [{"account_id": "alpha", "status": "canonical"}])

    rollback_auth_migration(manifest)

    assert json.loads(manifest.read_text())["status"] == "rolled_back"


def test_auth_migration_rollback_skips_missing_target(tmp_path):
    manifest = tmp_path / "migration" / "manifest.json"
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    _write_applied_manifest(
        manifest,
        [
            {
                "account_id": "alpha",
                "status": "applied",
                "source": str(tmp_path / "source.json"),
                "target": str(target),
                "sha256": "0" * 64,
            }
        ],
    )

    rollback_auth_migration(manifest)

    assert json.loads(manifest.read_text())["status"] == "rolled_back"


def test_auth_migration_rollback_rejects_invalid_source_path(tmp_path):
    manifest = tmp_path / "migration" / "manifest.json"
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    _write_applied_manifest(
        manifest,
        [
            {
                "account_id": "alpha",
                "status": "applied",
                "source": "relative/source.json",
                "target": str(target),
                "sha256": "0" * 64,
            }
        ],
    )

    with pytest.raises(ValueError, match="migration manifest is invalid"):
        rollback_auth_migration(manifest)


def test_auth_migration_rollback_rejects_insecure_target(tmp_path):
    manifest = tmp_path / "migration" / "manifest.json"
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o640)
    digest = hashlib.sha256(b"{}").hexdigest()
    _write_applied_manifest(
        manifest,
        [
            {
                "account_id": "alpha",
                "status": "applied",
                "source": str(tmp_path / "source.json"),
                "target": str(target),
                "sha256": digest,
            }
        ],
    )

    with pytest.raises(ValueError, match="permissions"):
        rollback_auth_migration(manifest)


def _fail_following_stat_for(patch, source):
    original_stat = Path.stat

    def stat(path, *, follow_symlinks=True):
        if path == source and follow_symlinks:
            raise OSError("source stat failed")
        return original_stat(path, follow_symlinks=follow_symlinks)

    patch.setattr(Path, "stat", stat)


def test_auth_migration_private_helpers_cover_source_classification(tmp_path, monkeypatch):
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o600)
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)

    assert profile_migration._classify_source(None, target)[0] == "missing"
    assert profile_migration._classify_source(tmp_path / "directory", target)[0] == "missing"
    assert profile_migration._classify_source(source, target)[0] == "conflict"

    target.unlink()
    assert profile_migration._classify_source(source, target) == ("planned", None)

    target.symlink_to(source)
    assert profile_migration._classify_source(source, target)[0] == "conflict"

    with monkeypatch.context() as patch:
        _fail_following_stat_for(patch, source)
        result = profile_migration._classify_source(source, source)
    assert result == ("conflict", "canonical auth target cannot be inspected")


def test_auth_migration_private_helpers_reject_nonprivate_source(tmp_path):
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o640)
    target = tmp_path / "profile" / "codex-home" / "auth.json"

    assert profile_migration._classify_source(source, target) == (
        "conflict",
        "auth source is not private",
    )


def test_auth_migration_private_helpers_validate_json_and_paths(tmp_path):
    with pytest.raises(ValueError, match="JSON object"):
        profile_migration._validate_auth_json("[]")
    with pytest.raises(ValueError, match="must be absolute"):
        profile_migration._require_absolute(Path("relative"), "test path")


@pytest.mark.parametrize(
    "plan",
    [
        object(),
        AuthMigrationPlan("", (), datetime.now(UTC)),
        AuthMigrationPlan("m-test", (), "invalid"),  # type: ignore[arg-type]
        AuthMigrationPlan("m-test", (), datetime.now(UTC).replace(tzinfo=None)),
        AuthMigrationPlan("m-test", [], datetime.now(UTC)),  # type: ignore[arg-type]
        AuthMigrationPlan("m-test", (None,), datetime.now(UTC)),  # type: ignore[arg-type]
    ],
)
def test_auth_migration_private_plan_validator_rejects_malformed_plans(plan):
    with pytest.raises(ValueError, match="migration plan"):
        profile_migration._validate_migration_plan(plan)  # type: ignore[arg-type]


def test_auth_migration_manifest_disjoint_helper_maps_resolve_errors(tmp_path, monkeypatch):
    item = AuthMigrationItem(
        account_id="alpha",
        source=None,
        target=tmp_path / "profile" / "codex-home" / "auth.json",
        status="canonical",
    )
    plan = AuthMigrationPlan("m-test", (item,), datetime.now(UTC))
    manifest = tmp_path / "migration" / "manifest.json"

    original_resolve = Path.resolve

    def fail_manifest_resolve(path, *args, **kwargs):
        if path == manifest:
            raise OSError("manifest resolve failed")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_manifest_resolve)
    with pytest.raises(ValueError, match="cannot be resolved safely"):
        profile_migration._assert_manifest_path_disjoint(plan, manifest)


def test_auth_migration_manifest_disjoint_helper_skips_missing_source(tmp_path):
    item = AuthMigrationItem(
        account_id="alpha",
        source=None,
        target=tmp_path / "profile" / "codex-home" / "auth.json",
        status="canonical",
    )
    plan = AuthMigrationPlan("m-test", (item,), datetime.now(UTC))

    profile_migration._assert_manifest_path_disjoint(
        plan, tmp_path / "migration" / "manifest.json"
    )


def test_auth_migration_manifest_disjoint_maps_candidate_resolve_error(
    tmp_path, monkeypatch
):
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    item = AuthMigrationItem("alpha", None, target, "canonical")
    plan = AuthMigrationPlan("m-test", (item,), datetime.now(UTC))
    manifest = tmp_path / "migration" / "manifest.json"
    original_resolve = Path.resolve

    def fail_target_resolve(path, *args, **kwargs):
        if path == target:
            raise OSError("target resolve failed")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_target_resolve)

    with pytest.raises(ValueError, match="migration target cannot be resolved safely"):
        profile_migration._assert_manifest_path_disjoint(plan, manifest)


def test_auth_migration_rollback_rejects_invalid_item_collection_shapes(tmp_path):
    for items in ({}, [None]):
        manifest = tmp_path / f"manifest-{len(str(items))}.json"
        _write_applied_manifest(manifest, items)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="manifest is invalid"):
            rollback_auth_migration(manifest)


def test_auth_migration_rollback_rejects_digest_mismatch(tmp_path):
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    target.parent.mkdir(parents=True)
    target.write_text("{}", encoding="utf-8")
    target.chmod(0o600)
    manifest = tmp_path / "migration" / "manifest.json"
    _write_applied_manifest(
        manifest,
        [
            {
                "account_id": "alpha",
                "status": "applied",
                "source": str(tmp_path / "source.json"),
                "target": str(target),
                "sha256": "0" * 64,
            }
        ],
    )

    with pytest.raises(ValueError, match="changed after migration"):
        rollback_auth_migration(manifest)


def test_auth_migration_apply_rejects_changed_target_stat(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    target = plan.items[0].target
    original_lstat = Path.lstat

    def changed_target_stat(path):
        if path == target and path.exists():
            return path.parent.stat()
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", changed_target_stat)

    with pytest.raises(ValueError, match="changed during migration"):
        apply_auth_migration(plan, tmp_path / "migration" / "manifest.json")


def test_auth_migration_apply_records_cleanup_notes(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest = tmp_path / "migration" / "manifest.json"
    original_write = profile_migration.write_private_text

    def fail_manifest(path, *args, **kwargs):
        if path == manifest:
            raise OSError("manifest write failed")
        return original_write(path, *args, **kwargs)

    monkeypatch.setattr(profile_migration, "write_private_text", fail_manifest)
    monkeypatch.setattr(
        profile_migration,
        "_cleanup_created_migration_files",
        lambda _files: ["synthetic cleanup failure"],
    )

    with pytest.raises(OSError) as error:
        apply_auth_migration(plan, manifest)

    assert "migration cleanup failed: synthetic cleanup failure" in error.value.__notes__


def test_auth_migration_classify_maps_source_stat_error(tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    target = tmp_path / "profile" / "codex-home" / "auth.json"
    original_is_file = Path.is_file

    def is_file(path, *args, **kwargs):
        return path == source or original_is_file(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        _fail_following_stat_for(patch, source)
        patch.setattr(Path, "is_file", is_file)
        result = profile_migration._classify_source(source, target)
    assert result == ("conflict", "auth source cannot be inspected")


def test_auth_migration_cleanup_helpers_cover_races(tmp_path, monkeypatch):
    file_path = tmp_path / "created.json"
    file_path.write_text("{}", encoding="utf-8")
    file_path.chmod(0o600)
    file_stat = file_path.lstat()
    assert profile_migration._cleanup_created_migration_files(
        [(file_path, file_stat.st_dev + 1, file_stat.st_ino)]
    ) == []

    def fail_unlink(path, *args, **kwargs):
        if path == file_path:
            raise OSError("unlink failed")
        return Path.unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_unlink)
    errors = profile_migration._cleanup_created_migration_files(
        [(file_path, file_stat.st_dev, file_stat.st_ino)]
    )
    assert "unlink failed" in errors[0]

    directory = tmp_path / "created-dir"
    directory.mkdir(mode=0o700)
    directory_stat = directory.lstat()
    assert profile_migration._cleanup_created_migration_directories(
        [(directory, directory_stat.st_dev + 1, directory_stat.st_ino)]
    ) == []

    monkeypatch.setattr(
        Path,
        "rmdir",
        lambda path: (_ for _ in ()).throw(OSError("rmdir failed"))
        if path == directory
        else Path.rmdir(path),
    )
    errors = profile_migration._cleanup_created_migration_directories(
        [(directory, directory_stat.st_dev, directory_stat.st_ino)]
    )
    assert "rmdir failed" in errors[0]


def test_auth_migration_rollback_rejects_manifest_item_without_target(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest_path = tmp_path / "migration" / "manifest.json"
    manifest = apply_auth_migration(plan, manifest_path)
    manifest["items"][0].pop("target")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    manifest_path.chmod(0o600)

    with pytest.raises(ValueError, match="manifest is invalid"):
        rollback_auth_migration(manifest_path)


def test_auth_migration_rollback_rejects_non_profile_target(tmp_path):
    target = tmp_path / "important.json"
    raw = b'{"keep":true}\n'
    target.write_bytes(raw)
    target.chmod(0o600)
    manifest_path = tmp_path / "migration" / "manifest.json"
    manifest_path.parent.mkdir(mode=0o700)
    manifest_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "status": "applied",
                "items": [
                    {
                        "account_id": "alpha",
                        "source": str(tmp_path / "source.json"),
                        "target": str(target),
                        "status": "applied",
                        "sha256": hashlib.sha256(raw).hexdigest(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    manifest_path.chmod(0o600)

    with pytest.raises(ValueError, match="manifest is invalid"):
        rollback_auth_migration(manifest_path)

    assert target.exists()


def test_auth_migration_rollback_rejects_non_private_manifest(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest_path = tmp_path / "migration" / "manifest.json"
    apply_auth_migration(plan, manifest_path)
    manifest_path.chmod(0o644)

    with pytest.raises(ValueError, match="manifest permissions"):
        rollback_auth_migration(manifest_path)

    assert plan.items[0].target.exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [("account_id", "../escape"), ("status", "unexpected")],
)
def test_auth_migration_rollback_rejects_invalid_manifest_item_fields(
    tmp_path, field, value
):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    plan = plan_auth_migration((_account(tmp_path, source),))
    manifest_path = tmp_path / "migration" / "manifest.json"
    manifest = apply_auth_migration(plan, manifest_path)
    manifest["items"][0][field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    manifest_path.chmod(0o600)

    with pytest.raises(ValueError, match="manifest is invalid"):
        rollback_auth_migration(manifest_path)

    assert (tmp_path / "profile" / "codex-home" / "auth.json").exists()
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["status"] == "applied"


@pytest.mark.parametrize("items", [{}, "invalid", [None]])
def test_auth_migration_rollback_rejects_invalid_item_collection(tmp_path, items):
    manifest_path = tmp_path / "migration" / "manifest.json"
    manifest_path.parent.mkdir(mode=0o700)
    manifest_path.write_text(
        json.dumps({"status": "applied", "items": items}),
        encoding="utf-8",
    )
    manifest_path.chmod(0o600)

    with pytest.raises(ValueError, match="manifest is invalid"):
        rollback_auth_migration(manifest_path)


def test_auth_migration_rollback_rejects_too_many_items(tmp_path):
    manifest_path = tmp_path / "migration" / "manifest.json"
    manifest_path.parent.mkdir(mode=0o700)
    manifest_path.write_text(
        json.dumps(
            {
                "status": "applied",
                "items": [{}] * (profile_migration.MAX_MIGRATION_ITEMS + 1),
            }
        ),
        encoding="utf-8",
    )
    manifest_path.chmod(0o600)

    with pytest.raises(ValueError, match="manifest is invalid"):
        rollback_auth_migration(manifest_path)


def test_auth_migration_rejects_same_source_for_two_accounts(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    one = _account(tmp_path, source)
    two = Account(
        id="beta",
        label="Beta",
        profile_dir=str(tmp_path / "beta"),
        auth_json_path=str(source),
    )

    with pytest.raises(ValueError, match="multiple accounts"):
        plan_auth_migration((one, two))


def test_auth_migration_rejects_alias_source_for_two_accounts(tmp_path):
    source = tmp_path / "auth.json"
    source.write_text("{}", encoding="utf-8")
    source.chmod(0o600)
    alias_parent = tmp_path / "nested"
    alias_parent.mkdir()
    one = _account(tmp_path, source)
    two = Account(
        id="beta",
        label="Beta",
        profile_dir=str(tmp_path / "beta"),
        auth_json_path=str(alias_parent / ".." / "auth.json"),
    )

    with pytest.raises(ValueError, match="multiple accounts"):
        plan_auth_migration((one, two))
