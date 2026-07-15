"""Workspace generalization — 'bind' kind (caller-owned host directory).

A bind workspace wraps an existing directory (e.g. a Geny session's
workspace) instead of a GAPT-managed git worktree: validated against an
explicit deployment allowlist, no repos/clones, and deletion never removes
the directory.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from gapt_server.domains.workspaces.service import (
    WorkspaceError,
    _bind_roots,
    _validate_bind_dir,
)


class TestBindValidation:
    def test_disabled_without_roots(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.delenv("GAPT_BIND_WORKSPACE_ROOTS", raising=False)
        with pytest.raises(WorkspaceError) as e:
            _validate_bind_dir(str(tmp_path))
        assert e.value.code == "workspace.bind_disabled"

    def test_requires_absolute(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.setenv("GAPT_BIND_WORKSPACE_ROOTS", str(tmp_path))
        with pytest.raises(WorkspaceError) as e:
            _validate_bind_dir("relative/path")
        assert e.value.code == "workspace.bind_invalid_path"

    def test_outside_roots_refused(self, monkeypatch, tmp_path: Path) -> None:
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        monkeypatch.setenv("GAPT_BIND_WORKSPACE_ROOTS", str(allowed))
        with pytest.raises(WorkspaceError) as e:
            _validate_bind_dir(str(outside))
        assert e.value.code == "workspace.bind_outside_roots"

    def test_symlink_escape_refused(self, monkeypatch, tmp_path: Path) -> None:
        """realpath resolution: a symlink inside the root pointing outside
        must be rejected (containment is checked on the REAL path)."""
        allowed = tmp_path / "allowed"
        allowed.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        link = allowed / "sneaky"
        link.symlink_to(outside)
        monkeypatch.setenv("GAPT_BIND_WORKSPACE_ROOTS", str(allowed))
        with pytest.raises(WorkspaceError) as e:
            _validate_bind_dir(str(link))
        assert e.value.code == "workspace.bind_outside_roots"

    def test_deny_list_still_applies(self, monkeypatch) -> None:
        """Even an allowlisted root cannot smuggle a denied path (e.g. an
        operator misconfiguring the root as '/')."""
        monkeypatch.setenv("GAPT_BIND_WORKSPACE_ROOTS", "/")
        with pytest.raises(Exception):  # SecurityInvariantError from validate_mounts
            _validate_bind_dir("/var/run/docker.sock")

    def test_missing_dir_refused(self, monkeypatch, tmp_path: Path) -> None:
        monkeypatch.setenv("GAPT_BIND_WORKSPACE_ROOTS", str(tmp_path))
        with pytest.raises(WorkspaceError) as e:
            _validate_bind_dir(str(tmp_path / "nope"))
        assert e.value.code == "workspace.bind_missing_dir"

    def test_happy_path_returns_realpath(self, monkeypatch, tmp_path: Path) -> None:
        target = tmp_path / "sessions" / "abc" / "workspace"
        target.mkdir(parents=True)
        monkeypatch.setenv("GAPT_BIND_WORKSPACE_ROOTS", str(tmp_path / "sessions"))
        assert _validate_bind_dir(str(target)) == os.path.realpath(str(target))

    def test_multiple_roots_colon_separated(self, monkeypatch, tmp_path: Path) -> None:
        a = tmp_path / "a"; a.mkdir()
        b = tmp_path / "b"; b.mkdir()
        monkeypatch.setenv("GAPT_BIND_WORKSPACE_ROOTS", f"{a}:{b}")
        assert set(_bind_roots()) == {str(a), str(b)}
        assert _validate_bind_dir(str(b)) == os.path.realpath(str(b))
