import os
import subprocess
from pathlib import Path

from machinations.config import RepoCfg

AUTHOR_NAME = "machinations"
AUTHOR_EMAIL = "machinations@localhost"
HANDOFF = "HANDOFF.md"
_EXCLUDE_HANDOFF = [f":(exclude){HANDOFF}"]
_FALLBACK_DEFAULTS = ("main", "master")
NO_HOOKS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
TIMEOUT_S = 120
NETWORK_TIMEOUT_S = 300  # fetch and push


class GitError(Exception):
    pass


def _env() -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"),
        "HOME": os.environ.get("HOME", str(Path.home())),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/usr/bin/true",
        "LC_ALL": "C",
    }
    for k in ("TMPDIR", "SSH_AUTH_SOCK"):
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def _run(argv: list[str], cwd: Path, check: bool = True,
         timeout: int = TIMEOUT_S) -> subprocess.CompletedProcess:
    if not Path(cwd).is_dir():
        raise GitError(f"directory does not exist: {cwd}")
    try:
        p = subprocess.run(argv, cwd=cwd, env=_env(), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise GitError(f"{' '.join(argv[:3])} timed out after {timeout}s") from e
    except OSError as e:
        raise GitError(f"cannot run {argv[0]}: {e}") from e
    if check and p.returncode != 0:
        raise GitError((p.stderr or p.stdout).strip() or f"{' '.join(argv[:3])} failed ({p.returncode})")
    return p


def _git(cwd: Path, *args: str, check: bool = True,
         timeout: int = TIMEOUT_S) -> subprocess.CompletedProcess:
    # Hooks and fsmonitor are commands a worker could plant (a hooksPath inside the worktree,
    # say); the daemon's git runs outside every sandbox, so it runs none of them.
    return _run(["git", *NO_HOOKS, *args], cwd, check, timeout)


def _has_origin(cwd: Path) -> bool:
    return "origin" in _git(cwd, "remote").stdout.split()


def _ref_exists(cwd: Path, ref: str) -> bool:
    return _git(cwd, "rev-parse", "--verify", "--quiet", ref + "^{commit}", check=False).returncode == 0


def base_ref(repo: RepoCfg) -> str:
    """The ref create_worktree branches from: origin/<default> when origin exists, else <default>."""
    return f"origin/{repo.default_branch}" if _has_origin(Path(repo.path)) else repo.default_branch


def merge_base(worktree: Path, ref: str) -> str:
    """The commit the worktree's HEAD forked from `ref`; stable when `ref` moves on later."""
    return _git(worktree, "merge-base", "HEAD", ref).stdout.strip()


def create_worktree(repo: RepoCfg, task_id: int, attempt: int, home: Path) -> tuple[Path, str]:
    repo_path = Path(repo.path)
    if not repo_path.is_dir():
        raise GitError(f"repo path does not exist: {repo_path}")
    _git(repo_path, "rev-parse", "--git-dir")
    name = f"{task_id}-a{attempt}"
    branch = f"mach/{name}"
    base = base_ref(repo)
    if base.startswith("origin/"):
        _git(repo_path, "fetch", "origin", timeout=NETWORK_TIMEOUT_S)
    if not _ref_exists(repo_path, base):
        raise GitError(f"default branch {repo.default_branch!r} not found in {repo_path} (looked for {base})")
    wt = Path(home) / "worktrees" / repo.name / name
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo_path, "worktree", "add", "--no-track", "-b", branch, str(wt), base)
    return wt, branch


def has_changes(worktree: Path, base: str) -> bool:
    status = _git(worktree, "status", "--porcelain", "--untracked-files=all", "--", ".", *_EXCLUDE_HANDOFF)
    if status.stdout.strip():
        return True
    return int(_git(worktree, "rev-list", "--count", f"{base}..HEAD").stdout.strip() or 0) > 0


def changed_files(worktree: Path, base: str) -> list[str]:
    """Every repo-relative path that differs from `base`: committed, staged, unstaged and
    untracked (ignored files and HANDOFF.md included). A rename lists both paths."""
    names: set[str] = set()
    for args in (("diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", base, "HEAD"),
                 ("diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "-z", base),
                 ("diff", "--name-only", "--no-renames", "--no-ext-diff", "-z", base),
                 ("ls-files", "--others", "-z")):
        names.update(n for n in _git(worktree, *args).stdout.split("\0") if n)
    return sorted(names)


def diff(worktree: Path, base: str) -> str:
    # Intent-to-add makes untracked files appear in the diff without staging content.
    _git(worktree, "add", "-A", "-N", "--", ".", *_EXCLUDE_HANDOFF)
    return _git(worktree, "diff", base, "--", ".", *_EXCLUDE_HANDOFF).stdout


def commit_all(worktree: Path, message: str) -> None:
    _git(worktree, "add", "-A", "--", ".", *_EXCLUDE_HANDOFF)
    if _git(worktree, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return
    _git(worktree, "-c", f"user.name={AUTHOR_NAME}", "-c", f"user.email={AUTHOR_EMAIL}",
         "-c", "commit.gpgsign=false", "commit", "-q", "--no-verify", "-m", message)


def _default_branches(worktree: Path) -> set[str]:
    names = set(_FALLBACK_DEFAULTS)
    p = _git(worktree, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    if p.returncode == 0 and p.stdout.strip().startswith("origin/"):
        names.add(p.stdout.strip().removeprefix("origin/"))
    p = _git(worktree, "ls-remote", "--symref", "origin", "HEAD", check=False)
    for line in p.stdout.splitlines():
        if line.startswith("ref: refs/heads/"):
            names.add(line.split()[1].removeprefix("refs/heads/"))
    return names


def _gh_existing_pr(worktree: Path, branch: str) -> str | None:
    p = _run(["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "url",
              "--jq", ".[0].url // empty"], worktree)
    url = p.stdout.strip()
    return url.splitlines()[-1].strip() if url else None


def _gh_pr_create(worktree: Path, branch: str, title: str, body: str) -> str:
    p = _run(["gh", "pr", "create", "--head", branch, "--title", title, "--body", body], worktree)
    lines = p.stdout.strip().splitlines()
    if not lines:
        raise GitError("gh pr create printed no URL")
    return lines[-1].strip()


def push_and_pr(worktree: Path, branch: str, title: str, body: str) -> str | None:
    if not _has_origin(worktree):
        return None
    if branch in _default_branches(worktree):
        raise GitError(f"refusing to push default branch {branch!r}")
    _git(worktree, "push", "--no-verify", "origin", f"refs/heads/{branch}:refs/heads/{branch}",
         timeout=NETWORK_TIMEOUT_S)
    # A retry after a push or PR that half-worked: reuse the PR already open for the branch.
    return _gh_existing_pr(worktree, branch) or _gh_pr_create(worktree, branch, title, body)


def pr_merged(repo_path: Path, pr_url: str) -> bool:
    p = _run(["gh", "pr", "view", pr_url, "--json", "state", "--jq", ".state"], repo_path)
    return p.stdout.strip() == "MERGED"


def remove_worktree(repo_path: Path, worktree: Path) -> None:
    if Path(worktree).exists():
        _git(repo_path, "worktree", "remove", "--force", str(worktree))
    else:
        _git(repo_path, "worktree", "prune")
