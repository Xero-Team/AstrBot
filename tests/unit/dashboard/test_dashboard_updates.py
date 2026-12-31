from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from astrbot.dashboard.services.skills_service import (
    SKILL_BATCH_MAX_FILES,
    SKILL_UPLOAD_MAX_BYTES,
)
from tests.unit.dashboard.dashboard_lifecycle_support import *  # noqa: F403


@pytest.mark.asyncio
async def test_restart_core_rejects_desktop_managed_backend(
    app: DashboardTestClient,
    authenticated_header: dict,
    core_lifecycle_td: AstrBotCoreLifecycle,
    monkeypatch,
):
    test_client = DashboardTestClient(app)
    restart_called = False

    async def mock_restart():
        nonlocal restart_called
        restart_called = True

    monkeypatch.setenv("ASTRBOT_DESKTOP_MANAGED", "1")
    monkeypatch.setattr(core_lifecycle_td, "restart", mock_restart)

    response = await test_client.post(
        "/api/v1/system/restart",
        headers=await _high_risk_headers(
            test_client,
            authenticated_header,
            core_lifecycle_td,
            action="system.restart",
            resource_id="restart",
        ),
    )

    assert response.status_code == 400
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == DESKTOP_MANAGED_RESTART_MESSAGE
    assert restart_called is False


@pytest.mark.asyncio
async def test_install_pip_package_returns_generic_error_message(
    app: FastAPI,
    authenticated_header: dict,
    core_lifecycle_td: AstrBotCoreLifecycle,
    monkeypatch,
):
    test_client = DashboardTestClient(app)

    async def mock_pip_install(*args, **kwargs):
        del args, kwargs
        raise PipInstallError("install failed", code=2)

    app.state.services.pip_install.pip_install = mock_pip_install

    response = await test_client.post(
        "/api/v1/pip/install",
        headers=await _high_risk_headers(
            test_client,
            authenticated_header,
            core_lifecycle_td,
            action="system.pip_install",
            resource_id="pip-install",
        ),
        json={"package": "demo-package"},
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == "An internal error has occurred."


@pytest.mark.asyncio
async def test_batch_upload_skills_returns_error_when_all_files_invalid(
    app: FastAPI,
    authenticated_header: dict,
):
    test_client = DashboardTestClient(app)

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=authenticated_header,
        files={
            "files": FileStorage(
                stream=io.BytesIO(b"not-a-zip"),
                filename="invalid.txt",
                content_type="text/plain",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == "Upload failed for all 1 file(s)."


@pytest.mark.asyncio
async def test_batch_upload_skills_rejects_batches_over_file_limit(
    app: FastAPI,
    authenticated_header: dict,
):
    test_client = DashboardTestClient(app)
    boundary = "----AstrBotBatchLimitBoundary"
    body = (
        b"".join(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="files"; filename="skill_{index}.zip"\r\n'
                "Content-Type: application/zip\r\n\r\n"
            ).encode()
            + b"fake-zip\r\n"
            for index in range(SKILL_BATCH_MAX_FILES + 1)
        )
        + f"--{boundary}--\r\n".encode()
    )
    headers = dict(authenticated_header)
    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=headers,
        data=body,
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert data["message"] == (
        f"At most {SKILL_BATCH_MAX_FILES} skill archives can be uploaded in one batch"
    )


@pytest.mark.asyncio
async def test_batch_upload_skills_accepts_zip_files(
    app: FastAPI,
    authenticated_header: dict,
    core_lifecycle_td: AstrBotCoreLifecycle,
    monkeypatch,
):
    def _fake_install_skill_from_zip(
        self,
        zip_path: str,
        *,
        overwrite: bool = True,
        skill_name_hint: str | None = None,
    ):
        _ = self, overwrite
        assert zip_path.endswith(".zip")
        assert skill_name_hint == "demo_skill"
        return "demo_skill"

    monkeypatch.setattr(
        "astrbot.dashboard.services.skills_service.SkillManager.install_skill_from_zip",
        _fake_install_skill_from_zip,
    )

    test_client = DashboardTestClient(app)

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=authenticated_header,
        files={
            "files": FileStorage(
                stream=io.BytesIO(b"fake-zip"),
                filename="demo_skill.zip",
                content_type="application/zip",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["message"] == "All 1 skill(s) uploaded successfully."
    assert data["data"]["total"] == 1
    assert data["data"]["succeeded"] == [
        {"filename": "demo_skill.zip", "name": "demo_skill"}
    ]
    assert data["data"]["failed"] == []


@pytest.mark.asyncio
async def test_upload_skill_rejects_archive_over_limit(
    app: FastAPI,
    authenticated_header: dict,
    core_lifecycle_td: AstrBotCoreLifecycle,
    monkeypatch,
    tmp_path,
):
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(
        "astrbot.dashboard.services.skills_service.get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    test_client = DashboardTestClient(app)

    response = await test_client.post(
        "/api/v1/skills",
        headers=authenticated_header,
        files={
            "file": FileStorage(
                stream=io.BytesIO(b"a" * (SKILL_UPLOAD_MAX_BYTES + 1)),
                filename="too_large.zip",
                content_type="application/zip",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "error"
    assert "512 KiB" in data["message"]


@pytest.mark.asyncio
async def test_batch_upload_skills_accepts_valid_skill_archive(
    app: FastAPI,
    authenticated_header: dict,
    core_lifecycle_td: AstrBotCoreLifecycle,
    monkeypatch,
    tmp_path,
):
    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    temp_dir = tmp_path / "temp"
    data_dir.mkdir()
    skills_dir.mkdir()
    temp_dir.mkdir()

    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_data_path",
        lambda: str(data_dir),
    )
    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_skills_path",
        lambda: str(skills_dir),
    )
    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.skills_service.get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    test_skill_manager = SkillManager(
        skills_root=str(skills_dir),
        plugins_root=str(tmp_path / "plugins"),
    )
    monkeypatch.setattr(
        app.state.services.skills,
        "skill_manager",
        test_skill_manager,
    )

    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "demo_skill/SKILL.md",
            "---\nname: demo-skill\ndescription: Demo skill\n---\n",
        )
        zf.writestr("demo_skill/notes.txt", "hello")
        zf.writestr("__MACOSX/demo_skill/._SKILL.md", "")
        zf.writestr("__MACOSX/._demo_skill", "")
    archive.seek(0)

    test_client = DashboardTestClient(app)

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=authenticated_header,
        files={
            "files": FileStorage(
                stream=archive,
                filename="demo_skill.zip",
                content_type="application/zip",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["data"]["succeeded"] == [
        {"filename": "demo_skill.zip", "name": "demo_skill"}
    ]
    assert data["data"]["failed"] == []
    assert (skills_dir / "demo_skill" / "SKILL.md").exists()


@pytest.mark.asyncio
async def test_batch_upload_skills_partial_success(
    app: FastAPI,
    authenticated_header: dict,
    core_lifecycle_td: AstrBotCoreLifecycle,
    monkeypatch,
):
    def _fake_install_skill_from_zip(
        self,
        zip_path: str,
        *,
        overwrite: bool = True,
        skill_name_hint: str | None = None,
    ):
        _ = self, overwrite
        assert skill_name_hint in {"ok_skill", "bad_skill"}
        if "ok_skill" in zip_path:
            return "ok_skill"
        raise RuntimeError("install failed")

    monkeypatch.setattr(
        "astrbot.dashboard.services.skills_service.SkillManager.install_skill_from_zip",
        _fake_install_skill_from_zip,
    )

    test_client = DashboardTestClient(app)

    boundary = "----AstrBotBatchBoundary"
    body = (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="ok_skill.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode()
        + b"fake-zip-1\r\n"
        + (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="files"; filename="bad_skill.zip"\r\n'
            "Content-Type: application/zip\r\n\r\n"
        ).encode()
        + b"fake-zip-2\r\n"
        + f"--{boundary}--\r\n".encode()
    )
    headers = dict(authenticated_header)
    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"

    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=headers,
        data=body,
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert data["status"] == "ok"
    assert data["message"] == "Partial success: 1/2 skill(s) uploaded."
    assert data["data"]["total"] == 2
    assert data["data"]["succeeded"] == [
        {"filename": "ok_skill.zip", "name": "ok_skill"}
    ]
    assert data["data"]["failed"] == [
        {"filename": "bad_skill.zip", "error": "Skill upload failed"}
    ]


@pytest.mark.asyncio
async def test_batch_upload_skills_does_not_retry_internal_type_error(
    app: FastAPI,
    authenticated_header: dict,
    monkeypatch,
):
    calls = 0

    def _fake_install_skill_from_zip(
        self,
        zip_path: str,
        *,
        overwrite: bool = True,
        skill_name_hint: str | None = None,
    ):
        nonlocal calls
        _ = self, zip_path, overwrite, skill_name_hint
        calls += 1
        raise TypeError("internal archive parsing failure")

    monkeypatch.setattr(
        "astrbot.dashboard.services.skills_service.SkillManager.install_skill_from_zip",
        _fake_install_skill_from_zip,
    )

    test_client = DashboardTestClient(app)
    response = await test_client.post(
        "/api/v1/skills/batch",
        headers=authenticated_header,
        files={
            "files": FileStorage(
                stream=io.BytesIO(b"fake-zip"),
                filename="demo_skill.zip",
                content_type="application/zip",
            ),
        },
    )

    assert response.status_code == 200
    data = await response.get_json()
    assert calls == 1
    assert data["data"]["failed"] == [
        {"filename": "demo_skill.zip", "error": "Skill upload failed"}
    ]


@pytest.mark.asyncio
async def test_skill_archive_download_removes_temp_archive(
    app: FastAPI,
    authenticated_header: dict,
    monkeypatch,
    tmp_path,
):
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "demo_skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill\n---\n",
        encoding="utf-8",
    )
    (skill_dir / "notes.txt").write_text("notes", encoding="utf-8")
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(
        "astrbot.dashboard.services.skills_service.get_astrbot_temp_path",
        lambda: str(temp_dir),
    )
    monkeypatch.setattr(
        app.state.services.skills,
        "skill_manager",
        SkillManager(
            skills_root=str(skills_root),
            plugins_root=str(tmp_path / "plugins"),
        ),
    )
    test_client = DashboardTestClient(app)

    response = await test_client.get(
        "/api/v1/skills/demo_skill/archive",
        headers=authenticated_header,
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert sorted(archive.namelist()) == [
            "demo_skill/SKILL.md",
            "demo_skill/notes.txt",
        ]
        assert archive.read("demo_skill/notes.txt") == b"notes"
    exports_dir = temp_dir / "skill_exports"
    assert exports_dir.is_dir()
    assert list(exports_dir.glob("*.zip")) == []


@pytest.mark.asyncio
async def test_skill_file_browser_and_editor_security(
    app: FastAPI,
    authenticated_header: dict,
    core_lifecycle_td: AstrBotCoreLifecycle,
    monkeypatch,
    tmp_path,
    require_symlink,
):
    skills_root = tmp_path / "skills"
    skill_dir = skills_root / "demo_skill"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\ndescription: Demo skill\n---\n# Demo\n",
        encoding="utf-8",
    )
    (skill_dir / "notes.txt").write_text("notes", encoding="utf-8")
    (skill_dir / "large.md").write_text("x" * (512 * 1024 + 1), encoding="utf-8")
    (skill_dir / "binary.md").write_bytes(b"\xff\xfe\x00")
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("outside", encoding="utf-8")
    if hasattr(os, "symlink"):
        os.symlink(outside_file, skill_dir / "outside-link.txt")

    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_skills_path",
        lambda: str(skills_root),
    )
    test_skill_manager = SkillManager(
        skills_root=str(skills_root),
        plugins_root=str(tmp_path / "plugins"),
    )
    monkeypatch.setattr(
        app.state.services.skills,
        "skill_manager",
        test_skill_manager,
    )

    test_client = DashboardTestClient(app)

    list_response = await test_client.get(
        "/api/v1/skills/demo_skill/files",
        headers=authenticated_header,
    )
    list_data = await list_response.get_json()
    assert list_data["status"] == "ok"
    listed_paths = {item["path"] for item in list_data["data"]["entries"]}
    assert "SKILL.md" in listed_paths
    assert "outside-link.txt" not in listed_paths

    read_response = await test_client.get(
        "/api/v1/skills/demo_skill/files/SKILL.md",
        headers=authenticated_header,
    )
    read_data = await read_response.get_json()
    assert read_data["status"] == "ok"
    assert "# Demo" in read_data["data"]["content"]

    update_response = await test_client.put(
        "/api/v1/skills/demo_skill/files/SKILL.md",
        content="# Updated\n",
        headers={**authenticated_header, "Content-Type": "text/plain; charset=utf-8"},
    )
    update_data = await update_response.get_json()
    assert update_data["status"] == "ok"
    assert skill_md.read_text(encoding="utf-8") == "# Updated\n"

    traversal_response = await test_client.get(
        "/api/v1/skills/demo_skill/files/..%2Foutside.txt",
        headers=authenticated_header,
    )
    traversal_data = await traversal_response.get_json()
    assert traversal_data["status"] == "error"

    symlink_response = await test_client.get(
        "/api/v1/skills/demo_skill/files/outside-link.txt",
        headers=authenticated_header,
    )
    symlink_data = await symlink_response.get_json()
    assert symlink_data["status"] == "error"

    large_response = await test_client.get(
        "/api/v1/skills/demo_skill/files/large.md",
        headers=authenticated_header,
    )
    large_data = await large_response.get_json()
    assert large_data["status"] == "error"
    assert large_data["message"] == "File is too large"

    binary_response = await test_client.get(
        "/api/v1/skills/demo_skill/files/binary.md",
        headers=authenticated_header,
    )
    binary_data = await binary_response.get_json()
    assert binary_data["status"] == "error"
    assert binary_data["message"] == "File is not valid UTF-8 text"


@pytest.mark.asyncio
async def test_skill_upload_closes_file_when_authorization_fails(monkeypatch):
    from astrbot.dashboard.api import skills as skills_api

    upload = SimpleNamespace(close=AsyncMock())

    async def deny(*_args, **_kwargs):
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(skills_api, "_authorize_skill_collection", deny)

    with pytest.raises(HTTPException):
        await skills_api.upload_skill(
            request=SimpleNamespace(),
            file=upload,
            auth=SimpleNamespace(),
            service=SimpleNamespace(),
        )

    upload.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_skill_batch_upload_closes_files_when_authorization_fails(monkeypatch):
    from astrbot.dashboard.api import skills as skills_api

    uploads = [SimpleNamespace(close=AsyncMock()), SimpleNamespace(close=AsyncMock())]

    async def deny(*_args, **_kwargs):
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(skills_api, "_authorize_skill_collection", deny)

    with pytest.raises(HTTPException):
        await skills_api.upload_skills_batch(
            request=SimpleNamespace(),
            files=uploads,
            auth=SimpleNamespace(),
            service=SimpleNamespace(),
        )

    for upload in uploads:
        upload.close.assert_awaited_once()
