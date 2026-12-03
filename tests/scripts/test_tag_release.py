"""scripts/tag-release.sh tags the given merge commit, never a later main."""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "tag-release.sh"


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo, version, message):
    (repo / "pyproject.toml").write_text(f'version = "{version}"\n')
    pkg = repo / "src" / "statemachine_engine"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n')
    (repo / "NOTES").write_text(message)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    _git(repo, "push", "-q", "origin", "main")
    return _git(repo, "rev-parse", "HEAD")


def _setup(tmp_path):
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    repo = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(remote), str(repo))
    _git(repo, "checkout", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    return remote, repo


def _run(repo, *args):
    return subprocess.run(
        [str(SCRIPT), *args], cwd=repo, capture_output=True, text=True
    )


def test_tags_given_merge_commit_when_main_has_advanced(tmp_path):
    remote, repo = _setup(tmp_path)
    release = _commit(repo, "1.1.0", "release")
    _commit(repo, "1.1.0", "later work on main")

    result = _run(repo, release)

    assert result.returncode == 0, result.stderr
    assert _git(tmp_path, "--git-dir", str(remote), "rev-parse", "v1.1.0^{commit}") == release
    assert _run(repo, release).returncode == 0


def test_refuses_commit_not_on_main(tmp_path):
    remote, repo = _setup(tmp_path)
    _commit(repo, "1.1.0", "release")
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "x").write_text("x")
    _git(repo, "add", "x")
    _git(repo, "commit", "-q", "-m", "side")
    side = _git(repo, "rev-parse", "HEAD")

    result = _run(repo, side)

    assert result.returncode != 0
    assert _git(tmp_path, "--git-dir", str(remote), "tag", "-l") == ""
