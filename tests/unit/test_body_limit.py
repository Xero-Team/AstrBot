from astrbot.dashboard.server import (
    _check_body_limit,
    _resolve_max_content_length,
)
from astrbot.dashboard.services.appearance_service import MAX_WALLPAPER_BYTES
from astrbot.dashboard.services.backup_service import (
    CHUNK_SIZE,
    MAX_DIRECT_UPLOAD_BYTES,
)
from astrbot.dashboard.services.chat_service import (
    MAX_TRANSCRIPTION_BYTES,
    MAX_UPLOAD_FILE_SIZE_BYTES,
)
from astrbot.dashboard.services.data_file_service import (
    DATA_TEXT_MAX_BYTES,
    DATA_UPLOAD_REQUEST_MAX_BYTES,
)
from astrbot.dashboard.services.skills_service import (
    SKILL_BATCH_MAX_BYTES,
    SKILL_FILE_MAX_BYTES,
    SKILL_UPLOAD_MAX_BYTES,
)

DEFAULT_LIMIT = 128 * 1024 * 1024
MULTIPART = "multipart/form-data; boundary=----test"


class TestResolveMaxContentLength:
    def test_defaults_to_512_mb(self):
        assert _resolve_max_content_length({}) == 512 * 1024 * 1024
        assert _resolve_max_content_length({"dashboard": {}}) == 512 * 1024 * 1024

    def test_reads_configured_value(self):
        config = {"dashboard": {"max_content_length_mb": 256}}
        assert _resolve_max_content_length(config) == 256 * 1024 * 1024

    def test_invalid_values_fall_back_to_default(self):
        for value in (True, 0, -1, "256", None, 1.5):
            config = {"dashboard": {"max_content_length_mb": value}}
            assert _resolve_max_content_length(config) == 512 * 1024 * 1024


class TestCheckBodyLimit:
    def test_non_api_paths_pass(self):
        assert (
            _check_body_limit("/assets/index.js", None, "", default_limit=DEFAULT_LIMIT)
            is None
        )

    def test_multipart_without_content_length_is_rejected(self):
        result = _check_body_limit(
            "/api/v1/files", None, MULTIPART, default_limit=DEFAULT_LIMIT
        )
        assert result is not None
        assert result[0] == 411

    def test_leading_space_content_type_still_rejected(self):
        result = _check_body_limit(
            "/api/v1/files",
            None,
            " multipart/form-data; boundary=----test",
            default_limit=DEFAULT_LIMIT,
        )
        assert result is not None
        assert result[0] == 411

    def test_get_with_junk_multipart_content_type_passes(self):
        assert (
            _check_body_limit(
                "/api/v1/logs/live",
                None,
                MULTIPART,
                method="GET",
                default_limit=DEFAULT_LIMIT,
            )
            is None
        )

    def test_json_without_content_length_is_rejected(self):
        result = _check_body_limit(
            "/api/v1/chat", None, "application/json", default_limit=DEFAULT_LIMIT
        )
        assert result is not None
        assert result[0] == 411

    def test_over_default_limit_rejected(self):
        result = _check_body_limit(
            "/api/v1/config",
            DEFAULT_LIMIT + 1,
            "application/json",
            default_limit=DEFAULT_LIMIT,
        )
        assert result is not None
        assert result[0] == 413
        assert "128 MB" in result[1]
        assert "bytes" not in result[1]

    def test_exact_limit_file_passes_with_multipart_slack(self):
        assert (
            _check_body_limit(
                "/api/v1/files",
                MAX_UPLOAD_FILE_SIZE_BYTES,
                MULTIPART,
                default_limit=DEFAULT_LIMIT,
            )
            is None
        )
        result = _check_body_limit(
            "/api/v1/files",
            MAX_UPLOAD_FILE_SIZE_BYTES + 2 * 1024 * 1024,
            MULTIPART,
            default_limit=DEFAULT_LIMIT,
        )
        assert result is not None
        assert result[0] == 413

    def test_chunk_route_uses_chunk_limit(self):
        assert (
            _check_body_limit(
                "/api/v1/files/upload/chunk",
                CHUNK_SIZE * 2,
                MULTIPART,
                default_limit=DEFAULT_LIMIT,
            )
            is None
        )
        result = _check_body_limit(
            "/api/v1/files/upload/chunk",
            CHUNK_SIZE * 2 + 1,
            MULTIPART,
            default_limit=DEFAULT_LIMIT,
        )
        assert result is not None
        assert result[0] == 413

    def test_direct_backup_upload_keeps_fixed_limit(self):
        limit = MAX_DIRECT_UPLOAD_BYTES + 1024 * 1024
        assert (
            _check_body_limit(
                "/api/v1/backups/upload",
                limit,
                MULTIPART,
                default_limit=512 * 1024 * 1024,
            )
            is None
        )
        result = _check_body_limit(
            "/api/v1/backups/upload",
            limit + 1,
            MULTIPART,
            default_limit=512 * 1024 * 1024,
        )
        assert result is not None
        assert result[0] == 413
        assert "129 MB" in result[1]
        assert "512 MB" not in result[1]

    def test_backup_upload_control_routes_use_default_limit(self):
        assert (
            _check_body_limit(
                "/api/v1/backups/upload/init",
                DEFAULT_LIMIT,
                "application/json",
                default_limit=DEFAULT_LIMIT,
            )
            is None
        )
        result = _check_body_limit(
            "/api/v1/backups/upload/init",
            DEFAULT_LIMIT + 1,
            "application/json",
            default_limit=DEFAULT_LIMIT,
        )
        assert result is not None
        assert result[0] == 413
        assert "128 MB" in result[1]

    def test_fixed_upload_routes_keep_their_service_limits(self):
        default_limit = 512 * 1024 * 1024
        cases = [
            (
                "/api/v1/appearance/wallpapers",
                MAX_WALLPAPER_BYTES + 1024 * 1024,
            ),
            (
                "/api/v1/chat/transcriptions",
                MAX_TRANSCRIPTION_BYTES + 1024 * 1024,
            ),
            ("/api/v1/data-files/upload", DATA_UPLOAD_REQUEST_MAX_BYTES),
            (
                "/api/v1/file",
                MAX_UPLOAD_FILE_SIZE_BYTES + 1024 * 1024,
            ),
            ("/api/v1/skills", SKILL_UPLOAD_MAX_BYTES + 1024 * 1024),
            (
                "/api/v1/skills/batch",
                SKILL_BATCH_MAX_BYTES + 1024 * 1024,
            ),
        ]
        for path, limit in cases:
            assert (
                _check_body_limit(path, limit, MULTIPART, default_limit=default_limit)
                is None
            ), path
            result = _check_body_limit(
                path, limit + 1, MULTIPART, default_limit=default_limit
            )
            assert result is not None, path
            assert result[0] == 413, path

    def test_skill_file_edits_use_file_edit_limit(self):
        default_limit = 512 * 1024 * 1024
        limit = SKILL_FILE_MAX_BYTES * 6 + 1024 * 1024
        path = "/api/v1/skills/demo/files/SKILL.md"
        assert (
            _check_body_limit(
                path,
                limit,
                "text/plain",
                method="PUT",
                default_limit=default_limit,
            )
            is None
        )
        result = _check_body_limit(
            path,
            limit + 1,
            "text/plain",
            method="PUT",
            default_limit=default_limit,
        )
        assert result is not None
        assert result[0] == 413

    def test_skill_object_routes_use_default_limit(self):
        default_limit = 512 * 1024 * 1024
        assert (
            _check_body_limit(
                "/api/v1/skills/demo",
                SKILL_UPLOAD_MAX_BYTES + 2 * 1024 * 1024,
                "application/json",
                method="PATCH",
                default_limit=default_limit,
            )
            is None
        )


def test_small_text_edit_routes_bound_buffering_before_json_limits():
    default_limit = 512 * 1024 * 1024
    json_text_limit = DATA_TEXT_MAX_BYTES * 6 + 1024 * 1024
    cases = [
        ("/api/v1/data-files/content/notes/a.txt", json_text_limit),
        ("/api/v1/data-files/entries", json_text_limit),
    ]
    for path, limit in cases:
        assert (
            _check_body_limit(
                path, limit, "application/json", default_limit=default_limit
            )
            is None
        ), path
        result = _check_body_limit(
            path, limit + 1, "application/json", default_limit=default_limit
        )
        assert result is not None, path
        assert result[0] == 413, path
