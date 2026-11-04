import base64
import os
import shutil
import subprocess
from pathlib import Path
import time

import pytest

from app import executor, storage



@pytest.fixture(autouse=True)
def _use_test_repository_root(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path)

def test_git_auth_args_uses_basic_authorization_header():
    token = "ghp_fixture_token"
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()

    assert executor._git_auth_args(token) == [
        "-c", f"http.extraHeader=Authorization: Basic {encoded}",
    ]


@pytest.mark.parametrize("token", [None, ""])
def test_git_auth_args_without_token_returns_empty_args(token):
    assert executor._git_auth_args(token) == []

def _init_fixture_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "fixture_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@test.local"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    (repo / "run.sh").write_text("#!/bin/sh\necho hello-cron-test\n")
    subprocess.run(["git", "add", "run.sh"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    )


def _commit_file(repo: Path, message: str, contents: str) -> str:
    (repo / "run.sh").write_text(contents)
    _git(repo, "add", "run.sh")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize(
    ("ref", "expected"),
    [("a" * 40, "sha"), ("refs/tags/release", "tag"),
     ("refs/heads/main", "branch"), ("main", "branch")],
)
def test_ref_kind_classifies_refs(ref, expected):
    assert executor._ref_kind(ref) == expected


def _job_call(name, fixture_repo):
    return {
        "name": name, "repo_url": fixture_repo.as_uri(), "ref": "main",
        "entrypoint": "true", "env_vars": None, "token": None,
    }


def _configure_job_storage(monkeypatch, root):
    monkeypatch.setattr(storage, "REPOS_DIR", root)
    monkeypatch.setattr(storage, "LOGS_DIR", root.parent / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", root.parent / "status.json")


def test_corrupt_git_metadata_recovers_in_temp_sibling_and_records_reclone(
    tmp_path, monkeypatch, caplog,
):
    fixture_repo = _init_fixture_repo(tmp_path)
    repos_dir = tmp_path / "repos"
    _configure_job_storage(monkeypatch, repos_dir)
    job_name = "test-job"
    dest = storage.repo_path(job_name)
    executor.run_job(**_job_call(job_name, fixture_repo))
    environment_file = dest / ".venv" / "bin" / "python"
    environment_file.parent.mkdir(parents=True)
    environment_file.write_bytes(b"preserved environment")
    node_modules_file = dest / "node_modules" / "fixture" / "index.js"
    node_modules_file.parent.mkdir(parents=True)
    node_modules_file.write_text("preserved module")
    (dest / ".git" / "HEAD").unlink()

    commands = []
    rename_calls = []
    real_sync_git = executor._run_sync_git
    real_rename = os.rename

    def observing_sync_git(args, **kwargs):
        commands.append(["git", *args])
        return real_sync_git(args, **kwargs)
    def observing_rename(source, target):
        rename_calls.append((Path(source), Path(target)))
        return real_rename(source, target)

    monkeypatch.setattr(executor, "_run_sync_git", observing_sync_git)
    monkeypatch.setattr(executor.os, "rename", observing_rename)
    with caplog.at_level("INFO", logger="gh_cron_mcp"):
        status = executor.run_job(**_job_call(job_name, fixture_repo))

    assert status["success"] is True
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == _git(
        fixture_repo, "rev-parse", "HEAD",
    ).stdout.strip()
    assert environment_file.read_bytes() == b"preserved environment"
    assert node_modules_file.read_text() == "preserved module"
    init_destinations = [
        Path(command[-1]) for command in commands if command[1:2] == ["init"]
    ]
    assert any(
        path.parent == repos_dir and path.name.startswith(f"{job_name}.tmp.")
        for path in init_destinations
    )
    assert rename_calls[0][0] == dest
    assert rename_calls[0][1].name.startswith(f"{job_name}.bak.")
    assert rename_calls[1][0].name.startswith(f"{job_name}.tmp.")
    assert rename_calls[1][1] == dest
    synced = [
        record for record in caplog.records
        if record.message == "repo synced" and record.extra_fields["method"] == "reclone"
    ]
    assert len(synced) == 1


def test_partial_checkout_without_git_metadata_recovers(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    dest.mkdir()
    (dest / "partial-file").write_text("partial checkout")

    method, _ = executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)

    assert method == "reclone"
    assert not (dest / "partial-file").exists()
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == _git(
        fixture_repo, "rev-parse", "HEAD",
    ).stdout.strip()


def test_missing_objects_trigger_integrity_recovery(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)
    object_store = dest / ".git" / "objects"
    for pack_object in (object_store / "pack").glob("*"):
        if pack_object.is_file():
            pack_object.unlink()
    for prefix_dir in object_store.iterdir():
        if prefix_dir.is_dir() and len(prefix_dir.name) == 2:
            for loose_object in prefix_dir.iterdir():
                loose_object.unlink()

    method, _ = executor.sync_repo(repo_url, "main", dest, None)

    assert method == "reclone"
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == _git(
        fixture_repo, "rev-parse", "HEAD",
    ).stdout.strip()


def test_healthy_repository_uses_update_without_clone_or_rmtree(tmp_path, monkeypatch):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)

    commands = []
    deletions = []
    real_sync_git = executor._run_sync_git
    real_rmtree = shutil.rmtree

    def observing_sync_git(args, **kwargs):
        commands.append(["git", *args])
        return real_sync_git(args, **kwargs)
    def observing_rmtree(path, *args, **kwargs):
        deletions.append(Path(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(executor, "_run_sync_git", observing_sync_git)
    monkeypatch.setattr(executor.shutil, "rmtree", observing_rmtree)
    method, _ = executor.sync_repo(repo_url, "main", dest, None)

    assert method == "fetch"
    assert not any(command[1:2] == ["init"] for command in commands)
    assert deletions == []


def test_recovery_cutover_rolls_back_when_second_rename_fails(tmp_path, monkeypatch):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)
    (dest / "original-checkout-marker").write_text("original")
    (dest / ".git" / "HEAD").unlink()

    rename_calls = []
    real_rename = os.rename

    def fail_install_once(source, target):
        source_path, target_path = Path(source), Path(target)
        rename_calls.append((source_path, target_path))
        if source_path.name.startswith(f"{dest.name}.tmp.") and target_path == dest:
            raise OSError("simulated second rename failure")
        return real_rename(source, target)

    monkeypatch.setattr(executor.os, "rename", fail_install_once)
    with pytest.raises(executor.SyncError) as failure:
        executor.sync_repo(repo_url, "main", dest, None)
    assert failure.value.stage == "cutover"
    assert "second rename failure" in failure.value.stderr

    assert (dest / "original-checkout-marker").read_text() == "original"
    assert not (dest / ".git" / "HEAD").exists()
    assert rename_calls[0][0] == dest
    assert ".bak." in rename_calls[0][1].name
    assert rename_calls[-1][1] == dest
    assert ".bak." in rename_calls[-1][0].name


def test_interrupted_cutover_restores_backup_before_sync(tmp_path, monkeypatch):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)
    backup = tmp_path / "checkout.bak.abcdef01"
    dest.rename(backup)
    commands = []
    real_sync_git = executor._run_sync_git

    def observing_sync_git(args, **kwargs):
        commands.append(["git", *args])
        return real_sync_git(args, **kwargs)

    monkeypatch.setattr(executor, "_run_sync_git", observing_sync_git)
    method, _ = executor.sync_repo(repo_url, "main", dest, None)

    assert method == "fetch"
    assert dest.is_dir()
    assert not backup.exists()
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == _git(
        fixture_repo, "rev-parse", "HEAD",
    ).stdout.strip()
    assert not any(command[1:2] == ["init"] for command in commands)


def test_newest_interrupted_backup_is_restored(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    (fixture_repo / ".gitignore").write_text(".venv/\n")
    _git(fixture_repo, "add", ".gitignore")
    _git(fixture_repo, "commit", "-m", "ignore local environment")
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)
    old_backup = tmp_path / "checkout.bak.aaaaaaaa"
    newest_backup = tmp_path / "checkout.bak.bbbbbbbb"
    shutil.copytree(dest, old_backup)
    shutil.copytree(dest, newest_backup)
    for backup, content, timestamp in (
        (old_backup, "old", 1_600_000_000),
        (newest_backup, "newest", 1_700_000_000),
    ):
        marker = backup / ".venv" / "restore-marker"
        marker.parent.mkdir(parents=True)
        marker.write_text(content)
        os.utime(backup, (timestamp, timestamp))
    shutil.rmtree(dest)

    method, _ = executor.sync_repo(repo_url, "main", dest, None)

    assert method == "fetch"
    assert (dest / ".venv" / "restore-marker").read_text() == "newest"
    assert not old_backup.exists()
    assert not newest_backup.exists()


@pytest.mark.parametrize(
    "failure_message",
    ["Could not resolve host: fixture.invalid", "Authentication failed"],
)
def test_transport_or_auth_fetch_failure_preserves_working_tree_without_rmtree(
    tmp_path, monkeypatch, failure_message,
):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)
    tracked_before = (dest / "run.sh").read_bytes()
    (dest / ".venv" / "bin").mkdir(parents=True)
    (dest / ".venv" / "bin" / "python").write_bytes(b"environment")
    (dest / "local-untracked").write_text("keep")
    stale_tmp = tmp_path / "checkout.tmp.aaaaaaaa"
    stale_backup = tmp_path / "checkout.bak.bbbbbbbb"
    stale_tmp.mkdir()
    stale_backup.mkdir()
    (stale_backup / ".git").mkdir()
    commands = []
    deletions = []
    real_sync_git = executor._run_sync_git
    real_rmtree = shutil.rmtree

    def fail_fetch(args, **kwargs):
        command = ["git", *args]
        commands.append(command)
        if "fetch" in args:
            raise subprocess.CalledProcessError(128, command, stderr=failure_message)
        return real_sync_git(args, **kwargs)

    def observing_rmtree(path, *args, **kwargs):
        deletions.append(Path(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(executor, "_run_sync_git", fail_fetch)
    monkeypatch.setattr(executor.shutil, "rmtree", observing_rmtree)
    with pytest.raises(executor.SyncError) as failure:
        executor.sync_repo(repo_url, "main", dest, None)
    assert failure.value.stage == "fetch"

    assert deletions == []
    assert (dest / "run.sh").read_bytes() == tracked_before
    assert (dest / ".venv" / "bin" / "python").read_bytes() == b"environment"
    assert (dest / "local-untracked").read_text() == "keep"
    assert stale_tmp.exists()
    assert stale_backup.exists()
    assert not any(
        command[1:2] in (["clean"], ["checkout"], ["reset"])
        for command in commands
    )


def test_recovery_build_auth_failure_preserves_corrupt_checkout(
    tmp_path, monkeypatch,
):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)
    tracked_before = (dest / "run.sh").read_bytes()
    (dest / ".venv" / "bin").mkdir(parents=True)
    (dest / ".venv" / "bin" / "python").write_bytes(b"environment")
    (dest / "untracked").write_text("keep")
    (dest / ".git" / "HEAD").unlink()

    deletions = []
    renames = []
    real_sync_git = executor._run_sync_git
    real_rmtree = shutil.rmtree
    real_rename = os.rename

    def fail_recovery_fetch(args, **kwargs):
        if "fetch" in args:
            command = ["git", *args]
            raise subprocess.CalledProcessError(
                128, command, stderr="Authentication failed",
            )
        return real_sync_git(args, **kwargs)

    def observe_rmtree(path, *args, **kwargs):
        deletions.append(Path(path))
        return real_rmtree(path, *args, **kwargs)

    def observe_rename(source, target):
        renames.append((Path(source), Path(target)))
        return real_rename(source, target)

    monkeypatch.setattr(executor, "_run_sync_git", fail_recovery_fetch)
    monkeypatch.setattr(executor.shutil, "rmtree", observe_rmtree)
    monkeypatch.setattr(executor.os, "rename", observe_rename)
    with pytest.raises(executor.SyncError) as failure:
        executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)

    assert failure.value.stage == "reclone"
    assert deletions == []
    assert renames == []
    assert (dest / "run.sh").read_bytes() == tracked_before
    assert (dest / ".venv" / "bin" / "python").read_bytes() == b"environment"
    assert (dest / "untracked").read_text() == "keep"
    assert not (dest / ".git" / "HEAD").exists()


def test_persistent_state_uses_copy_fallback_when_hardlinks_fail(tmp_path, monkeypatch):
    source = tmp_path / "corrupt"
    target = tmp_path / "replacement"
    environment_file = source / ".venv" / "bin" / "python"
    environment_file.parent.mkdir(parents=True)
    environment_file.write_bytes(b"environment")
    target.mkdir()

    def fail_link(*args, **kwargs):
        raise OSError("hardlinks unavailable")

    monkeypatch.setattr(executor.os, "link", fail_link)
    executor._carry_persistent_state(source, target)

    assert (target / ".venv" / "bin" / "python").read_bytes() == b"environment"
def test_wipe_guard_rejects_symlinks_and_non_child_paths(tmp_path):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    outside = tmp_path / "owned.tmp.abcdef01"
    outside.mkdir()
    (outside / "keep").write_text("safe")

    symlink_target = repos_dir / "owned.tmp.aaaaaaaa"
    symlink_target.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="containment"):
        executor._guarded_rmtree(
            symlink_target, repos_dir=repos_dir, job_name="owned",
        )
    assert (outside / "keep").read_text() == "safe"

    linked_git = repos_dir / "owned.bak.bbbbbbbb"
    linked_git.mkdir()
    (linked_git / ".git").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="containment"):
        executor._guarded_rmtree(linked_git, repos_dir=repos_dir, job_name="owned")
    assert linked_git.exists()

    with pytest.raises(ValueError, match="containment"):
        executor._guarded_rmtree(
            outside, repos_dir=repos_dir, job_name="owned",
        )
    assert (outside / "keep").exists()


def test_wipe_guard_rejects_artifacts_not_owned_by_job(tmp_path):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    other_job = repos_dir / "other.tmp.aaaaaaaa"
    other_job.mkdir()

    with pytest.raises(ValueError, match="containment"):
        executor._guarded_rmtree(other_job, repos_dir=repos_dir, job_name="owned")
    assert other_job.exists()


def test_successful_sync_cleans_stale_temp_and_backup_siblings(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)
    stale_tmp = tmp_path / "checkout.tmp.aaaaaaaa"
    stale_backup = tmp_path / "checkout.bak.bbbbbbbb"
    stale_tmp.mkdir()
    stale_backup.mkdir()
    (stale_backup / ".git").mkdir()

    executor.sync_repo(repo_url, "main", dest, None)

    assert not stale_tmp.exists()
    assert not stale_backup.exists()

def test_sync_repo_updates_branch_tip_with_forced_refspec(tmp_path, monkeypatch):
    fixture_repo = _init_fixture_repo(tmp_path)
    repo_url = fixture_repo.as_uri()
    dest = tmp_path / "checkout"
    fetch_commands = []
    real_sync_git = executor._run_sync_git

    def observing_sync_git(args, **kwargs):
        if "fetch" in args:
            fetch_commands.append(["git", *args])
        return real_sync_git(args, **kwargs)

    monkeypatch.setattr(executor, "_run_sync_git", observing_sync_git)
    first_commit = _git(fixture_repo, "rev-parse", "HEAD").stdout.strip()
    executor.sync_repo(repo_url, "main", dest, None)
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == first_commit

    next_commit = _commit_file(fixture_repo, "advance", "#!/bin/sh\necho newer\n")
    executor.sync_repo(repo_url, "main", dest, None)

    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == next_commit
    assert any(
        "--force" in command
        and "+refs/heads/main:refs/remotes/origin/main" in command
        for command in fetch_commands
    )



def test_sync_repo_cleans_untracked_file_that_collides_with_update(tmp_path, monkeypatch):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)

    (dest / "incoming.txt").write_text("local scratch file")
    (fixture_repo / "incoming.txt").write_text("upstream tracked file")
    _git(fixture_repo, "add", "incoming.txt")
    _git(fixture_repo, "commit", "-m", "add incoming file")
    real_sync_git = executor._run_sync_git
    update_commands = []

    def observing_sync_git(args, **kwargs):
        command = ["git", *args]
        if args[:1] in (["clean"], ["checkout"]):
            update_commands.append(command)
        if args[:1] == ["checkout"]:
            assert not (dest / "incoming.txt").exists()
        return real_sync_git(args, **kwargs)

    monkeypatch.setattr(executor, "_run_sync_git", observing_sync_git)
    executor.sync_repo(repo_url, "main", dest, None)

    assert any(command == ["git", "clean", "-fd"] for command in update_commands)
    clean_index = next(
        index for index, command in enumerate(update_commands)
        if command == ["git", "clean", "-fd"]
    )
    checkout_index = next(
        index for index, command in enumerate(update_commands)
        if command[1:2] == ["checkout"]
    )
    assert clean_index < checkout_index
    assert (dest / "incoming.txt").read_text() == "upstream tracked file"


def test_sync_repo_preserves_ignored_environment_across_repeated_updates(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    (fixture_repo / ".gitignore").write_text(".venv/\n")
    _git(fixture_repo, "add", ".gitignore")
    _git(fixture_repo, "commit", "-m", "ignore local environment")
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)

    python_path = dest / ".venv" / "bin" / "python"
    python_path.parent.mkdir(parents=True)
    python_path.write_bytes(b"virtualenv runtime fixture")

    (fixture_repo / "update.txt").write_text("first update")
    _git(fixture_repo, "add", "update.txt")
    _git(fixture_repo, "commit", "-m", "first update")
    executor.sync_repo(repo_url, "main", dest, None)
    assert python_path.read_bytes() == b"virtualenv runtime fixture"

    _commit_file(fixture_repo, "second update", "#!/bin/sh\necho updated\n")
    executor.sync_repo(repo_url, "main", dest, None)

    assert python_path.read_bytes() == b"virtualenv runtime fixture"


def test_sync_repo_discards_local_tracked_modification_for_remote_tip(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)

    (dest / "run.sh").write_text("local modification")
    expected_tip = _commit_file(fixture_repo, "remote update", "#!/bin/sh\necho remote\n")

    executor.sync_repo(repo_url, "main", dest, None)

    assert (dest / "run.sh").read_text() == "#!/bin/sh\necho remote\n"
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == expected_tip


def test_sync_repo_fails_checkout_without_overwriting_ignored_collision(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    (fixture_repo / ".gitignore").write_text("ignored.txt\n")
    _git(fixture_repo, "add", ".gitignore")
    _git(fixture_repo, "commit", "-m", "ignore local file")
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)

    ignored_path = dest / "ignored.txt"
    ignored_path.write_text("keep this local ignored file")
    previous_tip = _git(dest, "rev-parse", "HEAD").stdout.strip()
    (fixture_repo / "ignored.txt").write_text("incoming tracked file")
    _git(fixture_repo, "add", "-f", "ignored.txt")
    _git(fixture_repo, "commit", "-m", "track ignored path")

    with pytest.raises(subprocess.CalledProcessError) as failure:
        executor.sync_repo(repo_url, "main", dest, None)

    assert getattr(failure.value, "stage", None) == "checkout"
    assert "would be overwritten by checkout" in failure.value.stderr.lower()
    assert ignored_path.read_text() == "keep this local ignored file"
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == previous_tip

def test_sync_repo_updates_force_pushed_branch(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    repo_url = fixture_repo.as_uri()
    dest = tmp_path / "checkout"
    original = _git(fixture_repo, "rev-parse", "HEAD").stdout.strip()
    executor.sync_repo(repo_url, "main", dest, None)
    old_tip = _commit_file(fixture_repo, "old tip", "#!/bin/sh\necho old\n")
    executor.sync_repo(repo_url, "main", dest, None)

    _git(fixture_repo, "reset", "--hard", original)
    forced_tip = _commit_file(fixture_repo, "forced tip", "#!/bin/sh\necho forced\n")
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", old_tip, forced_tip],
        cwd=fixture_repo, capture_output=True,
    ).returncode != 0

    executor.sync_repo(repo_url, "main", dest, None)

    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == forced_tip


@pytest.mark.parametrize("ref", ["release", "refs/tags/release"])
def test_sync_repo_checks_out_tag_detached(tmp_path, ref):
    fixture_repo = _init_fixture_repo(tmp_path)
    tag_commit = _git(fixture_repo, "rev-parse", "HEAD").stdout.strip()
    _git(fixture_repo, "tag", "release")
    dest = tmp_path / "checkout"
    repo_url = fixture_repo.as_uri()
    executor.sync_repo(repo_url, "main", dest, None)

    executor.sync_repo(repo_url, ref, dest, None)

    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == tag_commit
    assert subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"], cwd=dest, capture_output=True,
    ).returncode != 0


def test_sync_repo_fetches_and_checks_out_reachable_sha(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    commit = _git(fixture_repo, "rev-parse", "HEAD").stdout.strip()
    dest = tmp_path / "checkout"

    executor.sync_repo(fixture_repo.as_uri(), commit, dest, None)

    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == commit
    assert subprocess.run(
        ["git", "symbolic-ref", "-q", "HEAD"], cwd=dest, capture_output=True,
    ).returncode != 0


def test_sync_repo_switches_to_new_job_branch(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    branch_commit = _commit_file(fixture_repo, "main update", "#!/bin/sh\necho main\n")
    _git(fixture_repo, "checkout", "-b", "feature")
    feature_commit = _commit_file(fixture_repo, "feature tip", "#!/bin/sh\necho feature\n")
    _git(fixture_repo, "checkout", "main")
    dest = tmp_path / "checkout"
    executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)
    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == branch_commit

    executor.sync_repo(fixture_repo.as_uri(), "feature", dest, None)

    assert _git(dest, "rev-parse", "HEAD").stdout.strip() == feature_commit


def test_sync_repo_enforces_cumulative_git_timeout(tmp_path, monkeypatch):
    elapsed = [0.0]
    calls = []

    class FakeProcess:
        returncode = 0

        def __init__(self, command, **kwargs):
            self.command = command

        def communicate(self, timeout):
            calls.append(timeout)
            elapsed[0] += 120
            return "", ""

    monkeypatch.setattr(executor.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(executor.subprocess, "Popen", FakeProcess)

    with pytest.raises(executor.SyncError) as failure:
        executor.sync_repo(
            "https://example.invalid/repo.git", "a" * 40,
            tmp_path / "checkout", None,
        )

    assert failure.value.stage == "checkout"
    assert [round(timeout) for timeout in calls] == [300, 180, 60]


def test_head_commit_timeout_warns_and_returns_none(tmp_path, monkeypatch, caplog):
    calls = []

    def timeout_run(command, **kwargs):
        calls.append((command, kwargs))
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(executor.subprocess, "run", timeout_run)

    with caplog.at_level("WARNING", logger="gh_cron_mcp"):
        commit = executor._head_commit(tmp_path)

    assert commit is None
    assert calls[0][1]["timeout"] == 10
    warning = [record for record in caplog.records if record.message == "repo commit unresolvable"]
    assert len(warning) == 1


def test_repo_synced_event_contains_provenance(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")
    fixture_repo = _init_fixture_repo(tmp_path)

    with caplog.at_level("INFO", logger="gh_cron_mcp"):
        executor.run_job(
            name="test-job", repo_url=fixture_repo.as_uri(), ref="main",
            entrypoint="true", env_vars=None, token=None,
        )

    synced = [record for record in caplog.records if record.message == "repo synced"]
    assert len(synced) == 1
    fields = synced[0].extra_fields
    assert fields["event"] == "repo synced"
    assert fields["service"] == "gh_cron_mcp"
    assert fields["job"] == "test-job"
    assert fields["commit"] == _git(fixture_repo, "rev-parse", "HEAD").stdout.strip()
    assert fields["sync_duration_s"] >= 0
    assert fields["method"] == "clone"
    assert fields["ref_kind"] == "branch"


def test_run_job_status_records_resolved_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")
    fixture_repo = _init_fixture_repo(tmp_path)
    expected_commit = _git(fixture_repo, "rev-parse", "HEAD").stdout.strip()

    status = executor.run_job(
        name="test-job", repo_url=fixture_repo.as_uri(), ref="main",
        entrypoint="true", env_vars=None, token=None,
    )

    assert status["commit"] == expected_commit




def _configure_https_fixture_remote(monkeypatch, tmp_path, fixture_repo, repo_url, token):
    git_config = tmp_path / "gitconfig"
    instead_of = f"url.{fixture_repo.as_uri()}.insteadOf"
    for remote_url in (repo_url, f"https://x-access-token:{token}@example.invalid/org/repo.git"):
        subprocess.run(
            ["git", "config", "--file", str(git_config), "--add", instead_of, remote_url],
            check=True, capture_output=True, text=True,
        )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))


def _assert_clean_origin(dest, repo_url, token):
    config = (dest / ".git" / "config").read_text()
    assert f"url = {repo_url}" in config
    assert token not in config


def test_sync_repo_with_token_keeps_clean_origin_after_clone_and_sync(
    tmp_path, monkeypatch,
):
    fixture_repo = _init_fixture_repo(tmp_path)
    repo_url = "https://example.invalid/org/repo.git"
    token = "ghp_fixture_secret"
    _configure_https_fixture_remote(monkeypatch, tmp_path, fixture_repo, repo_url, token)
    dest = tmp_path / "checkout"

    executor.sync_repo(repo_url, "main", dest, token)
    _assert_clean_origin(dest, repo_url, token)

    executor.sync_repo(repo_url, "main", dest, token)
    _assert_clean_origin(dest, repo_url, token)


def test_sync_repo_rewrites_legacy_token_origin(tmp_path, monkeypatch):
    fixture_repo = _init_fixture_repo(tmp_path)
    repo_url = "https://example.invalid/org/repo.git"
    token = "ghp_legacy_secret"
    _configure_https_fixture_remote(monkeypatch, tmp_path, fixture_repo, repo_url, token)
    dest = tmp_path / "checkout"
    executor.sync_repo(repo_url, "main", dest, None)
    legacy_url = f"https://x-access-token:{token}@example.invalid/org/repo.git"
    subprocess.run(
        ["git", "remote", "set-url", "origin", legacy_url],
        cwd=dest, check=True, capture_output=True, text=True,
    )

    executor.sync_repo(repo_url, "main", dest, token)

    _assert_clean_origin(dest, repo_url, token)


def test_sync_repo_ssh_remote_does_not_add_auth_header(tmp_path, monkeypatch):
    calls = []
    dest = tmp_path / "checkout"

    def fake_sync_git(args, *, cwd, deadline, stage="fetch", secret=None):
        calls.append(["git", *args])
        if args[:1] == ["init"]:
            (dest / ".git").mkdir(parents=True, exist_ok=True)
            (dest / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        return subprocess.CompletedProcess(["git", *args], 0, "", "")

    monkeypatch.setattr(executor, "_run_sync_git", fake_sync_git)
    repo_url = "git@github.com:example/repo.git"

    executor.sync_repo(repo_url, "main", dest, "ghp_fixture_token")

    assert calls
    assert all("http.extraHeader" not in " ".join(command) for command in calls)


@pytest.mark.parametrize("operation", ["docker_ps", "docker_cleanup"])
def test_docker_stderr_scrubs_credentials_before_truncation(
    operation, caplog, monkeypatch,
):
    token = "ghp_fixture_secret"
    raw_stderr = (
        f"https://{'x' * executor._TAIL_CHARS}:{token}@github.com/example/repo.git"
    )
    assert token in raw_stderr[-executor._TAIL_CHARS:]
    monkeypatch.setattr(
        executor.subprocess, "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 1, "", raw_stderr,
        ),
    )

    with caplog.at_level("WARNING", logger="gh_cron_mcp"):
        if operation == "docker_ps":
            executor._docker_ps_ids({})
            expected_message = "docker ps failed, orphan cleanup unavailable"
        else:
            executor._stop_and_remove("container-id", {})
            expected_message = "docker cleanup step failed"

    record = [r for r in caplog.records if r.message == expected_message][0]
    stderr = record.extra_fields["stderr"]
    assert len(stderr) <= executor._TAIL_CHARS
    assert token not in stderr

def test_run_job_clones_and_executes(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")

    fixture_repo = _init_fixture_repo(tmp_path)

    status = executor.run_job(
        name="test-job",
        repo_url=str(fixture_repo),
        ref="main",
        entrypoint="sh run.sh",
        env_vars=None,
        token=None,
    )

    assert status["success"] is True
    assert status["returncode"] == 0
    log_content = storage.log_path("test-job").read_text()
    assert "hello-cron-test" in log_content


def test_run_job_second_call_pulls_not_reclones(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")
    fixture_repo = _init_fixture_repo(tmp_path)

    executor.run_job(name="test-job", repo_url=str(fixture_repo), ref="main", entrypoint="sh run.sh", env_vars=None, token=None)
    status = executor.run_job(name="test-job", repo_url=str(fixture_repo), ref="main", entrypoint="sh run.sh", env_vars=None, token=None)

    assert status["success"] is True
    log_lines = storage.log_path("test-job").read_text().count("hello-cron-test")
    assert log_lines == 2


def test_run_job_logs_commit_and_run_id(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")
    fixture_repo = _init_fixture_repo(tmp_path)

    with caplog.at_level("INFO", logger="gh_cron_mcp"):
        executor.run_job(name="test-job", repo_url=str(fixture_repo), ref="main", entrypoint="sh run.sh", env_vars=None, token=None)

    finished = [r for r in caplog.records if r.message == "job finished"][0]
    assert finished.extra_fields["commit"]
    assert finished.extra_fields["run_id"]


def test_run_job_surfaces_failure_output_inline(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")
    fixture_repo = _init_fixture_repo(tmp_path)

    with caplog.at_level("ERROR", logger="gh_cron_mcp"):
        status = executor.run_job(
            name="test-job", repo_url=str(fixture_repo), ref="main",
            entrypoint="echo boom-message >&2; exit 1", env_vars=None, token=None,
        )

    assert status["success"] is False
    finished = [r for r in caplog.records if r.message == "job finished"][0]
    assert "boom-message" in finished.extra_fields["output_tail"]
    assert finished.extra_fields["output_truncated"] is False


def test_run_job_scrubs_long_stderr_before_truncation(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")
    fixture_repo = _init_fixture_repo(tmp_path)
    token = "ghp_fixture_secret"
    stderr = f"https://{'x' * executor._TAIL_CHARS}:{token}@github.com/example/repo.git"
    assert len(stderr) > executor._TAIL_CHARS
    entrypoint = "fixture-entrypoint"
    real_run = subprocess.run

    def fake_run(command, *args, **kwargs):
        if command == entrypoint:
            return subprocess.CompletedProcess(command, 1, "", stderr)
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(executor.subprocess, "run", fake_run)

    with caplog.at_level("ERROR", logger="gh_cron_mcp"):
        status = executor.run_job(
            name="test-job", repo_url=str(fixture_repo), ref="main",
            entrypoint=entrypoint, env_vars=None, token=None,
        )

    finished = [r for r in caplog.records if r.message == "job finished"][0]
    assert status["success"] is False
    assert token not in finished.extra_fields["output_tail"]
    assert token not in storage.log_path("test-job").read_text()


def test_run_job_scrubs_credentials_from_git_failure(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")

    # git itself echoes the credentialed clone URL back in its own fatal
    # errors — simulate that instead of hitting a real remote.
    def _fake_sync_repo(repo_url, ref, dest, token):
        raise subprocess.CalledProcessError(
            128, ["git", "clone"],
            stderr="fatal: unable to access 'https://x-access-token:ghp_supersecrettoken@github.com/x/y.git/': "
                   "The requested URL returned error: 404",
        )

    monkeypatch.setattr(executor, "sync_repo", _fake_sync_repo)

    with caplog.at_level("ERROR", logger="gh_cron_mcp"):
        status = executor.run_job(
            name="test-job", repo_url="https://github.com/x/y.git", ref="main",
            entrypoint="true", env_vars=None, token="ghp_supersecrettoken",
        )

    assert status["success"] is False
    assert "ghp_supersecrettoken" not in status["error"]
    log_content = storage.log_path("test-job").read_text()
    assert "ghp_supersecrettoken" not in log_content
    failed = [r for r in caplog.records if r.message == "job git sync failed"][0]
    assert "ghp_supersecrettoken" not in failed.extra_fields["stderr"]


class TestOverlapGuard:
    """run_job_now bypasses APScheduler's own max_instances=1 (it calls this
    function directly, not through the scheduler's execution slot), so a
    manual trigger can race a scheduled fire or another manual trigger of
    the same job — this happened in practice against a real deployment,
    colliding over a fixed IP a Docker-driven entrypoint attaches to."""

    def test_rejects_a_second_trigger_for_an_already_running_job(self, tmp_path, monkeypatch):
        monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
        monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
        monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")

        executor._running_jobs.add("busy-job")
        try:

            def _fail_if_called(*args, **kwargs):
                raise AssertionError("run_job body must not execute for a rejected overlap")

            monkeypatch.setattr(executor, "sync_repo", _fail_if_called)

            with pytest.raises(executor.JobAlreadyRunning):
                executor.run_job(
                    name="busy-job", repo_url="unused", ref="main",
                    entrypoint="true", env_vars=None, token=None,
                )
        finally:
            executor._running_jobs.discard("busy-job")

    def test_clears_the_running_marker_after_completion(self, tmp_path, monkeypatch):
        monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
        monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
        monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")
        fixture_repo = _init_fixture_repo(tmp_path)

        executor.run_job(
            name="test-job", repo_url=str(fixture_repo), ref="main",
            entrypoint="sh run.sh", env_vars=None, token=None,
        )

        assert "test-job" not in executor._running_jobs

    def test_clears_the_running_marker_even_on_unexpected_exception(self, tmp_path, monkeypatch):
        monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
        monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
        monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated unexpected failure")

        monkeypatch.setattr(executor, "sync_repo", _boom)

        status = executor.run_job(
            name="test-job", repo_url="unused", ref="main",
            entrypoint="true", env_vars=None, token=None,
        )

        assert status["success"] is False
        assert "test-job" not in executor._running_jobs


class TestTimeoutOrphanReaping:
    """A timed-out job's killed subprocess leaves a remote container it
    started (via DOCKER_HOST `docker run`) running forever. Regression
    lock for the 2026-09-19 orphaned-container defect."""

    def _storage_env(self, tmp_path, monkeypatch):
        monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "data" / "repos")
        monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "data" / "logs")
        monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "data" / "status.json")

    def test_reaps_only_containers_started_during_the_run(self, tmp_path, monkeypatch, caplog):
        self._storage_env(tmp_path, monkeypatch)
        fixture_repo = _init_fixture_repo(tmp_path)

        ps_calls = {"n": 0}

        def _fake_ps_ids(env):
            ps_calls["n"] += 1
            if ps_calls["n"] == 1:
                return {"pre-existing-1"}
            return {"pre-existing-1", "orphan-1", "orphan-2"}

        monkeypatch.setattr(executor, "_docker_ps_ids", _fake_ps_ids)
        reaped = []

        def _fake_stop_and_remove(container_id, env):
            reaped.append(container_id)
            return True

        monkeypatch.setattr(executor, "_stop_and_remove", _fake_stop_and_remove)

        with caplog.at_level("ERROR", logger="gh_cron_mcp"):
            status = executor.run_job(
                name="test-job", repo_url=str(fixture_repo), ref="main",
                entrypoint="sleep 30", env_vars={"DOCKER_HOST": "tcp://fake-host:2375"},
                token=None, timeout=1,
            )

        assert status["success"] is False
        assert status["error"] == "timeout"
        timed_out = [r for r in caplog.records if r.message == "job timed out"][0]
        assert timed_out.extra_fields["orphaned_containers_reaped"] == ["orphan-1", "orphan-2"]
        assert reaped == ["orphan-1", "orphan-2"]

    def test_no_snapshot_means_no_cleanup_attempt(self, tmp_path, monkeypatch, caplog):
        self._storage_env(tmp_path, monkeypatch)
        fixture_repo = _init_fixture_repo(tmp_path)

        def _fail_if_called(*args, **kwargs):
            raise AssertionError("cleanup must not run without a pre-run snapshot")

        monkeypatch.setattr(executor, "_docker_ps_ids", _fail_if_called)
        monkeypatch.setattr(executor, "_stop_and_remove", _fail_if_called)

        with caplog.at_level("ERROR", logger="gh_cron_mcp"):
            status = executor.run_job(
                name="test-job", repo_url=str(fixture_repo), ref="main",
                entrypoint="sleep 30", env_vars=None, token=None, timeout=1,
            )

        assert status["success"] is False

    def test_unreachable_docker_does_not_crash_the_timeout_path(self, tmp_path, monkeypatch, caplog):
        self._storage_env(tmp_path, monkeypatch)
        fixture_repo = _init_fixture_repo(tmp_path)

        ps_calls = {"n": 0}

        def _fake_ps_ids(env):
            ps_calls["n"] += 1
            if ps_calls["n"] == 1:
                return {"pre-existing-1"}
            return None

        monkeypatch.setattr(executor, "_docker_ps_ids", _fake_ps_ids)
        monkeypatch.setattr(executor, "_stop_and_remove", lambda *a, **k: pytest.fail("must not stop anything"))

        with caplog.at_level("ERROR", logger="gh_cron_mcp"):
            status = executor.run_job(
                name="test-job", repo_url=str(fixture_repo), ref="main",
                entrypoint="sleep 30", env_vars={"DOCKER_HOST": "tcp://fake-host:2375"},
                token=None, timeout=1,
            )

        assert status["success"] is False
        assert status["error"] == "timeout"
        timed_out = [r for r in caplog.records if r.message == "job timed out"][0]
        assert "docker unreachable" in timed_out.extra_fields["note"]


def test_cleanup_ignores_sibling_named_like_another_job(tmp_path):
    repos_dir = tmp_path
    dest = repos_dir / "foo"
    other_job = repos_dir / "foo.tmp.bar"
    valid_stale = repos_dir / "foo.tmp.0123abcd"
    other_job.mkdir()
    valid_stale.mkdir()
    (other_job / "marker").write_text("keep")

    executor._cleanup_stale_siblings(dest, repos_dir=repos_dir)

    assert other_job.is_dir()
    assert (other_job / "marker").read_text() == "keep"
    assert not valid_stale.exists()


def test_recovery_rejects_persistent_carry_collision_with_tracked_tree(tmp_path):
    fixture_repo = _init_fixture_repo(tmp_path)
    (fixture_repo / ".venv").mkdir()
    (fixture_repo / ".venv" / "tracked").write_text("upstream environment path")
    _git(fixture_repo, "add", ".venv/tracked")
    _git(fixture_repo, "commit", "-m", "track venv path")
    dest = tmp_path / "checkout"
    executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)
    carried = dest / ".venv" / "local-runtime"
    carried.write_text("preserve corrupt checkout state")
    (dest / ".git" / "HEAD").unlink()

    with pytest.raises(executor.SyncError) as failure:
        executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)

    assert failure.value.stage == "reclone"
    assert "tracks" in failure.value.stderr.lower()
    assert carried.read_text() == "preserve corrupt checkout state"
    assert (dest / ".venv" / "tracked").read_text() == "upstream environment path"
    assert not list(tmp_path.glob("checkout.bak.*"))


def test_post_swap_validation_exception_restores_corrupt_checkout(
    tmp_path, monkeypatch,
):
    fixture_repo = _init_fixture_repo(tmp_path)
    dest = tmp_path / "checkout"
    executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)
    marker = dest / "original-checkout-marker"
    marker.write_text("original tree")
    (dest / ".git" / "HEAD").unlink()
    real_preflight = executor._integrity_preflight

    def raise_after_swap(path, deadline, secret=None):
        if Path(path) == dest and not marker.exists():
            raise OSError("simulated post-swap validation error")
        return real_preflight(path, deadline, secret)

    monkeypatch.setattr(executor, "_integrity_preflight", raise_after_swap)

    with pytest.raises(executor.SyncError) as failure:
        executor.sync_repo(fixture_repo.as_uri(), "main", dest, None)

    assert failure.value.stage == "restore"
    assert "post-swap validation error" in failure.value.stderr
    assert marker.read_text() == "original tree"
    assert not list(tmp_path.glob("checkout.bak.*"))


@pytest.mark.parametrize(
    "stage",
    ["clone", "fetch", "hygiene", "checkout", "clean", "reset",
     "reclone", "cutover", "restore"],
)
def test_sync_command_errors_always_have_stage_and_scrubbed_stderr(
    tmp_path, monkeypatch, stage,
):
    token = "ghp_raw_fixture_token"
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()

    class FailedProcess:
        pid = 12345
        returncode = 128

        def __init__(self, *_args, **_kwargs):
            pass

        def communicate(self, timeout=None):
            return "", f"failed {token}; Authorization: Basic {basic}"

    monkeypatch.setattr(executor.subprocess, "Popen", FailedProcess)

    with pytest.raises(executor.SyncError) as failure:
        executor._run_sync_git(
            ["fetch"], cwd=tmp_path,
            deadline=executor.time.monotonic() + 10,
            stage=stage, secret=token,
        )

    assert failure.value.stage == stage
    assert failure.value.stderr
    assert token not in failure.value.stderr
    assert basic not in failure.value.stderr


def test_git_timeout_terminates_and_reaps_process_group(tmp_path, monkeypatch):
    import signal

    calls = []

    class TimedOutProcess:
        pid = 12345
        returncode = None

        def __init__(self, *_args, **kwargs):
            calls.append(("popen", kwargs))
            self.communicate_calls = 0

        def communicate(self, timeout=None):
            calls.append(("communicate", timeout))
            self.communicate_calls += 1
            if self.communicate_calls < 3:
                raise subprocess.TimeoutExpired(["git", "fetch"], timeout)
            self.returncode = -signal.SIGKILL
            return "", ""

    monkeypatch.setattr(executor.subprocess, "Popen", TimedOutProcess)
    monkeypatch.setattr(
        executor.os, "killpg",
        lambda process_group, sig: calls.append(("killpg", process_group, sig)),
    )

    with pytest.raises(executor.SyncError) as failure:
        executor._run_sync_git(
            ["fetch"], cwd=tmp_path,
            deadline=executor.time.monotonic() + 10,
            stage="fetch",
        )

    assert failure.value.stage == "fetch"
    assert calls[0][1]["start_new_session"] is True
    assert [
        call[2] for call in calls if call[0] == "killpg"
    ] == [signal.SIGTERM, signal.SIGKILL]
    assert sum(call[0] == "communicate" for call in calls) == 3


def test_run_job_scrubs_raw_tokens_and_basic_auth_from_sync_errors(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "status.json")
    token = "ghp_raw_exception_secret"
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    stderr = (
        f"server echoed {token}; Authorization: Basic {basic}; "
        f"-c http.extraHeader=Authorization: Basic {basic}"
    )

    def fail_sync(_repo_url, _ref, _dest, _token):
        raise executor.SyncError(
            128, ["git", "-c", f"http.extraHeader=Authorization: Basic {basic}", "fetch"],
            stage="fetch", stderr=stderr, secret=token,
        )

    monkeypatch.setattr(executor, "sync_repo", fail_sync)
    with caplog.at_level("ERROR", logger="gh_cron_mcp"):
        status = executor.run_job(
            name="test-job", repo_url="https://example.invalid/org/repo.git",
            ref="main", entrypoint="true", env_vars=None, token=token,
        )

    failure = [record for record in caplog.records if record.message == "job git sync failed"][0]
    assert status["success"] is False
    assert token not in status["error"]
    assert basic not in status["error"]
    assert failure.extra_fields["stage"] == "fetch"
    assert token not in failure.extra_fields["stderr"]
    assert basic not in failure.extra_fields["stderr"]
    assert token not in str(failure.extra_fields)
    assert basic not in str(failure.extra_fields)


def test_run_job_scrubs_raw_tokens_and_basic_auth_from_exception_fields(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.setattr(storage, "REPOS_DIR", tmp_path / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", tmp_path / "status.json")
    token = "raw_exception_token"
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    message = f"failure {token}; Authorization: Basic {basic}"

    def fail_sync(*_args):
        raise RuntimeError(message)

    monkeypatch.setattr(executor, "sync_repo", fail_sync)
    with caplog.at_level("ERROR", logger="gh_cron_mcp"):
        status = executor.run_job(
            name="test-job", repo_url="https://example.invalid/org/repo.git",
            ref="main", entrypoint="true", env_vars=None, token=token,
        )

    failure = [record for record in caplog.records if record.message == "job failed unexpectedly"][0]
    assert token not in status["error"]
    assert basic not in status["error"]
    assert token not in storage.log_path("test-job").read_text()
    assert token not in str(failure.extra_fields)
    assert basic not in str(failure.extra_fields)


def test_sync_repo_rejects_destination_outside_repos_root(tmp_path, monkeypatch):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    monkeypatch.setattr(storage, "REPOS_DIR", repos_dir)
    outside_dest = tmp_path / "outside" / "job"
    with pytest.raises(executor.SyncError) as exc_info:
        executor.sync_repo(
            "https://example.invalid/org/repo.git", "main", outside_dest, None,
        )
    assert exc_info.value.stage == "restore"
    assert "outside repos root" in exc_info.value.stderr


def test_sync_repo_rejects_symlink_destination_or_git(tmp_path, monkeypatch):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    monkeypatch.setattr(storage, "REPOS_DIR", repos_dir)
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    symlink_dest = repos_dir / "symlink_job"
    symlink_dest.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(executor.SyncError) as exc_info:
        executor.sync_repo(
            "https://example.invalid/org/repo.git", "main", symlink_dest, None,
        )
    assert exc_info.value.stage == "restore"
    assert "containment error" in exc_info.value.stderr


def test_sync_repo_rejects_non_directory_destination(tmp_path, monkeypatch):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    monkeypatch.setattr(storage, "REPOS_DIR", repos_dir)
    file_dest = repos_dir / "file_job"
    file_dest.write_text("not a directory")
    with pytest.raises(executor.SyncError) as exc_info:
        executor.sync_repo(
            "https://example.invalid/org/repo.git", "main", file_dest, None,
        )
    assert exc_info.value.stage == "restore"
    assert "not a directory" in exc_info.value.stderr


def test_recover_corrupt_checkout_cutover_rename_oserror(tmp_path, monkeypatch):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    monkeypatch.setattr(storage, "REPOS_DIR", repos_dir)
    dest = repos_dir / "corrupt_job"
    dest.mkdir()
    (dest / "garbage.txt").write_text("corrupt")

    orig_rename = os.rename

    def failing_rename(src, dst):
        if "bak." in str(dst):
            raise OSError("permission denied during backup rename")
        return orig_rename(src, dst)

    monkeypatch.setattr(os, "rename", failing_rename)
    def fake_sync_fresh(url, ref, target, *args, **kwargs):
        target.mkdir(parents=True, exist_ok=True)
        return "branch"
    monkeypatch.setattr(executor, "_sync_fresh", fake_sync_fresh)
    monkeypatch.setattr(executor, "_carry_persistent_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(executor, "_integrity_preflight", lambda *args, **kwargs: True)

    with pytest.raises(executor.SyncError) as exc_info:
        executor._recover_corrupt_checkout(
            "https://example.invalid/org/repo.git", "main", dest, [],
            deadline=time.monotonic() + 10, repos_dir=repos_dir,
        )
    assert exc_info.value.stage == "cutover"
    assert "permission denied during backup rename" in exc_info.value.stderr
