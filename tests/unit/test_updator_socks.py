import builtins
import io
import ntpath
import os
import posixpath
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from astrbot.core import process_reboot as process_reboot_module
from astrbot.core.process_reboot import ProcessRebooter
from astrbot.core.star.updator import PluginUpdator
from astrbot.core.utils.outbound_http import PLUGIN_REPOSITORY
from astrbot.core.zip_updator import RepoZipUpdator
from tests.helpers.filesystem import is_case_insensitive_filesystem


class _FakeJSONResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


class _FakeStreamResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self, chunk_size: int = 8192):
        for start in range(0, len(self._payload), chunk_size):
            yield self._payload[start : start + chunk_size]


class _FakeFailingStreamResponse:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def raise_for_status(self) -> None:
        return None

    async def aiter_bytes(self, chunk_size: int = 8192):  # noqa: ARG002
        yield b"partial"
        raise RuntimeError("stream interrupted")


class _FakeStatusErrorResponse:
    def __init__(self, status_code: int, body: str, url: str):
        self._status_code = status_code
        self._body = body
        self._url = url

    def raise_for_status(self) -> None:
        request = httpx.Request("GET", self._url)
        response = httpx.Response(
            self._status_code,
            text=self._body,
            request=request,
        )
        raise httpx.HTTPStatusError(
            "status error",
            request=request,
            response=response,
        )


def test_process_rebooter_exec_reboot_spawns_new_console_on_windows(
    monkeypatch: pytest.MonkeyPatch,
):
    popen_calls = []
    exit_codes = []
    execv_calls = []

    def fake_popen(args, creationflags=0):
        popen_calls.append((args, creationflags))
        return SimpleNamespace(pid=1234)

    def fake_exit(code):
        exit_codes.append(code)
        raise SystemExit(code)

    def fake_execv(*args):
        execv_calls.append(args)

    monkeypatch.setattr(process_reboot_module.os, "name", "nt")
    monkeypatch.setattr(process_reboot_module.sys, "frozen", False, raising=False)
    monkeypatch.setattr(
        process_reboot_module.subprocess,
        "CREATE_NEW_CONSOLE",
        0x00000010,
        raising=False,
    )
    monkeypatch.setattr(process_reboot_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(process_reboot_module.os, "_exit", fake_exit)
    monkeypatch.setattr(process_reboot_module.os, "execv", fake_execv)

    with pytest.raises(SystemExit) as exc_info:
        ProcessRebooter._exec_reboot(
            r"C:\Python312\python.exe",
            [
                r"C:\Python312\python.exe",
                "main.py",
                "--webui-dir",
                r"C:\AstrBot WebUI\dist",
            ],
        )

    assert exc_info.value.code == 0
    assert popen_calls == [
        (
            [
                r"C:\Python312\python.exe",
                "main.py",
                "--webui-dir",
                r"C:\AstrBot WebUI\dist",
            ],
            process_reboot_module.subprocess.CREATE_NEW_CONSOLE,
        )
    ]
    assert exit_codes == [0]
    assert execv_calls == []


@pytest.mark.parametrize(
    ("cli", "argv", "expected"),
    [
        (
            "0",
            ["main.py", "--webui-dir", "my ui", "--reset-password"],
            ["python", "main.py", "--webui-dir", "my ui"],
        ),
        (
            "1",
            ["astrbot", "run", "--reset-password", "--port", "6190", "--reload"],
            [
                "python",
                "-m",
                "astrbot.cli.__main__",
                "run",
                "--port",
                "6190",
                "--reload",
            ],
        ),
    ],
)
def test_reboot_drops_one_time_password_reset(monkeypatch, cli, argv, expected):
    monkeypatch.setenv("ASTRBOT_CLI", cli)
    monkeypatch.setattr(process_reboot_module.sys, "argv", argv)
    monkeypatch.setattr(process_reboot_module.sys, "frozen", False, raising=False)

    assert ProcessRebooter()._build_reboot_argv("python") == expected


@dataclass
class _FakeAsyncClientState:
    json_payload: object = field(default_factory=list)
    stream_payload: bytes = b""
    init_kwargs: dict | None = None
    requested_urls: list[str] = field(default_factory=list)
    stream_urls: list[str] = field(default_factory=list)


class _FakeStatusErrorAsyncClient:
    def __init__(self, response: _FakeStatusErrorResponse):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get(self, url: str):
        return self._response


class _FakeTimeoutAsyncClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get(self, url: str):
        request = httpx.Request("GET", url)
        raise httpx.ReadTimeout("timed out", request=request)


class _FakeFailingStreamAsyncClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    def stream(self, method: str, url: str):  # noqa: ARG002
        return _FakeFailingStreamResponse()


class _FakeZipArchive:
    def __init__(self, names: list[str]):
        self._names = names

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def namelist(self) -> list[str]:
        return self._names

    def infolist(self) -> list[zipfile.ZipInfo]:
        infos = []
        for name in self._names:
            info = zipfile.ZipInfo(name)
            info.file_size = len(self.read(name))
            infos.append(info)
        return infos

    def open(self, member: zipfile.ZipInfo | str, mode: str = "r"):  # noqa: ARG002
        name = member.filename if isinstance(member, zipfile.ZipInfo) else member
        return io.BytesIO(self.read(name))

    def read(self, name: str) -> bytes:
        if name.endswith("metadata.yaml"):
            return (
                b"name: demo\ndesc: Demo plugin\nversion: 1.0.0\nauthor: AstrBot Team\n"
            )
        return b""


def _build_fake_archive_entries(archive_root: str) -> list[str]:
    return [
        archive_root,
        posixpath.join(archive_root, ".dockerignore"),
        posixpath.join(archive_root, "metadata.yaml"),
    ]


def _build_fake_archive_entries_with_first_file(root_dir: str) -> list[str]:
    return [f"{root_dir}/README.md", f"{root_dir}/src/app.py"]


def _exercise_unzip_file_windows_path_normalization(
    monkeypatch: pytest.MonkeyPatch,
    *,
    updater_module,
    zip_updator_module,
    updater,
    target_dir: str,
    archive_root: str,
    logger_method: str,
) -> dict[str, object | None]:
    captured: dict[str, object | None] = {
        "listdir": None,
        "move": None,
        "cleanup": None,
        "removed": None,
    }

    def fake_listdir(path: str) -> list[str]:
        captured["listdir"] = path
        return [".dockerignore"]

    monkeypatch.setattr(updater_module.os, "makedirs", lambda path, exist_ok=True: None)
    monkeypatch.setattr(updater_module, "ensure_dir", lambda path: None)
    monkeypatch.setattr(updater_module.os.path, "join", ntpath.join)
    monkeypatch.setattr(updater_module.os.path, "normpath", ntpath.normpath)
    monkeypatch.setattr(updater_module.os.path, "commonpath", ntpath.commonpath)
    monkeypatch.setattr(updater_module.os.path, "isdir", lambda path: False)
    monkeypatch.setattr(updater_module.os.path, "exists", lambda path: False)
    monkeypatch.setattr(
        updater_module.zipfile,
        "ZipFile",
        lambda path, mode: _FakeZipArchive(_build_fake_archive_entries(archive_root)),
    )
    monkeypatch.setattr(updater_module.logger, logger_method, lambda message: None)
    monkeypatch.setattr(updater_module.logger, "warning", lambda message: None)
    monkeypatch.setattr(updater_module.os, "listdir", fake_listdir)
    monkeypatch.setattr(
        zip_updator_module.shutil,
        "move",
        lambda src, dst: captured.__setitem__("move", (src, dst)),
    )
    monkeypatch.setattr(
        zip_updator_module.shutil,
        "rmtree",
        lambda path, onerror=None: captured.__setitem__("cleanup", path),
    )
    monkeypatch.setattr(
        updater_module.os,
        "remove",
        lambda path: captured.__setitem__("removed", path),
    )

    updater.unzip_file("temp.zip", target_dir)

    return captured


def _assert_unzip_file_windows_path_normalization(
    captured: dict[str, object | None],
    *,
    target_dir: str,
    archive_root: str,
) -> None:
    normalized_root = ntpath.normpath(archive_root)
    expected_root = (
        target_dir
        if normalized_root == "."
        else ntpath.join(target_dir, normalized_root)
    )
    expected_file = ntpath.join(expected_root, ".dockerignore")

    assert captured["removed"] == "temp.zip"
    if normalized_root == ".":
        assert captured["listdir"] is None
        assert captured["move"] is None
        assert captured["cleanup"] is None
        return

    assert captured["listdir"] == expected_root
    assert captured["move"] == (expected_file, target_dir)
    assert captured["cleanup"] == expected_root


def _build_fake_httpx_module(state: _FakeAsyncClientState) -> SimpleNamespace:
    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            state.init_kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get(self, url: str):
            state.requested_urls.append(url)
            return _FakeJSONResponse(state.json_payload)

        def stream(self, method: str, url: str):
            assert method == "GET"
            state.stream_urls.append(url)
            return _FakeStreamResponse(state.stream_payload)

    return SimpleNamespace(
        AsyncClient=_FakeAsyncClient,
        HTTPStatusError=httpx.HTTPStatusError,
    )


@pytest.fixture
def fake_async_client_state() -> _FakeAsyncClientState:
    return _FakeAsyncClientState()


@pytest.mark.asyncio
async def test_plugin_updator_install_prefers_download_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls = {}
    updator = PluginUpdator()
    updator.plugin_store_path = str(tmp_path)

    async def fake_download_file(
        url: str,
        path: str,
        **kwargs,
    ):  # noqa: ARG001
        del kwargs
        calls["download"] = (url, path)
        Path(path).write_bytes(b"zip-data")

    async def fail_download_from_repo_url(*args, **kwargs):  # noqa: ARG001
        raise AssertionError("install should use download_url instead of GitHub")

    def fake_unzip_file(zip_path: str, target_dir: str):
        calls["unzip"] = (zip_path, target_dir)

    monkeypatch.setattr(updator, "_download_file", fake_download_file)
    monkeypatch.setattr(updator, "download_from_repo_url", fail_download_from_repo_url)
    monkeypatch.setattr(updator, "unzip_file", fake_unzip_file)

    plugin_path = await updator.install(
        "https://github.com/Owner/plugin-name",
        proxy="https://gh-proxy.example",
        download_url="https://cdn.example/plugin.zip",
    )

    expected_path = tmp_path / "plugin_name"
    assert plugin_path == str(expected_path)
    assert calls["download"] == (
        "https://cdn.example/plugin.zip",
        str(expected_path) + ".zip",
    )
    assert calls["unzip"] == (str(expected_path) + ".zip", str(expected_path))


@pytest.mark.asyncio
async def test_plugin_updator_install_download_url_without_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls = {}
    updator = PluginUpdator()
    updator.plugin_store_path = str(tmp_path)

    async def fake_download_file(url: str, path: str, **kwargs):
        del kwargs
        calls["download"] = (url, path)

    def fake_unzip_file(zip_path: str, target_dir: str):
        calls["unzip"] = (zip_path, target_dir)

    monkeypatch.setattr(updator, "_download_file", fake_download_file)
    monkeypatch.setattr(updator, "unzip_file", fake_unzip_file)

    target_dir = tmp_path / "staged" / "plugin"
    plugin_path = await updator.install(
        "",
        download_url="https://cdn.example/plugin.zip",
        target_dir=target_dir,
    )

    assert plugin_path == str(target_dir)
    assert calls["download"] == (
        "https://cdn.example/plugin.zip",
        str(target_dir) + ".zip",
    )
    assert calls["unzip"] == (str(target_dir) + ".zip", str(target_dir))


@pytest.mark.asyncio
async def test_plugin_updator_install_rejects_escaping_target_dir(
    tmp_path: Path,
) -> None:
    updator = PluginUpdator()
    updator.plugin_store_path = str(tmp_path)

    with pytest.raises(Exception, match="目标目录不合法"):
        await updator.install(
            "https://github.com/Owner/plugin-name",
            target_dir=tmp_path / ".." / "outside",
        )


def _write_case_variant_metadata(plugin_dir: Path, name: str) -> None:
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "metadata.yaml").write_text(
        "name: " + name + "\ndesc: demo\nversion: 1.0.0\nauthor: test\n",
        encoding="utf-8",
    )


def _write_case_variant_archive(target_path: str, name: str) -> None:
    with zipfile.ZipFile(target_path, "w") as archive:
        archive.writestr(
            "plugin/metadata.yaml",
            "name: " + name + "\ndesc: demo\nversion: 2.0.0\nauthor: test\n",
        )


def _simulate_case_variant_store(
    monkeypatch: pytest.MonkeyPatch,
    store: Path,
) -> None:
    original_listdir = os.listdir
    original_samefile = os.path.samefile

    def fake_listdir(path="."):
        entries = original_listdir(path)
        if os.path.normpath(str(path)) == str(store):
            return [
                "Plugin_Name" if entry == "plugin_name" else entry for entry in entries
            ]
        return entries

    def fake_samefile(first: str, second: str) -> bool:
        if {Path(first).name, Path(second).name} == {"Plugin_Name", "plugin_name"}:
            return True
        return original_samefile(first, second)

    monkeypatch.setattr(os, "listdir", fake_listdir)
    monkeypatch.setattr(os.path, "samefile", fake_samefile)


@pytest.mark.asyncio
async def test_plugin_updator_install_atomically_replaces_case_variant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = tmp_path / "plugins"
    plugin_dir = store / "plugin_name"
    _write_case_variant_metadata(plugin_dir, "plugin_name")
    (plugin_dir / "old.txt").write_text("old", encoding="utf-8")
    _simulate_case_variant_store(monkeypatch, store)
    updator = PluginUpdator()
    updator.plugin_store_path = str(store)

    async def fake_download(target_path: str, *_args, **_kwargs) -> None:
        _write_case_variant_archive(target_path + ".zip", "Plugin_Name")

    def fake_unzip(zip_path: str, target_dir: str) -> None:
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / "new.txt").write_text("new", encoding="utf-8")
        Path(zip_path).unlink(missing_ok=True)

    monkeypatch.setattr(updator, "download_from_repo_url", fake_download)
    monkeypatch.setattr(updator, "unzip_file", fake_unzip)

    plugin_path = await updator.install("https://github.com/Owner/plugin-name")

    assert plugin_path == str(plugin_dir)
    assert (plugin_dir / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (plugin_dir / "old.txt").exists()
    assert not list(store.glob(".plugin-install-*"))


@pytest.mark.asyncio
async def test_plugin_updator_install_keeps_case_variant_on_extraction_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = tmp_path / "plugins"
    plugin_dir = store / "plugin_name"
    _write_case_variant_metadata(plugin_dir, "plugin_name")
    (plugin_dir / "old.txt").write_text("old", encoding="utf-8")
    _simulate_case_variant_store(monkeypatch, store)
    updator = PluginUpdator()
    updator.plugin_store_path = str(store)

    async def fake_download(target_path: str, *_args, **_kwargs) -> None:
        _write_case_variant_archive(target_path + ".zip", "Plugin_Name")

    def fail_unzip(_zip_path: str, _target_dir: str) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(updator, "download_from_repo_url", fake_download)
    monkeypatch.setattr(updator, "unzip_file", fail_unzip)

    with pytest.raises(RuntimeError, match="disk full"):
        await updator.install("https://github.com/Owner/plugin-name")

    assert (plugin_dir / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (plugin_dir / "new.txt").exists()
    assert not list(store.glob(".plugin-install-*"))


@pytest.mark.asyncio
async def test_plugin_updator_install_replaces_case_variant_on_case_sensitive_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if is_case_insensitive_filesystem(tmp_path):
        pytest.skip("requires a case-sensitive store")
    store = tmp_path / "plugins"
    variant_dir = store / "Plugin_Name"
    _write_case_variant_metadata(variant_dir, "Plugin_Name")
    (variant_dir / "old.txt").write_text("old", encoding="utf-8")
    updator = PluginUpdator()
    updator.plugin_store_path = str(store)

    async def fake_download(target_path: str, *_args, **_kwargs) -> None:
        _write_case_variant_archive(target_path + ".zip", "plugin_name")

    def fake_unzip(zip_path: str, target_dir: str) -> None:
        target = Path(target_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / "new.txt").write_text("new", encoding="utf-8")
        Path(zip_path).unlink(missing_ok=True)

    monkeypatch.setattr(updator, "download_from_repo_url", fake_download)
    monkeypatch.setattr(updator, "unzip_file", fake_unzip)

    plugin_path = await updator.install("https://github.com/Owner/plugin-name")

    assert plugin_path == str(variant_dir)
    assert (variant_dir / "new.txt").read_text(encoding="utf-8") == "new"
    assert not (variant_dir / "old.txt").exists()
    assert sorted(entry.name for entry in store.iterdir()) == ["Plugin_Name"]
    assert not list(store.glob(".plugin-install-*"))


@pytest.mark.asyncio
async def test_plugin_updator_install_rejects_ambiguous_case_variant_directories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = tmp_path / "plugins"
    _write_case_variant_metadata(store / "Plugin_Name", "Plugin_Name")
    updator = PluginUpdator()
    updator.plugin_store_path = str(store)
    original_listdir = os.listdir

    def fake_listdir(path="."):
        if os.path.normpath(str(path)) == str(store):
            return ["Plugin_Name", "PLUGIN_NAME"]
        return original_listdir(path)

    monkeypatch.setattr(os, "listdir", fake_listdir)

    async def fake_download(_target_path: str, *_args, **_kwargs) -> None:
        raise AssertionError("ambiguous store must be rejected before download")

    monkeypatch.setattr(updator, "download_from_repo_url", fake_download)

    with pytest.raises(Exception, match="多个大小写变体目录"):
        await updator.install("https://github.com/Owner/plugin-name")

    assert [entry.name for entry in store.iterdir()] == ["Plugin_Name"]


@pytest.mark.asyncio
async def test_plugin_updator_install_rejects_case_variant_symlink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = tmp_path / "plugins"
    store.mkdir(parents=True)
    outside = tmp_path / "outside"
    _write_case_variant_metadata(outside, "plugin_name")
    (store / "Plugin_Name").symlink_to(outside, target_is_directory=True)
    updator = PluginUpdator()
    updator.plugin_store_path = str(store)

    async def fake_download(target_path: str, *_args, **_kwargs) -> None:
        _write_case_variant_archive(target_path + ".zip", "plugin_name")

    monkeypatch.setattr(updator, "download_from_repo_url", fake_download)

    with pytest.raises(Exception, match="已存在"):
        await updator.install("https://github.com/Owner/plugin-name")

    assert (outside / "metadata.yaml").is_file()
    assert (store / "Plugin_Name").is_symlink()


@pytest.mark.asyncio
async def test_plugin_updator_install_rejects_unrelated_case_variant_plugin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = tmp_path / "plugins"
    variant_dir = store / "Plugin_Name"
    _write_case_variant_metadata(variant_dir, "unrelated_plugin")
    (variant_dir / "old.txt").write_text("old", encoding="utf-8")
    updator = PluginUpdator()
    updator.plugin_store_path = str(store)

    async def fake_download(target_path: str, *_args, **_kwargs) -> None:
        _write_case_variant_archive(target_path + ".zip", "plugin_name")

    monkeypatch.setattr(updator, "download_from_repo_url", fake_download)

    with pytest.raises(Exception, match="已存在"):
        await updator.install("https://github.com/Owner/plugin-name")

    assert (variant_dir / "old.txt").read_text(encoding="utf-8") == "old"
    assert (
        not (variant_dir / "metadata.yaml")
        .read_text(encoding="utf-8")
        .startswith("name: plugin_name")
    )


@pytest.mark.asyncio
async def test_plugin_updator_install_rejects_regular_file_case_variant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    store = tmp_path / "plugins"
    store.mkdir(parents=True)
    (store / "Plugin_Name").write_text("archive", encoding="utf-8")
    updator = PluginUpdator()
    updator.plugin_store_path = str(store)

    async def fake_download(target_path: str, *_args, **_kwargs) -> None:
        _write_case_variant_archive(target_path + ".zip", "plugin_name")

    monkeypatch.setattr(updator, "download_from_repo_url", fake_download)

    with pytest.raises(Exception, match="已存在"):
        await updator.install("https://github.com/Owner/plugin-name")

    assert (store / "Plugin_Name").read_text(encoding="utf-8") == "archive"


def _plugin_updator_for_update(tmp_path: Path) -> PluginUpdator:
    updater = PluginUpdator.__new__(PluginUpdator)
    updater.plugin_store_path = str(tmp_path)
    return updater


def _stub_plugin_update_fs(
    monkeypatch: pytest.MonkeyPatch, updater: PluginUpdator
) -> None:
    monkeypatch.setattr(updater, "validate_plugin_archive", lambda _path: None)

    def fake_unzip(_archive: str, target: str) -> None:
        Path(target).mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(updater, "unzip_file", fake_unzip)


@pytest.mark.asyncio
async def test_plugin_updator_update_uses_explicit_repo_when_plugin_metadata_is_empty(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: dict[str, tuple[str, str, str]] = {}
    updater = _plugin_updator_for_update(tmp_path)
    plugin = SimpleNamespace(
        name="demo_plugin",
        repo="",
        root_dir_name="demo_plugin",
    )

    async def fake_download_from_repo_url(
        plugin_path: str,
        repo_url: str,
        proxy: str = "",
    ) -> None:
        calls["download"] = (plugin_path, repo_url, proxy)

    monkeypatch.setattr(updater, "download_from_repo_url", fake_download_from_repo_url)
    _stub_plugin_update_fs(monkeypatch, updater)

    await updater.update(
        plugin,
        proxy="https://mirror.example",
        repo_url="https://github.com/example/plugin",
    )

    assert plugin.repo == ""
    assert calls["download"] == (
        str(tmp_path / "demo_plugin"),
        "https://github.com/example/plugin",
        "https://mirror.example",
    )


@pytest.mark.asyncio
async def test_plugin_updator_update_prefers_explicit_repo_over_plugin_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: dict[str, tuple[str, str, str]] = {}
    updater = _plugin_updator_for_update(tmp_path)
    plugin = SimpleNamespace(
        name="demo_plugin",
        repo="https://github.com/local/stale",
        root_dir_name="demo_plugin",
    )

    async def fake_download_from_repo_url(
        plugin_path: str,
        repo_url: str,
        proxy: str = "",
    ) -> None:
        calls["download"] = (plugin_path, repo_url, proxy)

    monkeypatch.setattr(updater, "download_from_repo_url", fake_download_from_repo_url)
    _stub_plugin_update_fs(monkeypatch, updater)

    await updater.update(
        plugin,
        proxy="https://mirror.example",
        repo_url="https://github.com/example/plugin",
    )

    assert plugin.repo == "https://github.com/local/stale"
    assert calls["download"] == (
        str(tmp_path / "demo_plugin"),
        "https://github.com/example/plugin",
        "https://mirror.example",
    )


@pytest.mark.asyncio
async def test_plugin_updator_update_prefers_download_url_over_repo_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: dict[str, tuple[str, str]] = {}
    updater = _plugin_updator_for_update(tmp_path)
    plugin = SimpleNamespace(
        name="demo_plugin",
        repo="https://github.com/local/stale",
        root_dir_name="demo_plugin",
    )

    async def fake_download_file(
        url: str,
        path: str,
        **kwargs,
    ) -> None:
        del kwargs
        calls["download"] = (url, path)

    async def fail_download_from_repo_url(*args, **kwargs):
        del args, kwargs
        raise AssertionError("update should use download_url instead of GitHub")

    monkeypatch.setattr(updater, "_download_file", fake_download_file)
    monkeypatch.setattr(updater, "download_from_repo_url", fail_download_from_repo_url)
    _stub_plugin_update_fs(monkeypatch, updater)

    await updater.update(
        plugin,
        download_url="https://cdn.example/plugin.zip",
        repo_url="https://github.com/example/plugin",
    )

    assert plugin.repo == "https://github.com/local/stale"
    assert calls["download"] == (
        "https://cdn.example/plugin.zip",
        str(tmp_path / "demo_plugin") + ".zip",
    )


@pytest.mark.asyncio
async def test_plugin_updator_update_uses_download_url_without_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: dict[str, tuple[str, str]] = {}
    updater = _plugin_updator_for_update(tmp_path)
    plugin = SimpleNamespace(
        name="demo_plugin",
        repo="",
        root_dir_name="demo_plugin",
    )

    async def fake_download_file(
        url: str,
        path: str,
        **kwargs,
    ) -> None:
        del kwargs
        calls["download"] = (url, path)

    async def fail_download_from_repo_url(*args, **kwargs):
        del args, kwargs
        raise AssertionError("update should use download_url instead of GitHub")

    monkeypatch.setattr(updater, "_download_file", fake_download_file)
    monkeypatch.setattr(updater, "download_from_repo_url", fail_download_from_repo_url)
    _stub_plugin_update_fs(monkeypatch, updater)

    await updater.update(plugin, download_url="https://cdn.example/plugin.zip")

    assert calls["download"] == (
        "https://cdn.example/plugin.zip",
        str(tmp_path / "demo_plugin") + ".zip",
    )


@pytest.mark.asyncio
async def test_plugin_updator_update_uses_plugin_repo_when_repo_url_omitted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: dict[str, tuple[str, str, str]] = {}
    updater = _plugin_updator_for_update(tmp_path)
    plugin = SimpleNamespace(
        name="demo_plugin",
        repo="https://github.com/local/installed",
        root_dir_name="demo_plugin",
    )

    async def fake_download_from_repo_url(
        plugin_path: str,
        repo_url: str,
        proxy: str = "",
    ) -> None:
        calls["download"] = (plugin_path, repo_url, proxy)

    monkeypatch.setattr(updater, "download_from_repo_url", fake_download_from_repo_url)
    _stub_plugin_update_fs(monkeypatch, updater)

    await updater.update(plugin, proxy="https://mirror.example")

    assert plugin.repo == "https://github.com/local/installed"
    assert calls["download"] == (
        str(tmp_path / "demo_plugin"),
        "https://github.com/local/installed",
        "https://mirror.example",
    )


@pytest.mark.parametrize("target_kind", ["absolute", "relative"])
def test_plugin_unzip_file_handles_long_archive_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_kind: str,
) -> None:
    zip_path = tmp_path / "plugin.zip"
    target_dir = tmp_path / "plugin"
    archive_root = "demo-plugin-" + "a" * 40
    # The original destination is 270 characters; shortening the SHA saves 32.
    filename_length = 270 - len(str(target_dir / archive_root)) - 1
    assert 3 < filename_length <= 255
    member_path = "x" * (filename_length - 3) + ".py"

    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(
            f"{archive_root}/metadata.yaml",
            "name: demo\ndesc: Demo plugin\nversion: 1.0.0\nauthor: AstrBot Team\n",
        )
        archive.writestr(f"{archive_root}/{member_path}", "VALUE = 1\n")
        archive.writestr(f"{archive_root}/empty/", "")

    original_open = builtins.open

    def open_with_path_limit(file, mode="r", *args, **kwargs):
        # Enforce MAX_PATH even on hosts that support longer paths.
        if isinstance(file, (str, os.PathLike)):
            path = os.fspath(file)
            if len(os.path.abspath(path)) >= 260:
                raise FileNotFoundError(2, "Path exceeds MAX_PATH", path)
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", open_with_path_limit)
    target = str(target_dir)
    if target_kind == "relative":
        monkeypatch.chdir(tmp_path)
        target = "plugin"

    updater = PluginUpdator.__new__(PluginUpdator)
    updater.unzip_file(str(zip_path), target)

    assert (target_dir / member_path).read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (target_dir / "metadata.yaml").is_file()
    assert (target_dir / "empty").is_dir()
    assert {entry.name for entry in target_dir.iterdir()} == {
        "metadata.yaml",
        member_path,
        "empty",
    }
    assert not zip_path.exists()


@pytest.mark.parametrize(
    ("archive_root", "extracted_root"),
    [
        ("demo-" + "a" * 40, "demo-" + "a" * 8),
        ("demo-" + "A" * 40 + "/plugin", "demo-" + "A" * 8 + "/plugin"),
        ("demo-main", "demo-main"),
        ("demo-v1.0.0", "demo-v1.0.0"),
        ("demo-12345678", "demo-12345678"),
        ("demo-" + "g" * 40, "demo-" + "g" * 40),
        ("./demo-" + "a" * 40, "demo-" + "a" * 40),
        ("", ""),
    ],
)
def test_plugin_unzip_file_only_shortens_full_root_sha(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive_root: str,
    extracted_root: str,
) -> None:
    zip_path = tmp_path / "plugin.zip"
    target_dir = tmp_path / "plugin"
    prefix = f"{archive_root}/" if archive_root else ""
    internal_path = "src/nested-" + "a" * 40 + "/main.py"
    with zipfile.ZipFile(zip_path, "w") as archive:
        if archive_root:
            archive.writestr(f"{archive_root}/", "")
        archive.writestr(
            f"{prefix}metadata.yaml",
            "name: demo\ndesc: Demo plugin\nversion: 1.0.0\nauthor: AstrBot Team\n",
        )
        archive.writestr(f"{prefix}{internal_path}", "VALUE = 1\n")

    original_open = builtins.open
    destinations = []

    def record_destination(file, mode="r", *args, **kwargs):
        if mode == "wb" and isinstance(file, (str, os.PathLike)):
            destinations.append(Path(file))
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", record_destination)
    updater = PluginUpdator.__new__(PluginUpdator)
    updater.unzip_file(str(zip_path), str(target_dir))

    assert destinations == [
        target_dir / extracted_root / "metadata.yaml",
        target_dir / extracted_root / internal_path,
    ]
    assert (target_dir / internal_path).read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (target_dir / "metadata.yaml").is_file()
    if extracted_root:
        assert not (target_dir / extracted_root).exists()
    assert not zip_path.exists()


def test_plugin_unzip_file_rejects_metadata_yml(tmp_path: Path) -> None:
    zip_path = tmp_path / "plugin.zip"
    target_dir = tmp_path / "plugin"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(
            "demo-plugin/metadata.yml",
            "\n".join(
                [
                    "name: demo_plugin",
                    "desc: Demo plugin",
                    "version: 1.0.0",
                    "author: AstrBot Team",
                ]
            ),
        )
        archive.writestr("demo-plugin/main.py", "VALUE = 1\n")

    updater = PluginUpdator.__new__(PluginUpdator)
    with pytest.raises(ValueError, match="未找到 metadata.yaml"):
        updater.unzip_file(str(zip_path), str(target_dir))

    assert not target_dir.exists()


def test_plugin_unzip_file_rejects_archive_without_metadata(tmp_path: Path) -> None:
    zip_path = tmp_path / "plugin.zip"
    target_dir = tmp_path / "plugin"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("demo-plugin/main.py", "VALUE = 1\n")

    updater = PluginUpdator.__new__(PluginUpdator)
    with pytest.raises(ValueError, match="未找到 metadata.yaml"):
        updater.unzip_file(str(zip_path), str(target_dir))

    assert not target_dir.exists()


def test_plugin_unzip_file_rejects_path_traversal(tmp_path: Path) -> None:
    zip_path = tmp_path / "plugin.zip"
    target_dir = tmp_path / "plugin"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(
            "demo-plugin/metadata.yaml",
            "\n".join(
                [
                    "name: demo_plugin",
                    "desc: Demo plugin",
                    "version: 1.0.0",
                    "author: AstrBot Team",
                ]
            ),
        )
        archive.writestr("../escape.txt", "escape")

    updater = PluginUpdator.__new__(PluginUpdator)
    updater.validate_plugin_archive = lambda _zip_path: "demo-plugin/metadata.yaml"
    with pytest.raises(ValueError, match="Archive path escapes root directory"):
        updater.unzip_file(str(zip_path), str(target_dir))

    assert not (tmp_path / "escape.txt").exists()


def test_plugin_validate_archive_rejects_incomplete_metadata(tmp_path: Path) -> None:
    zip_path = tmp_path / "plugin.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(
            "demo-plugin/metadata.yaml",
            "\n".join(
                [
                    "name: demo_plugin",
                    "desc: Demo plugin",
                    "author: AstrBot Team",
                ]
            ),
        )
        archive.writestr("demo-plugin/main.py", "VALUE = 1\n")

    with pytest.raises(ValueError, match="version"):
        PluginUpdator.validate_plugin_archive(str(zip_path))


def test_plugin_validate_archive_rejects_empty_metadata_fields(
    tmp_path: Path,
) -> None:
    zip_path = tmp_path / "plugin.zip"
    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr(
            "demo-plugin/metadata.yaml",
            "\n".join(
                [
                    "name: demo_plugin",
                    "desc: Demo plugin",
                    "version: ''",
                    "author: AstrBot Team",
                ]
            ),
        )
        archive.writestr("demo-plugin/main.py", "VALUE = 1\n")

    with pytest.raises(ValueError, match="version.*非空字符串"):
        PluginUpdator.validate_plugin_archive(str(zip_path))


@pytest.mark.asyncio
async def test_plugin_update_validates_archive_before_removing_existing_plugin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    updater = PluginUpdator.__new__(PluginUpdator)
    updater.plugin_store_path = str(tmp_path)
    plugin_dir = tmp_path / "demo_plugin"
    plugin_dir.mkdir()
    marker_path = plugin_dir / "main.py"
    marker_path.write_text("VALUE = 'old'\n", encoding="utf-8")
    plugin = SimpleNamespace(
        name="demo_plugin",
        repo="https://github.com/Owner/demo-plugin",
        root_dir_name="demo_plugin",
    )

    async def fake_download_from_repo_url(
        plugin_path: str,
        repo_url: str,
        proxy: str = "",
    ) -> None:
        del repo_url, proxy
        with zipfile.ZipFile(plugin_path + ".zip", "w") as archive:
            archive.writestr("demo-plugin/main.py", "VALUE = 'new'\n")

    monkeypatch.setattr(
        updater,
        "download_from_repo_url",
        fake_download_from_repo_url,
    )

    with pytest.raises(ValueError, match="未找到 metadata.yaml"):
        await updater.update(plugin)

    assert marker_path.read_text(encoding="utf-8") == "VALUE = 'old'\n"


@pytest.mark.asyncio
async def test_fetch_release_info_uses_outbound_json_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    async def fake_fetch_json(url, policy, **kwargs):
        del policy, kwargs
        assert url == "https://api.soulter.top/releases"
        return [
            {
                "name": "AstrBot v4.23.2",
                "published_at": "2026-04-16T00:00:00Z",
                "body": "fix updater socks proxy support",
                "tag_name": "v4.23.2",
                "zipball_url": "https://example.com/astrbot.zip",
            }
        ]

    monkeypatch.setattr(zip_updator_module, "fetch_json", fake_fetch_json)
    release_info = await RepoZipUpdator().fetch_release_info(
        "https://api.soulter.top/releases"
    )
    assert release_info[0]["tag_name"] == "v4.23.2"


@pytest.mark.asyncio
async def test_download_from_repo_url_uses_outbound_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    async def fail_fetch_json(url, policy, **kwargs):
        del url, policy, kwargs
        raise AssertionError("unspecified branch should use GitHub HEAD")

    async def fake_download_to_path(url, path, policy, **kwargs):
        del policy, kwargs
        assert url.endswith("/archive/HEAD.zip")
        Path(path).write_bytes(b"zip-data")

    monkeypatch.setattr(zip_updator_module, "fetch_json", fail_fetch_json)
    monkeypatch.setattr(zip_updator_module, "download_to_path", fake_download_to_path)
    target_path = tmp_path / "AstrBot"
    await RepoZipUpdator().download_from_repo_url(
        str(target_path),
        "https://github.com/AstrBotDevs/AstrBot",
    )
    assert (tmp_path / "AstrBot.zip").read_bytes() == b"zip-data"


@pytest.mark.asyncio
async def test_download_from_repo_url_uses_explicit_branch_without_default_branch_lookup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    updator = RepoZipUpdator()
    calls: list[str] = []

    async def fail_fetch_github_default_branch(author: str, repo: str):  # noqa: ARG001
        raise AssertionError("explicit branch should not fetch GitHub default branch")

    async def fake_download_file(url: str, path: str, **kwargs):
        calls.append(url)
        Path(path).write_bytes(b"zip-data")

    monkeypatch.setattr(
        updator,
        "fetch_github_default_branch",
        fail_fetch_github_default_branch,
    )
    monkeypatch.setattr(updator, "_download_file", fake_download_file)
    monkeypatch.setattr(
        "astrbot.core.zip_updator.validate_github_mirror_origin",
        lambda mirror, **kwargs: SimpleNamespace(
            url=mirror.rstrip("/"),
            hostname="proxy.example",
        ),
    )
    monkeypatch.setattr(
        "astrbot.core.zip_updator.compose_github_mirror_url",
        lambda mirror, github_url, **kwargs: f"{mirror.rstrip('/')}/{github_url}",
    )
    monkeypatch.setattr(
        "astrbot.core.zip_updator.policy_for_github_mirror_download",
        lambda host: PLUGIN_REPOSITORY,
    )

    await updator.download_from_repo_url(
        str(tmp_path / "AstrBot"),
        "https://github.com/AstrBotDevs/AstrBot/tree/dev",
        proxy="https://proxy.example/",
    )

    assert calls == [
        "https://proxy.example/https://github.com/AstrBotDevs/AstrBot/archive/refs/heads/dev.zip"
    ]


def test_repo_zip_updator_keeps_verify_setting() -> None:
    assert (
        RepoZipUpdator(verify="/tmp/custom-ca.pem").httpx_verify == "/tmp/custom-ca.pem"
    )


@pytest.mark.asyncio
async def test_fetch_release_info_logs_status_code_and_truncated_body_on_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    url = "https://api.soulter.top/releases"
    log_messages: list[str] = []

    async def fake_fetch_json(*args, **kwargs):
        del args, kwargs
        raise zip_updator_module.OutboundRequestError("Download failed with HTTP 502")

    monkeypatch.setattr(zip_updator_module, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(
        zip_updator_module.logger,
        "error",
        lambda *args, **kwargs: log_messages.append(str(args)),
    )

    with pytest.raises(Exception, match="解析版本信息失败"):
        await RepoZipUpdator().fetch_release_info(url)

    assert log_messages


@pytest.mark.asyncio
async def test_fetch_release_info_reports_timeout_clearly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    url = "https://api.soulter.top/releases"
    log_messages: list[str] = []

    async def fake_fetch_json(*args, **kwargs):
        del args, kwargs
        raise zip_updator_module.OutboundRequestError("timeout")

    monkeypatch.setattr(zip_updator_module, "fetch_json", fake_fetch_json)
    monkeypatch.setattr(
        zip_updator_module.logger,
        "error",
        lambda *args, **kwargs: log_messages.append(str(args)),
    )

    with pytest.raises(Exception, match="解析版本信息失败"):
        await RepoZipUpdator().fetch_release_info(url)

    assert log_messages


@pytest.mark.asyncio
async def test_download_file_removes_partial_file_when_stream_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    async def boom(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("stream interrupted")

    monkeypatch.setattr("astrbot.core.zip_updator.download_to_path", boom)

    target_path = tmp_path / "partial.zip"
    target_path.write_bytes(b"partial")

    with pytest.raises(RuntimeError, match="stream interrupted"):
        await RepoZipUpdator()._download_file(
            "https://example.com/archive.zip",
            str(target_path),
        )

    assert not target_path.exists()


@pytest.mark.asyncio
async def test_download_file_logs_url_and_target_path_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    url = "https://example.com/archive.zip"
    target_path = tmp_path / "logged-partial.zip"
    log_messages: list[str] = []

    async def boom(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("stream interrupted")

    monkeypatch.setattr(zip_updator_module, "download_to_path", boom)
    monkeypatch.setattr(
        zip_updator_module.logger,
        "error",
        lambda *args, **kwargs: log_messages.append(
            " ".join(str(item) for item in args)
        ),
    )

    with pytest.raises(RuntimeError, match="stream interrupted"):
        await RepoZipUpdator()._download_file(url, str(target_path))

    assert any("下载文件失败" in message for message in log_messages)
    assert any(str(target_path) in message for message in log_messages)


@pytest.mark.parametrize(
    "archive_root",
    [
        "AstrBotDevs-AstrBot-39386ee/",
        "AstrBotDevs-AstrBot-39386ee",
        "owner-repo-branch/subdir/",
        ".",
    ],
)
def test_repo_unzip_file_normalizes_windows_extended_length_paths(
    monkeypatch: pytest.MonkeyPatch,
    archive_root: str,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    target_dir = r"\\?\C:\Users\admin\AppData\Local\AstrBot\backend\app"
    captured: dict[str, object | None] = {
        "listdir": None,
        "move": None,
        "cleanup": None,
        "removed": None,
    }
    monkeypatch.setattr(zip_updator_module.os.path, "join", ntpath.join)
    monkeypatch.setattr(zip_updator_module.os.path, "normpath", ntpath.normpath)
    monkeypatch.setattr(zip_updator_module.os.path, "commonpath", ntpath.commonpath)
    monkeypatch.setattr(zip_updator_module.os.path, "isdir", lambda path: False)
    monkeypatch.setattr(zip_updator_module.os.path, "exists", lambda path: False)
    monkeypatch.setattr(zip_updator_module.os.path, "islink", lambda path: False)
    monkeypatch.setattr(zip_updator_module.logger, "debug", lambda message: None)
    monkeypatch.setattr(zip_updator_module.logger, "warning", lambda message: None)
    monkeypatch.setattr(
        zip_updator_module.os,
        "listdir",
        lambda path: captured.__setitem__("listdir", path) or [".dockerignore"],
    )
    monkeypatch.setattr(
        zip_updator_module.shutil,
        "move",
        lambda src, dst: captured.__setitem__("move", (src, dst)),
    )
    monkeypatch.setattr(
        zip_updator_module.shutil,
        "rmtree",
        lambda path, onerror=None: captured.__setitem__("cleanup", path),
    )
    monkeypatch.setattr(
        zip_updator_module.os,
        "remove",
        lambda path: captured.__setitem__("removed", path),
    )

    updater = RepoZipUpdator()
    update_dir = updater._resolve_archive_root_dir(
        _build_fake_archive_entries(archive_root)
    )
    updater._finalize_extracted_archive("temp.zip", target_dir, update_dir)

    _assert_unzip_file_windows_path_normalization(
        captured, target_dir=target_dir, archive_root=archive_root
    )


@pytest.mark.parametrize(
    "archive_root",
    [
        "AstrBotDevs-demo-39386ee/",
        "AstrBotDevs-demo-39386ee",
        "owner-repo-branch/subdir/",
        ".",
    ],
)
def test_plugin_unzip_file_normalizes_windows_extended_length_paths(
    monkeypatch: pytest.MonkeyPatch,
    archive_root: str,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    target_dir = r"\\?\C:\Users\admin\AppData\Local\AstrBot\data\plugins\demo"
    captured: dict[str, object | None] = {
        "listdir": None,
        "move": None,
        "cleanup": None,
        "removed": None,
    }
    monkeypatch.setattr(zip_updator_module.os.path, "join", ntpath.join)
    monkeypatch.setattr(zip_updator_module.os.path, "normpath", ntpath.normpath)
    monkeypatch.setattr(zip_updator_module.os.path, "commonpath", ntpath.commonpath)
    monkeypatch.setattr(zip_updator_module.os.path, "isdir", lambda path: False)
    monkeypatch.setattr(zip_updator_module.os.path, "exists", lambda path: False)
    monkeypatch.setattr(zip_updator_module.os.path, "islink", lambda path: False)
    monkeypatch.setattr(zip_updator_module.logger, "debug", lambda message: None)
    monkeypatch.setattr(zip_updator_module.logger, "warning", lambda message: None)
    monkeypatch.setattr(
        zip_updator_module.os,
        "listdir",
        lambda path: captured.__setitem__("listdir", path) or [".dockerignore"],
    )
    monkeypatch.setattr(
        zip_updator_module.shutil,
        "move",
        lambda src, dst: captured.__setitem__("move", (src, dst)),
    )
    monkeypatch.setattr(
        zip_updator_module.shutil,
        "rmtree",
        lambda path, onerror=None: captured.__setitem__("cleanup", path),
    )
    monkeypatch.setattr(
        zip_updator_module.os,
        "remove",
        lambda path: captured.__setitem__("removed", path),
    )

    updater = PluginUpdator.__new__(PluginUpdator)
    update_dir = updater._resolve_archive_root_dir(
        _build_fake_archive_entries(archive_root)
    )
    updater._finalize_extracted_archive("temp.zip", target_dir, update_dir)

    _assert_unzip_file_windows_path_normalization(
        captured, target_dir=target_dir, archive_root=archive_root
    )


@pytest.mark.parametrize(
    ("archive_root", "expected_error"),
    [
        ("../escape/", "path escapes root directory"),
        ("C:/escape", "path escapes root directory"),
    ],
)
def test_repo_unzip_file_rejects_archive_roots_outside_target_dir(
    monkeypatch: pytest.MonkeyPatch,
    archive_root: str,
    expected_error: str,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    monkeypatch.setattr(
        zip_updator_module.os, "makedirs", lambda path, exist_ok=True: None
    )
    monkeypatch.setattr(zip_updator_module, "ensure_dir", lambda path: None)
    monkeypatch.setattr(zip_updator_module.os.path, "join", ntpath.join)
    monkeypatch.setattr(zip_updator_module.os.path, "normpath", ntpath.normpath)
    monkeypatch.setattr(zip_updator_module.os.path, "commonpath", ntpath.commonpath)
    monkeypatch.setattr(
        zip_updator_module.zipfile,
        "ZipFile",
        lambda path, mode: _FakeZipArchive(_build_fake_archive_entries(archive_root)),
    )

    with pytest.raises(ValueError, match=expected_error):
        RepoZipUpdator().unzip_file("temp.zip", r"\\?\C:\Users\admin\target")


def test_repo_unzip_file_handles_archives_without_explicit_root_dir_entry(
    tmp_path: Path,
) -> None:
    zip_path = tmp_path / "temp.zip"
    target_dir = tmp_path / "app"
    (target_dir / "src").mkdir(parents=True)
    (target_dir / "src" / "obsolete.py").write_text("OLD = True\n", encoding="utf-8")
    (target_dir / "data").mkdir()
    (target_dir / "data" / "user.db").write_text("user", encoding="utf-8")

    with zipfile.ZipFile(zip_path, "w") as archive:
        archive.writestr("repo-root/README.md", "# Updated\n")
        archive.writestr("repo-root/src/app.py", "VERSION = 2\n")

    RepoZipUpdator().unzip_file(str(zip_path), str(target_dir))

    assert (target_dir / "README.md").read_text(encoding="utf-8") == "# Updated\n"
    assert (target_dir / "src" / "app.py").read_text(
        encoding="utf-8"
    ) == "VERSION = 2\n"
    assert not (target_dir / "src" / "obsolete.py").exists()
    assert (target_dir / "data" / "user.db").read_text(encoding="utf-8") == "user"
    assert not zip_path.exists()
    assert not list(target_dir.glob(".ab-*"))


@pytest.mark.asyncio
async def test_check_update_returns_none_when_no_releases_are_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_fetch_release_info(url: str):
        del url
        return []

    updator = RepoZipUpdator()
    monkeypatch.setattr(updator, "fetch_release_info", fake_fetch_release_info)
    assert (
        await updator.check_update(
            "https://api.github.com/repos/Xero-Team/AstrBot/releases",
            "v4.27.4",
        )
        is None
    )


@pytest.mark.asyncio
async def test_fetch_release_info_rejects_non_list_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    async def fake_fetch_json(url, policy, **kwargs):
        del url, policy, kwargs
        return {"message": "Not Found"}

    monkeypatch.setattr(zip_updator_module, "fetch_json", fake_fetch_json)
    with pytest.raises(Exception, match="解析版本信息失败"):
        await RepoZipUpdator().fetch_release_info(
            "https://api.github.com/repos/Xero-Team/AstrBot/releases"
        )


@pytest.mark.asyncio
async def test_fetch_release_info_rejects_non_object_array_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import astrbot.core.zip_updator as zip_updator_module

    async def fake_fetch_json(url, policy, **kwargs):
        del url, policy, kwargs
        return ["v1"]

    monkeypatch.setattr(zip_updator_module, "fetch_json", fake_fetch_json)
    with pytest.raises(Exception, match="解析版本信息失败"):
        await RepoZipUpdator().fetch_release_info(
            "https://api.github.com/repos/Xero-Team/AstrBot/releases"
        )
