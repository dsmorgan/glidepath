"""Running version and build commit, resolved once per process."""

import os
from functools import lru_cache
from pathlib import Path

from django.conf import settings

from glidepath_project import __version__

SHORT_SHA_LENGTH = 7


def _is_sha(value):
    return len(value) >= SHORT_SHA_LENGTH and all(c in "0123456789abcdef" for c in value)


def _resolve_git_dir(git_path):
    """Return the git directory, following a worktree `gitdir:` pointer file."""
    if git_path.is_dir():
        return git_path
    if git_path.is_file():
        text = git_path.read_text().strip()
        if text.startswith("gitdir:"):
            target = Path(text[len("gitdir:"):].strip())
            if not target.is_absolute():
                target = git_path.parent / target
            return target if target.is_dir() else None
    return None


def commit_from_git(root):
    """Read the HEAD commit from a .git directory without running git."""
    try:
        git_dir = _resolve_git_dir(Path(root) / ".git")
        if git_dir is None:
            return None
        head = (git_dir / "HEAD").read_text().strip()
        if head.startswith("ref:"):
            ref = head[len("ref:"):].strip()
            sha = None
            # Worktrees keep shared refs in the common dir named by `commondir`.
            dirs = [git_dir]
            common = git_dir / "commondir"
            if common.is_file():
                dirs.append((git_dir / common.read_text().strip()).resolve())
            for d in dirs:
                ref_file = d / ref
                if ref_file.is_file():
                    sha = ref_file.read_text().strip()
                    break
                packed = d / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text().splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == ref and not line.startswith(("#", "^")):
                            sha = parts[0]
                            break
                if sha:
                    break
        else:
            sha = head
        if sha and _is_sha(sha):
            return sha[:SHORT_SHA_LENGTH]
    except Exception:  # never raise: this runs for every request if uncached
        pass
    return None


def resolve_commit(root):
    env = os.environ.get("GLIDEPATH_BUILD_COMMIT", "").strip().lower()
    if _is_sha(env):
        return env[:SHORT_SHA_LENGTH]
    return commit_from_git(root)


def format_version(version, commit):
    return f"{version} ({commit})" if commit else version


@lru_cache(maxsize=1)
def version_string():
    return format_version(__version__, resolve_commit(settings.BASE_DIR))
