import pytest
from fastapi import HTTPException

from app.api.routes.repos import _resolve_user_path
from app.core.config import settings


def test_resolve_allows_path_inside_default_root(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "repo_checkout_dir", str(tmp_path))
    monkeypatch.setattr(settings, "allowed_local_roots", "")
    target = tmp_path / "repos" / "demo"
    assert _resolve_user_path(str(target), "local_path") == target.resolve()


def test_resolve_rejects_path_outside_default_root(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "repo_checkout_dir", str(tmp_path))
    monkeypatch.setattr(settings, "allowed_local_roots", "")
    outside = tmp_path.parent / "other"
    with pytest.raises(HTTPException) as exc:
        _resolve_user_path(str(outside), "local_path")
    assert exc.value.status_code == 400


def test_resolve_allows_explicit_whitelist(tmp_path, monkeypatch) -> None:
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    monkeypatch.setattr(settings, "allowed_local_roots", f"{root_a},{root_b}")
    target = root_b / "x"
    assert _resolve_user_path(str(target), "clone_parent_dir") == target.resolve()


def test_resolve_rejects_outside_explicit_whitelist(tmp_path, monkeypatch) -> None:
    root_a = tmp_path / "a"
    root_a.mkdir()
    monkeypatch.setattr(settings, "allowed_local_roots", str(root_a))
    outside = tmp_path / "z"
    with pytest.raises(HTTPException):
        _resolve_user_path(str(outside), "local_path")


def test_resolve_rejects_empty_path() -> None:
    with pytest.raises(HTTPException):
        _resolve_user_path("   ", "local_path")
