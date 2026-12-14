"""The newest yt-dlp from PyPI is used for downloads; a bad wheel or no network keeps ours."""

from __future__ import annotations

import hashlib
import importlib
import io
import sys
import zipfile

import httpx
import pytest

from mnema.core import ytdlp

NEW = "2099.1.1"
EJS = "0.99.0"


@pytest.fixture(autouse=True)
def _restore_imports():
    """The real yt-dlp is back after each test: the session blocks its network on that module."""
    path = list(sys.path)
    modules = {n: m for n, m in sys.modules.items() if n.split(".")[0] in ("yt_dlp", "yt_dlp_ejs")}
    yield
    sys.path[:] = path
    for name in [n for n in sys.modules if n.split(".")[0] in ("yt_dlp", "yt_dlp_ejs")]:
        del sys.modules[name]
    sys.modules.update(modules)
    importlib.invalidate_caches()


def _meta(name: str, version: str) -> str:
    return f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"


def _wheel(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


YT_WHEEL = _wheel(
    {
        "yt_dlp/__init__.py": "",
        "yt_dlp/version.py": f"__version__ = {NEW!r}\n",
        f"yt_dlp-{NEW}.dist-info/METADATA": _meta("yt-dlp", NEW),
    }
)
EJS_WHEEL = _wheel(
    {
        "yt_dlp_ejs/__init__.py": f"VERSION = {EJS!r}\n",
        f"yt_dlp_ejs-{EJS}.dist-info/METADATA": _meta("yt-dlp-ejs", EJS),
    }
)


def _file(name: str, data: bytes, *, digest: str | None = None) -> dict:
    return {
        "filename": name,
        "packagetype": "bdist_wheel",
        "url": f"https://files.pythonhosted.org/{name}",
        "digests": {"sha256": digest or hashlib.sha256(data).hexdigest()},
    }


def _pypi(version: str = NEW, *, yt_digest: str | None = None, requests: list | None = None):
    """PyPI with one yt-dlp release that pins yt-dlp-ejs for its [default] extra."""
    latest = {
        "info": {
            "version": version,
            "requires_dist": ["requests", f'yt-dlp-ejs=={EJS}; extra == "default"'],
        },
        "urls": [_file(f"yt_dlp-{version}-py3-none-any.whl", YT_WHEEL, digest=yt_digest)],
    }
    ejs = {
        "info": {"version": EJS},
        "urls": [_file(f"yt_dlp_ejs-{EJS}-py3-none-any.whl", EJS_WHEEL)],
    }
    answers = {
        "https://pypi.org/pypi/yt-dlp/json": httpx.Response(200, json=latest),
        f"https://pypi.org/pypi/yt-dlp-ejs/{EJS}/json": httpx.Response(200, json=ejs),
        f"https://files.pythonhosted.org/yt_dlp-{version}-py3-none-any.whl": httpx.Response(
            200, content=YT_WHEEL
        ),
        f"https://files.pythonhosted.org/yt_dlp_ejs-{EJS}-py3-none-any.whl": httpx.Response(
            200, content=EJS_WHEEL
        ),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(str(request.url))
        return answers.get(str(request.url), httpx.Response(404))

    return httpx.MockTransport(handler)


def _used_version() -> str:
    return importlib.import_module("yt_dlp.version").__version__


def test_newer_release_on_pypi_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ytdlp, "TRANSPORT", _pypi())
    messages: list[str] = []
    ytdlp.ensure(lambda fraction, message: messages.append(message))
    assert _used_version() == NEW
    assert importlib.import_module("yt_dlp_ejs").VERSION == EJS  # the pin comes along
    assert any(NEW in message for message in messages)


def test_older_cached_version_is_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    old = ytdlp.folder() / "2098.1.1" / "yt_dlp"
    old.mkdir(parents=True)
    (old / "__init__.py").write_text("")
    monkeypatch.setattr(ytdlp, "TRANSPORT", _pypi())
    ytdlp.ensure()
    assert _used_version() == NEW
    assert not old.exists()


def test_cached_version_works_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ytdlp, "TRANSPORT", _pypi())
    ytdlp.ensure()
    # a later run of the command, offline
    monkeypatch.setattr(ytdlp, "_checked", False)
    sys.path[:] = [p for p in sys.path if not p.startswith(str(ytdlp.folder()))]
    for name in [n for n in sys.modules if n.split(".")[0] in ("yt_dlp", "yt_dlp_ejs")]:
        del sys.modules[name]

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no network", request=request)

    monkeypatch.setattr(ytdlp, "TRANSPORT", httpx.MockTransport(offline))
    ytdlp.ensure()
    assert _used_version() == NEW


def test_wheel_with_a_wrong_checksum_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    installed = _used_version()
    monkeypatch.setattr(ytdlp, "TRANSPORT", _pypi(yt_digest="0" * 64))
    ytdlp.ensure()
    assert _used_version() == installed
    assert not any(ytdlp.folder().glob(NEW))


def test_no_network_keeps_the_installed_yt_dlp(monkeypatch: pytest.MonkeyPatch) -> None:
    installed = _used_version()

    def offline(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no network", request=request)

    monkeypatch.setattr(ytdlp, "TRANSPORT", httpx.MockTransport(offline))
    ytdlp.ensure()
    assert _used_version() == installed


def test_nothing_is_downloaded_when_ours_is_current(monkeypatch: pytest.MonkeyPatch) -> None:
    installed = _used_version()
    requests: list[str] = []
    monkeypatch.setattr(ytdlp, "TRANSPORT", _pypi("2000.1.1", requests=requests))
    ytdlp.ensure()
    assert requests == ["https://pypi.org/pypi/yt-dlp/json"]
    assert _used_version() == installed


def test_pypi_is_asked_once_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []
    monkeypatch.setattr(ytdlp, "TRANSPORT", _pypi("2000.1.1", requests=requests))
    ytdlp.ensure()  # the cookies of the browser
    ytdlp.ensure()  # the download itself
    assert requests == ["https://pypi.org/pypi/yt-dlp/json"]
