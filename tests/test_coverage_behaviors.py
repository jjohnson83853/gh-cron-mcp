import pytest

import subprocess
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from app import executor, main, server, storage


def test_main_builds_server_and_runs_http_transport(monkeypatch):
    events = []

    class Scheduler:
        def __init__(self, github_token=None):
            events.append(("scheduler", github_token))

    def run_server(self, **kwargs):
        events.append(("run", kwargs))

    monkeypatch.setattr(main, "SchedulerService", Scheduler)
    monkeypatch.setattr(MCPServer, "run", run_server)
    monkeypatch.setenv("GITHUB_TOKEN", "offline-token")
    monkeypatch.setenv("PORT", "9123")
    main.main()
    assert events == [
        ("scheduler", "offline-token"),
        ("run", {"transport": "streamable-http", "stateless_http": True,
                 "json_response": True, "host": "0.0.0.0", "port": 9123}),
    ]


def test_storage_rotates_logs_and_preserves_status(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(storage, "REPOS_DIR", data_dir / "repos")
    monkeypatch.setattr(storage, "LOGS_DIR", data_dir / "logs")
    monkeypatch.setattr(storage, "STATUS_PATH", data_dir / "status.json")
    monkeypatch.setattr(storage, "LOG_CAP_BYTES", 16)
    storage.ensure_dirs()
    assert storage.repo_path("job") == data_dir / "repos" / "job"

    log = storage.log_path("job")
    log.write_text("x" * 20)
    storage.append_log("job", "tail")
    assert log.read_text().endswith("x" * 4 + "tail")
    assert log.stat().st_size < 30

    assert storage.read_status() == {}
    storage.write_job_status("job", {"success": True})
    storage.write_job_status("other", {"success": False})
    assert storage.read_status() == {
        "job": {"success": True}, "other": {"success": False},
    }
    storage.remove_job_status("job")
    storage.remove_job_status("missing")
    assert storage.read_status() == {"other": {"success": False}}


def test_sync_repo_builds_fresh_checkout_with_init_remote_fetch_sequence(
    tmp_path, monkeypatch,
):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir()
    monkeypatch.setattr(storage, "REPOS_DIR", repos_dir)
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(
        ["git", "init", "-b", "stable"], cwd=source, check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@test.local"], cwd=source,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "test"], cwd=source, check=True,
    )
    (source / "run.sh").write_text("#!/bin/sh\necho coverage-fixture\n")
    subprocess.run(["git", "add", "run.sh"], cwd=source, check=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture"], cwd=source, check=True,
        capture_output=True,
    )

    dest = repos_dir / "job"
    commands = []
    real_sync_git = executor._run_sync_git

    def observing_sync_git(args, *, cwd, deadline, stage="fetch", secret=None):
        commands.append(["git", *args])
        return real_sync_git(
            args, cwd=cwd, deadline=deadline, stage=stage, secret=secret,
        )

    monkeypatch.setattr(executor, "_run_sync_git", observing_sync_git)
    method, ref_kind = executor.sync_repo(source.as_uri(), "stable", dest, None)

    assert (method, ref_kind) == ("clone", "branch")
    assert commands[:5] == [
        ["git", "init", str(dest)],
        ["git", "-C", str(dest), "remote", "add", "origin", source.as_uri()],
        ["git", "-C", str(dest), "fetch", "--depth", "1", "--force",
         "origin", "+refs/heads/stable:refs/remotes/origin/stable"],
        ["git", "-C", str(dest), "checkout", "--force", "stable"],
        ["git", "-C", str(dest), "reset", "--hard", "origin/stable"],
    ]
    assert (dest / ".git" / "config").read_text().find(
        f"url = {source.as_uri()}",
    ) >= 0


    assert executor._head_commit(dest) == subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source, check=True,
        capture_output=True, text=True,
    ).stdout.strip()

    def failed_fetch(args, *, cwd, deadline, stage="fetch", secret=None):
        if "fetch" in args:
            raise subprocess.CalledProcessError(1, ["git", *args], stderr="failed")
        return real_sync_git(
            args, cwd=cwd, deadline=deadline, stage=stage, secret=secret,
        )

    monkeypatch.setattr(executor, "_run_sync_git", failed_fetch)
    with pytest.raises(executor.SyncError) as failure:
        executor.sync_repo(
            source.as_uri(), "stable", repos_dir / "failed", None,
        )
    assert failure.value.stage == "fetch"


def test_docker_cleanup_handles_unavailable_host_and_failed_commands(monkeypatch):
    def failed_ps(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 1, stdout="", stderr="denied")

    monkeypatch.setattr(executor.subprocess, "run", failed_ps)
    assert executor._docker_ps_ids({}) is None
    assert executor._reap_orphaned_containers(set(), {}) is None

    calls = []

    def cleanup_run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1 if args[1] == "stop" else 0, stderr="bad")

    monkeypatch.setattr(executor.subprocess, "run", cleanup_run)
    assert executor._stop_and_remove("orphan", {}) is False
    assert [cmd[1] for cmd in calls] == ["stop", "rm"]
    assert executor._tail("x" * 2001) == ("x" * 2000, True)
    assert executor._tail("") == ("", False)


def test_sync_git_deadline_and_launch_errors_keep_stage(tmp_path, monkeypatch):
    with pytest.raises(executor.SyncError) as expired:
        executor._run_sync_git(
            ["fetch"], cwd=tmp_path,
            deadline=executor.time.monotonic() - 1, stage="fetch",
        )
    assert expired.value.stage == "fetch"
    assert "timeout" in expired.value.stderr.lower()

    def unavailable_git(*_args, **_kwargs):
        raise OSError("git executable unavailable")

    monkeypatch.setattr(executor.subprocess, "Popen", unavailable_git)
    with pytest.raises(executor.SyncError) as launch:
        executor._run_sync_git(
            ["fetch"], cwd=tmp_path,
            deadline=executor.time.monotonic() + 10, stage="clone",
        )
    assert launch.value.stage == "clone"
    assert "git executable unavailable" in launch.value.stderr


def test_process_group_falls_back_to_kill_when_group_signal_fails(monkeypatch):
    class Process:
        pid = 12345
        killed = False

        def kill(self):
            self.killed = True

    def fail_group_signal(*_args):
        raise OSError("process group unavailable")

    monkeypatch.setattr(executor.os, "killpg", fail_group_signal)
    process = Process()
    executor._signal_process_group(process, executor.signal.SIGTERM)
    assert process.killed


def test_restore_rejects_backup_parent_outside_repositories_root(tmp_path):
    outside = tmp_path / "outside"
    repos = tmp_path / "repos"
    outside.mkdir()
    repos.mkdir()

    with pytest.raises(executor.SyncError) as failure:
        executor._restore_interrupted_cutover(outside / "job", repos)
    assert failure.value.stage == "restore"
    assert "outside repos root" in failure.value.stderr


def test_unique_sibling_fails_after_repeated_name_collisions(tmp_path, monkeypatch):
    dest = tmp_path / "job"
    (tmp_path / "job.tmp.abcdef01").mkdir()

    class FixedUuid:
        hex = "abcdef0123456789"

    monkeypatch.setattr(executor.uuid, "uuid4", lambda: FixedUuid())
    with pytest.raises(RuntimeError, match="could not allocate unique tmp sibling"):
        executor._unique_sibling(dest, "tmp")


def test_docker_ps_ids_handles_unavailable_and_empty_host(monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise OSError("docker executable unavailable")

    monkeypatch.setattr(executor.subprocess, "run", unavailable)
    assert executor._docker_ps_ids({}) is None

    monkeypatch.setattr(
        executor.subprocess, "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, stdout="\n", stderr="",
        ),
    )
    assert executor._docker_ps_ids({}) == set()
