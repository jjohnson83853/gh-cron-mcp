import base64
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import storage
from .logging_config import scrub_credentials

logger = logging.getLogger("gh_cron_mcp")

_TAIL_CHARS = 2000
_GIT_SYNC_TIMEOUT_S = 300
_GIT_TERMINATE_GRACE_S = 1
_HEAD_COMMIT_TIMEOUT_S = 10
_BASIC_AUTH_RE = re.compile(r"(?i)(authorization\s*:\s*basic\s+)[A-Za-z0-9+/=_-]+")
_EXTRA_HEADER_RE = re.compile(
    r"(?i)http\.extraHeader(?:=|\s+)(?:authorization:\s*basic\s+)?[A-Za-z0-9+/=_-]+",
)


def _scrub_sync_text(value: str | bytes, secret: Optional[str] = None) -> str:
    text = value.decode(errors="replace") if isinstance(value, bytes) else value
    text = scrub_credentials(text)
    if secret:
        text = text.replace(secret, "***")
    text = _EXTRA_HEADER_RE.sub("http.extraHeader=***", text)
    return _BASIC_AUTH_RE.sub(r"\1***", text)


def _scrub_command(command: list[str], secret: Optional[str] = None) -> list[str]:
    return [_scrub_sync_text(argument, secret) for argument in command]


class SyncError(subprocess.CalledProcessError):
    """A sanitized Git synchronization failure with its operation stage."""

    def __init__(
        self, returncode: int, cmd: list[str], *, stage: str,
        output: str | bytes = "", stderr: str | bytes = "",
        secret: Optional[str] = None, timed_out: bool = False,
    ):
        self.stage = stage
        self.timed_out = timed_out
        super().__init__(
            returncode, _scrub_command(cmd, secret),
            output=_scrub_sync_text(output, secret),
            stderr=_scrub_sync_text(stderr, secret),
        )


def _sync_error(
    stage: str, message: str, secret: Optional[str] = None, *,
    timed_out: bool = False,
) -> SyncError:
    safe_message = _scrub_sync_text(message, secret)
    return SyncError(
        124 if timed_out else 1, ["git", "sync", stage], stage=stage,
        stderr=safe_message, secret=secret, timed_out=timed_out,
    )



# APScheduler's max_instances=1 only protects a job against overlapping with
# itself *when triggered by the scheduler*. It has no visibility into
# run_job_now, which calls this function directly — so a manual trigger can
# still race a scheduled fire (or another manual trigger) of the same job.
# This guard lives here, inside the plain module-level function, rather than
# on SchedulerService, because SQLAlchemyJobStore persists the scheduled
# callable by reference for restart-recovery — routing scheduled execution
# through a bound method on a stateful object (holding live locks/threads)
# would break that pickling.
_running_jobs: set[str] = set()
_running_lock = threading.Lock()


class JobAlreadyRunning(Exception):
    pass


def _git_auth_args(token: Optional[str]) -> list[str]:
    if not token:
        return []
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return ["-c", f"http.extraHeader=Authorization: Basic {encoded}"]


def _ref_kind(ref: str) -> str:
    if len(ref) == 40 and all(char in "0123456789abcdefABCDEF" for char in ref):
        return "sha"
    if ref.startswith("refs/tags/"):
        return "tag"
    return "branch"


def _ref_candidates(ref: str) -> list[tuple[str, str, str, str]]:
    kind = _ref_kind(ref)
    if kind == "sha":
        return [("sha", ref, ref, ref)]
    if kind == "tag":
        tag = ref.removeprefix("refs/tags/")
        anchor = f"refs/tags/{tag}"
        return [("tag", f"+{anchor}:{anchor}", anchor, anchor)]

    branch = ref.removeprefix("refs/heads/")
    tag = f"refs/tags/{branch}"
    return [
        ("branch", f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
         branch, f"origin/{branch}"),
        ("tag", f"+{tag}:{tag}", tag, tag),
    ]


def _ref_not_found(error: subprocess.CalledProcessError) -> bool:
    details = f"{error.stderr or ''}\n{error.stdout or ''}".lower()
    return any(marker in details for marker in (
        "couldn't find remote ref", "could not find remote ref",
        "did not match any", "no such remote ref",
    ))


def _signal_process_group(process: subprocess.Popen, sig: int) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, sig)
        elif sig == signal.SIGTERM:
            process.terminate()
        else:
            process.kill()
    except ProcessLookupError:
        pass
    except OSError:
        process.kill()


def _terminate_process_group(process: subprocess.Popen) -> None:
    _signal_process_group(process, signal.SIGTERM)
    try:
        process.communicate(timeout=_GIT_TERMINATE_GRACE_S)
    except subprocess.TimeoutExpired:
        _signal_process_group(process, signal.SIGKILL)
        process.communicate()


def _run_sync_git(
    args: list[str], *, cwd: Path, deadline: float,
    stage: str = "fetch", secret: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    command = ["git", *args]
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _sync_error(
            stage, "git sync exceeded its cumulative timeout", secret, timed_out=True,
        )
    try:
        process = subprocess.Popen(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=(os.name == "posix"),
        )
    except OSError as error:
        raise _sync_error(stage, str(error), secret) from None
    try:
        stdout, stderr = process.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        try:
            _terminate_process_group(process)
        except OSError:
            process.kill()
            process.communicate()
        raise SyncError(
            124, command, stage=stage,
            stderr="git sync exceeded its cumulative timeout", secret=secret,
            timed_out=True,
        ) from None
    result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    if process.returncode != 0:
        raise SyncError(
            process.returncode, command, stage=stage,
            output=stdout or "", stderr=stderr or "", secret=secret,
        )
    return result


def _staged_git_error(
    error: subprocess.CalledProcessError, stage: str,
    secret: Optional[str] = None,
) -> SyncError:
    command = error.cmd if isinstance(error.cmd, list) else [str(error.cmd)]
    return SyncError(
        error.returncode, command, stage=stage,
        output=error.stdout or "", stderr=error.stderr or "", secret=secret,
    )


def _ignored_checkout_collision(
    dest: Path, reset_ref: str, deadline: float, secret: Optional[str] = None,
) -> Optional[str]:
    ignored_result = _run_sync_git(
        ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
        cwd=dest, deadline=deadline, stage="checkout", secret=secret,
    )
    tracked_result = _run_sync_git(
        ["ls-tree", "-r", "--name-only", "-z", reset_ref],
        cwd=dest, deadline=deadline, stage="checkout", secret=secret,
    )
    ignored_files: set[str] = set()
    ignored_dirs: set[str] = set()
    for path in ignored_result.stdout.split("\0"):
        if not path:
            continue
        if path.endswith("/"):
            ignored_dirs.add(path[:-1])
        else:
            ignored_files.add(path)
    tracked_paths = {
        path for path in tracked_result.stdout.split("\0") if path
    }
    for tracked in tracked_paths:
        parts = tracked.split("/")
        for end in range(1, len(parts)):
            parent = "/".join(parts[:end])
            if parent in ignored_files or parent in ignored_dirs:
                return parent
    for ignored in ignored_files:
        if ignored in tracked_paths:
            return ignored
        parts = ignored.split("/")
        for end in range(1, len(parts)):
            if "/".join(parts[:end]) in tracked_paths:
                return ignored
    return next((path for path in ignored_dirs if path in tracked_paths), None)


def _checkout_sync_ref(
    kind: str, checkout_ref: str, reset_ref: str, dest: Path, deadline: float,
    *, git_prefix: list[str], cwd: Path, stage: str,
    secret: Optional[str] = None,
) -> None:
    try:
        _run_sync_git(
            [*git_prefix, "checkout", "--force", checkout_ref],
            cwd=cwd, deadline=deadline, stage=stage, secret=secret,
        )
    except subprocess.CalledProcessError as error:
        if kind != "branch" or "pathspec" not in (error.stderr or "").lower():
            raise
        _run_sync_git(
            [*git_prefix, "checkout", "--force", "-b", checkout_ref, reset_ref],
            cwd=cwd, deadline=deadline, stage=stage, secret=secret,
        )


def _integrity_preflight(
    dest: Path, deadline: float, secret: Optional[str] = None,
) -> bool:
    if dest.is_symlink() or not dest.is_dir() or not (dest / ".git").exists():
        return False
    git_prefix = ["-C", str(dest)]
    try:
        _run_sync_git(
            [*git_prefix, "rev-parse", "--git-dir"], cwd=dest.parent,
            deadline=deadline, stage="restore", secret=secret,
        )
        _run_sync_git(
            [*git_prefix, "rev-parse", "--verify", "HEAD^{commit}"],
            cwd=dest.parent, deadline=deadline, stage="restore", secret=secret,
        )
        _run_sync_git(
            [*git_prefix, "fsck", "--connectivity-only", "--no-reflogs"],
            cwd=dest.parent, deadline=deadline, stage="restore", secret=secret,
        )
    except SyncError as error:
        if error.timed_out:
            raise
        return False
    except subprocess.CalledProcessError:
        return False
    return True


def _sibling_pattern(job_name: str, marker: str) -> re.Pattern[str]:
    return re.compile(rf"{re.escape(job_name)}\.{marker}\.[0-9a-f]{{8,}}\Z")


def _restore_interrupted_cutover(
    dest: Path, repos_dir: Path, secret: Optional[str] = None,
) -> None:
    if dest.exists() or dest.is_symlink():
        return
    try:
        dest.parent.resolve().relative_to(Path(repos_dir).resolve())
    except ValueError:
        raise _sync_error("restore", "repository backup is outside repos root", secret) from None
    backups = [
        path for path in dest.parent.iterdir()
        if _sibling_pattern(dest.name, "bak").fullmatch(path.name)
    ]
    if any(path.is_symlink() or not path.is_dir() for path in backups):
        raise _sync_error("restore", "repository backup restore containment error", secret)
    if backups:
        newest = max(backups, key=lambda path: (path.stat().st_mtime_ns, path.name))
        try:
            os.rename(newest, dest)
        except OSError as error:
            raise _sync_error("restore", str(error), secret) from None


def _unique_sibling(dest: Path, marker: str) -> Path:
    for _ in range(10):
        candidate = dest.with_name(
            f"{dest.name}.{marker}.{uuid.uuid4().hex[:8]}",
        )
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
    raise RuntimeError(f"could not allocate unique {marker} sibling")


def _guarded_rmtree(target: Path, *, repos_dir: Path, job_name: str) -> None:
    target = Path(target)
    root = Path(repos_dir).resolve()
    try:
        target.parent.resolve().relative_to(root)
    except ValueError:
        raise ValueError("repository wipe containment error: target is outside repos root") from None
    owned_artifact = any(
        _sibling_pattern(job_name, marker).fullmatch(target.name)
        for marker in ("tmp", "bak")
    )
    if target.is_symlink():
        raise ValueError("repository wipe containment error: target is a symlink")
    if (target / ".git").is_symlink():
        raise ValueError("repository wipe containment error: .git is a symlink")
    if not owned_artifact:
        raise ValueError("repository wipe containment error: target is not owned by this job")
    if target.exists() and not target.is_dir():
        raise ValueError("repository wipe containment error: target is not a directory")
    if target.exists():
        shutil.rmtree(target)


def _cleanup_stale_siblings(
    dest: Path, repos_dir: Optional[Path] = None, secret: Optional[str] = None,
) -> None:
    root = Path(repos_dir or storage.REPOS_DIR)
    try:
        for sibling in dest.parent.iterdir():
            if any(
                _sibling_pattern(dest.name, marker).fullmatch(sibling.name)
                for marker in ("tmp", "bak")
            ):
                _guarded_rmtree(sibling, repos_dir=root, job_name=dest.name)
    except (OSError, ValueError) as error:
        raise _sync_error("restore", str(error), secret) from None


def _carry_persistent_state(
    source: Path, target: Path, *, deadline: Optional[float] = None,
    secret: Optional[str] = None,
) -> None:
    tracked_paths: Optional[set[str]] = None
    if deadline is not None:
        tree = _run_sync_git(
            ["-C", str(target), "ls-tree", "-r", "--name-only", "-z", "HEAD"],
            cwd=target.parent, deadline=deadline, stage="reclone", secret=secret,
        )
        tracked_paths = {path for path in tree.stdout.split("\0") if path}
    for name in (".venv", "node_modules"):
        if tracked_paths is not None and any(
            path == name or path.startswith(f"{name}/") for path in tracked_paths
        ):
            raise _sync_error(
                "reclone", f"fetched tree tracks paths inside persistent environment {name}",
                secret,
            )
    for name in (".venv", "node_modules"):
        source_environment = source / name
        if not source_environment.is_dir() and not source_environment.is_symlink():
            continue
        target_environment = target / name
        if target_environment.is_symlink() or (
            tracked_paths is not None and target_environment.exists()
        ):
            raise _sync_error(
                "reclone", f"persistent environment destination collision: {name}", secret,
            )
        try:
            shutil.copytree(
                source_environment, target_environment, dirs_exist_ok=True,
                copy_function=os.link, symlinks=True,
            )
        except OSError:
            try:
                shutil.copytree(
                    source_environment, target_environment, dirs_exist_ok=True,
                    copy_function=shutil.copy2, symlinks=True,
                )
            except OSError as error:
                raise _sync_error("reclone", str(error), secret) from None


def _clean_for_checkout(
    dest: Path, reset_ref: str, deadline: float, secret: Optional[str] = None,
) -> None:
    try:
        _run_sync_git(
            ["clean", "-fd"], cwd=dest, deadline=deadline, stage="clean", secret=secret,
        )
    except subprocess.CalledProcessError as error:
        raise _staged_git_error(error, "clean", secret) from None
    if any(path.name != ".git" for path in dest.iterdir()):
        collision = _ignored_checkout_collision(dest, reset_ref, deadline, secret)
        if collision:
            error = subprocess.CalledProcessError(
                1, ["git", "checkout", "--force"],
                stderr=(
                    "The following ignored working tree path would be "
                    f"overwritten by checkout:\n\t{collision}\n"
                ),
            )
            raise _staged_git_error(error, "checkout", secret) from None


def _fetch_and_checkout(
    repo_url: str, ref: str, dest: Path, auth_args: list[str],
    deadline: float, method: str, secret: Optional[str] = None,
) -> str:
    fresh = method in ("clone", "reclone")
    git_prefix = ["-C", str(dest)] if fresh else []
    git_cwd = dest.parent if fresh else dest
    remote_action = "add" if fresh else "set-url"
    remote_stage = "reclone" if method == "reclone" else (
        "clone" if method == "clone" else "hygiene"
    )
    _run_sync_git(
        [*git_prefix, "remote", remote_action, "origin", repo_url],
        cwd=git_cwd, deadline=deadline, stage=remote_stage, secret=secret,
    )
    candidates = _ref_candidates(ref)
    for index, (kind, refspec, checkout_ref, reset_ref) in enumerate(candidates):
        fetch_stage = "reclone" if method == "reclone" else "fetch"
        try:
            _run_sync_git(
                [*git_prefix, *auth_args, "fetch", "--depth", "1", "--force",
                 "origin", refspec],
                cwd=git_cwd, deadline=deadline, stage=fetch_stage, secret=secret,
            )
        except subprocess.CalledProcessError as error:
            if index + 1 < len(candidates) and _ref_not_found(error):
                continue
            if isinstance(error, SyncError):
                raise
            raise _staged_git_error(error, fetch_stage, secret) from None
        if method == "fetch":
            _clean_for_checkout(dest, reset_ref, deadline, secret)
        checkout_stage = "reclone" if method == "reclone" else "checkout"
        _checkout_sync_ref(
            kind, checkout_ref, reset_ref, dest, deadline,
            git_prefix=git_prefix, cwd=git_cwd, stage=checkout_stage, secret=secret,
        )
        _run_sync_git(
            [*git_prefix, "reset", "--hard", reset_ref],
            cwd=git_cwd, deadline=deadline, stage="reset", secret=secret,
        )
        return kind
    stage = "reclone" if method == "reclone" else "fetch"
    raise _sync_error(stage, "git ref could not be resolved", secret)


def _sync_fresh(
    repo_url: str, ref: str, dest: Path, auth_args: list[str], deadline: float,
    secret: Optional[str] = None, *, recovery: bool = False,
) -> str:
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _run_sync_git(
            ["init", str(dest)], cwd=dest.parent, deadline=deadline,
            stage="reclone" if recovery else "clone", secret=secret,
        )
    except OSError as error:
        raise _sync_error("reclone" if recovery else "clone", str(error), secret) from None
    return _fetch_and_checkout(
        repo_url, ref, dest, auth_args, deadline,
        "reclone" if recovery else "clone", secret,
    )


def _sync_existing(
    repo_url: str, ref: str, dest: Path, auth_args: list[str], deadline: float,
    secret: Optional[str] = None,
) -> str:
    return _fetch_and_checkout(
        repo_url, ref, dest, auth_args, deadline, "fetch", secret,
    )


def _recover_corrupt_checkout(
    repo_url: str, ref: str, dest: Path, auth_args: list[str],
    deadline: float, repos_dir: Path, secret: Optional[str] = None,
) -> tuple[str, str]:
    try:
        temp_dest = _unique_sibling(dest, "tmp")
        backup_dest = _unique_sibling(dest, "bak")
    except RuntimeError as error:
        raise _sync_error("reclone", str(error), secret) from None
    kind = _sync_fresh(
        repo_url, ref, temp_dest, auth_args, deadline, secret, recovery=True,
    )
    if not _integrity_preflight(temp_dest, deadline, secret):
        raise _sync_error("reclone", "recovery build failed integrity preflight", secret)
    _carry_persistent_state(dest, temp_dest, deadline=deadline, secret=secret)
    try:
        os.rename(dest, backup_dest)
    except OSError as error:
        raise _sync_error("cutover", str(error), secret) from None
    try:
        os.rename(temp_dest, dest)
    except OSError as error:
        try:
            os.rename(backup_dest, dest)
        except OSError as rollback_error:
            raise _sync_error(
                "cutover",
                f"recovery cutover and rollback both failed: {rollback_error}",
                secret,
            ) from None
        raise _sync_error("cutover", str(error), secret) from None
    try:
        if not _integrity_preflight(dest, deadline, secret):
            raise _sync_error(
                "restore", "recovery build failed post-cutover integrity validation",
                secret,
            )
    except Exception as validation_error:
        try:
            os.rename(dest, temp_dest)
            os.rename(backup_dest, dest)
        except OSError as rollback_error:
            raise _sync_error(
                "restore",
                f"post-cutover validation and rollback both failed: {rollback_error}",
                secret,
            ) from None
        if isinstance(validation_error, SyncError):
            raise validation_error
        raise _sync_error("restore", str(validation_error), secret) from None
    try:
        _guarded_rmtree(backup_dest, repos_dir=repos_dir, job_name=dest.name)
    except (OSError, ValueError) as error:
        raise _sync_error("restore", str(error), secret) from None
    _cleanup_stale_siblings(dest, repos_dir=repos_dir, secret=secret)
    return "reclone", kind


def sync_repo(repo_url: str, ref: str, dest: Path, token: Optional[str]) -> tuple[str, str]:
    deadline = time.monotonic() + _GIT_SYNC_TIMEOUT_S
    dest = Path(dest)
    repos_dir = Path(storage.REPOS_DIR).resolve()
    try:
        dest.parent.resolve().relative_to(repos_dir)
    except ValueError:
        raise _sync_error(
            "restore", "repository destination parent is outside repos root", token,
        ) from None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise _sync_error("restore", str(error), token) from None
    _restore_interrupted_cutover(dest, repos_dir, token)
    if dest.is_symlink() or (dest / ".git").is_symlink():
        raise _sync_error("restore", "repository destination containment error", token)
    if dest.exists() and not dest.is_dir():
        raise _sync_error("restore", "repository destination is not a directory", token)
    auth_token = token if repo_url.startswith("https://") else None
    auth_args = _git_auth_args(auth_token)
    if dest.exists():
        if _integrity_preflight(dest, deadline, token):
            kind = _sync_existing(repo_url, ref, dest, auth_args, deadline, token)
            _cleanup_stale_siblings(dest, repos_dir=repos_dir, secret=token)
            return "fetch", kind
        return _recover_corrupt_checkout(
            repo_url, ref, dest, auth_args, deadline, repos_dir, token,
        )
    kind = _sync_fresh(repo_url, ref, dest, auth_args, deadline, token)
    if not _integrity_preflight(dest, deadline, token):
        raise _sync_error("clone", "fresh checkout failed integrity preflight", token)
    _cleanup_stale_siblings(dest, repos_dir=repos_dir, secret=token)
    return "clone", kind


def _head_commit(
    dest: Path, job: Optional[str] = None, ref: Optional[str] = None,
) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=dest, capture_output=True, text=True,
            timeout=_HEAD_COMMIT_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0:
        return result.stdout.strip()
    logger.warning(
        "repo commit unresolvable",
        extra={"extra_fields": {
            "event": "repo commit unresolvable", "service": "gh_cron_mcp",
            "job": job, "ref": ref, "commit": None, "sync_duration_s": None,
            "method": None, "ref_kind": None,
        }},
    )
    return None

def _tail(text: str) -> tuple[str, bool]:
    text = text or ""
    if len(text) <= _TAIL_CHARS:
        return text, False
    return text[-_TAIL_CHARS:], True


def _scrubbed_tail(text: str, secret: Optional[str] = None) -> tuple[str, bool]:
    return _tail(_scrub_sync_text(text or "", secret))

_DOCKER_CMD_TIMEOUT_S = 15
_DOCKER_STOP_GRACE_S = 10


def _docker_ps_ids(env: dict) -> Optional[set[str]]:
    """IDs of *running* containers on the docker host `env` points at.

    Returns None when the docker CLI is missing or the query fails — callers
    must treat None as "cleanup impossible", never as "no containers".
    """
    try:
        result = subprocess.run(
            ["docker", "ps", "-q"], env=env, capture_output=True, text=True,
            timeout=_DOCKER_CMD_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning(
            "docker ps failed, orphan cleanup unavailable",
            extra={"extra_fields": {"error": type(e).__name__}},
        )
        return None
    if result.returncode != 0:
        logger.warning(
            "docker ps failed, orphan cleanup unavailable",
            extra={"extra_fields": {"stderr": _scrubbed_tail(result.stderr or "")[0]}},
        )
        return None
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def _stop_and_remove(container_id: str, env: dict) -> bool:
    """Best-effort stop+rm of one orphaned container; False if any step failed."""
    ok = True
    for cmd in (
        ["docker", "stop", "--time", str(_DOCKER_STOP_GRACE_S), container_id],
        ["docker", "rm", container_id],
    ):
        try:
            result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=_DOCKER_CMD_TIMEOUT_S)
            if result.returncode != 0:
                ok = False
                logger.warning(
                    "docker cleanup step failed",
                    extra={"extra_fields": {"container_id": container_id, "cmd": cmd[0] + " " + cmd[1],
                                            "stderr": _scrubbed_tail(result.stderr or "")[0]}},
                )
        except (OSError, subprocess.TimeoutExpired) as e:
            ok = False
            logger.warning(
                "docker cleanup step failed",
                extra={"extra_fields": {"container_id": container_id, "cmd": cmd[0] + " " + cmd[1],
                                        "error": str(e)}},
            )
    return ok


def _reap_orphaned_containers(pre_ids: set[str], env: dict) -> Optional[list[str]]:
    """Stop+rm every running container that appeared since `pre_ids`.

    Returns the reaped ids, or None when the host became unreachable
    (cleanup impossible — caller must not treat that as "nothing to do").
    """
    current = _docker_ps_ids(env)
    if current is None:
        return None
    orphans = sorted(current - pre_ids)
    return [cid for cid in orphans if _stop_and_remove(cid, env)]


def run_job(
    name: str,
    repo_url: str,
    ref: str,
    entrypoint: str,
    env_vars: Optional[dict],
    token: Optional[str],
    timeout: int = 1800,
) -> dict:
    with _running_lock:
        if name in _running_jobs:
            logger.warning(
                "job trigger skipped, already running",
                extra={"extra_fields": {"job": name}},
            )
            raise JobAlreadyRunning(name)
        _running_jobs.add(name)

    storage.ensure_dirs()
    dest = storage.repo_path(name)
    started = datetime.now(timezone.utc).isoformat()
    env = {**os.environ, **(env_vars or {})}
    job_fields = {
        key: _scrub_sync_text(value, token) if isinstance(value, str) else value
        for key, value in {
            "service": "gh_cron_mcp", "job": name, "repo_url": repo_url,
            "ref": ref, "entrypoint": entrypoint, "run_id": started,
            "commit": None, "sync_duration_s": None, "method": None,
            "ref_kind": None,
        }.items()
    }
    docker_host = (env_vars or {}).get("DOCKER_HOST")
    if docker_host:
        job_fields["docker_host"] = _scrub_sync_text(docker_host, token)
    start_time = time.monotonic()
    pre_container_ids: Optional[set[str]] = None

    logger.info("job started", extra={"extra_fields": job_fields})

    try:
        try:
            sync_started = time.monotonic()
            method, ref_kind = sync_repo(repo_url, ref, dest, token)
            commit = _head_commit(dest, job=name, ref=ref)
            sync_duration_s = round(time.monotonic() - sync_started, 2)
            job_fields.update({
                "commit": commit, "sync_duration_s": sync_duration_s,
                "method": method, "ref_kind": ref_kind,
            })
            logger.info(
                "repo synced",
                extra={"extra_fields": {**job_fields, "event": "repo synced"}},
            )
            # Delta-diff against a pre-run snapshot so cleanup touches only
            # containers THIS run started — but on this shared host a
            # container another process starts mid-run is an accepted
            # false positive (no attribution exists).
            pre_container_ids = _docker_ps_ids(env) if env.get("DOCKER_HOST") else None
            result = subprocess.run(
                entrypoint, shell=True, cwd=dest, env=env,
                capture_output=True, text=True, timeout=timeout,
            )
            storage.append_log(
                name,
                _scrub_sync_text(
                    f"\n=== run {started} ===\n{result.stdout}{result.stderr}", token,
                ),
            )
            status = {
                "last_run": started,
                "success": result.returncode == 0,
                "returncode": result.returncode,
                "commit": commit,
            }
            duration_s = round(time.monotonic() - start_time, 2)
            log_fields = {**job_fields, **status, "duration_s": duration_s}
            if result.returncode == 0:
                logger.info("job finished", extra={"extra_fields": log_fields})
            else:
                # Surface the actual failure reason inline — the plaintext log file
                # has the full output, but "why" shouldn't need a second tool call.
                output, truncated = _scrubbed_tail(
                    result.stderr or result.stdout, token,
                )
                log_fields["output_tail"] = output
                log_fields["output_truncated"] = truncated
                logger.error("job finished", extra={"extra_fields": log_fields})
        except subprocess.TimeoutExpired:
            status = {
                "last_run": started, "success": False, "returncode": None,
                "error": "timeout", "commit": job_fields["commit"],
            }
            storage.append_log(name, f"\n=== run {started} TIMED OUT after {timeout}s ===\n")
            timeout_fields = {**job_fields, "timeout_s": timeout}
            # A killed local subprocess does not stop a remote container it
            # started — reap what the run started so the host is not left
            # with orphans.
            if pre_container_ids is not None:
                orphans = _reap_orphaned_containers(pre_container_ids, env)
                if orphans is not None:
                    timeout_fields["orphaned_containers_reaped"] = orphans
                else:
                    timeout_fields["note"] = "docker unreachable during orphan cleanup"
            elif env.get("DOCKER_HOST"):
                timeout_fields["note"] = "no pre-run container snapshot; remote container (if any) may still be running"
            logger.error("job timed out", extra={"extra_fields": timeout_fields})
        except subprocess.CalledProcessError as error:
            error_text = _scrub_sync_text(error.stderr or str(error), token)
            stderr_tail, truncated = _tail(error_text)
            stage = getattr(error, "stage", "fetch")
            status = {
                "last_run": started, "success": False, "returncode": error.returncode,
                "error": error_text, "commit": job_fields["commit"],
            }
            storage.append_log(
                name, f"\n=== run {started} git sync failed ===\n{error_text}\n",
            )
            failure_fields = {
                **job_fields, "returncode": error.returncode, "stage": stage,
                "stderr": stderr_tail, "error": stderr_tail,
                "stderr_truncated": truncated,
            }
            logger.error(
                "job git sync failed",
                extra={"extra_fields": failure_fields},
            )
        except Exception as error:
            error_text = _scrub_sync_text(str(error), token)
            status = {
                "last_run": started, "success": False, "returncode": None,
                "error": error_text, "commit": job_fields["commit"],
            }
            storage.append_log(
                name, f"\n=== run {started} unexpected error ===\n{error_text}\n",
            )
            logger.error(
                "job failed unexpectedly",
                extra={"extra_fields": {**job_fields, "error": error_text}},
            )


        storage.write_job_status(name, status)
        return status
    finally:
        with _running_lock:
            _running_jobs.discard(name)
