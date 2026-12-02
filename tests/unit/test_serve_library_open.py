"""POST /library/open: the engine opens the library folder in the system file
browser, creating it first so the button works before the first translation."""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from borgesica.adapters.checkpoints.sqlite_checkpoint import SQLiteCheckpointStore
from borgesica.api import TranslatorEngine
from borgesica.domain.glossary import NullGlossaryExtractor
from borgesica.serve import app as serve_app
from borgesica.serve.app import create_app
from tests.fakes import FakeTranslationProvider


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lib = tmp_path / "library"
    monkeypatch.setenv("BORGESICA_LIBRARY_DIR", str(lib))
    return lib


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    monkeypatch.setattr(serve_app, "open_in_file_browser", calls.append)
    return calls


def _client(tmp_path: Path, token: str | None = None) -> TestClient:
    engine = TranslatorEngine(
        provider=FakeTranslationProvider(),
        checkpoint=SQLiteCheckpointStore(str(tmp_path / "jobs.db")),
        readers={},
        writers={},
        extractor=NullGlossaryExtractor(),
    )
    return TestClient(create_app(engine, session_token=token))


def test_open_creates_and_opens_the_library_folder(
    tmp_path: Path, library: Path, opened: list[Path]
) -> None:
    resp = _client(tmp_path).post("/library/open")

    assert resp.status_code == 200
    assert resp.json() == {"path": str(library)}
    assert library.is_dir()
    assert opened == [library]


def test_open_reports_a_failure_to_launch_the_file_browser(
    tmp_path: Path, library: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_path: Path) -> None:
        raise OSError("no file browser")

    monkeypatch.setattr(serve_app, "open_in_file_browser", boom)

    resp = _client(tmp_path).post("/library/open")

    assert resp.status_code == 500
    assert "no file browser" in resp.json()["detail"]


def test_open_requires_the_session_token(
    tmp_path: Path, library: Path, opened: list[Path]
) -> None:
    resp = _client(tmp_path, token="s3cret").post("/library/open")

    assert resp.status_code == 401
    assert opened == []
