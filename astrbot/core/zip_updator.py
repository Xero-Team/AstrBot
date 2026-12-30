import asyncio
import inspect
import os
import re
import shutil
import zipfile
from contextlib import ExitStack
from pathlib import Path

from astrbot import logger
from astrbot.core.utils.archive import (
    DEFAULT_MAX_ENTRIES,
    is_macos_metadata,
    normalize_zip_entry,
    path_lock,
    replace_dir_with_rollback,
    safe_extract_zip,
    staging_dir,
)
from astrbot.core.utils.io import ensure_dir, on_error
from astrbot.core.utils.outbound_http import (
    JSON_FETCH,
    PLUGIN_DOWNLOAD_URL,
    PLUGIN_REPOSITORY,
    OutboundRequestError,
    compose_github_mirror_url,
    download_to_path,
    fetch_json,
    policy_for_github_mirror_download,
    redact_outbound_url,
    validate_github_mirror_origin,
)
from astrbot.utils.version_comparator import VersionComparator


def _log_token(value: object) -> str:
    return str(value).replace("\r", "").replace("\n", "")


class ReleaseInfo:
    version: str
    published_at: str
    body: str

    def __init__(
        self,
        version: str = "",
        published_at: str = "",
        body: str = "",
    ) -> None:
        self.version = version
        self.published_at = published_at
        self.body = body

    def __str__(self) -> str:
        return f"\n{self.body}\n\n版本: {self.version} | 发布于: {self.published_at}"


class RepoZipUpdator:
    def __init__(self, repo_mirror: str = "", verify: str | bool | None = None) -> None:
        self.repo_mirror = repo_mirror
        self.rm_on_error = on_error
        self.httpx_verify = verify

    @staticmethod
    def _truncate_response_body(body: str, max_len: int = 1000) -> str:
        if len(body) <= max_len:
            return body
        return body[:max_len] + "...[truncated]"

    async def fetch_github_default_branch(self, author: str, repo: str) -> str | None:
        """Fetch the default branch for a GitHub repository.

        Args:
            author: GitHub repository owner.
            repo: GitHub repository name.

        Returns:
            The default branch name, or None if it cannot be resolved.
        """
        url = f"https://api.github.com/repos/{author}/{repo}"
        try:
            repo_info = await fetch_json(url, JSON_FETCH)
        except Exception as exc:
            logger.debug(
                "获取 GitHub 默认分支失败 %s/%s: %s",
                _log_token(author),
                _log_token(repo),
                _log_token(redact_outbound_url(str(exc))),
            )
            return None

        default_branch = str(repo_info.get("default_branch") or "").strip()
        return default_branch or None

    async def resolve_github_source_branch(
        self,
        repo_url: str,
    ) -> tuple[str, str, str]:
        """Resolve the GitHub branch used for repository source downloads.

        Args:
            repo_url: GitHub repository URL, optionally with a tree branch.

        Returns:
            Repository owner, name, and resolved source branch.

        Raises:
            ValueError: If the repository URL is invalid.
        """
        author, repo, branch = self.parse_github_url(repo_url)
        if branch:
            return author, repo, branch

        default_branch = await self.fetch_github_default_branch(author, repo)
        if default_branch:
            return author, repo, default_branch

        logger.info(
            "未能获取 %s/%s 的默认分支，将尝试 main 分支",
            _log_token(author),
            _log_token(repo),
        )
        return author, repo, "main"

    async def _download_file(
        self,
        url: str,
        path: str,
        progress_callback=None,
        policy=PLUGIN_DOWNLOAD_URL,
    ) -> None:
        target_path = Path(path)
        ensure_dir(target_path.parent)

        async def _emit_progress(payload: dict) -> None:
            if not progress_callback:
                return
            result = progress_callback(payload)
            if inspect.isawaitable(result):
                await result

        try:
            await download_to_path(
                url,
                target_path,
                policy,
                progress_callback=_emit_progress,
            )
        except (asyncio.CancelledError, Exception) as error:
            if not isinstance(error, asyncio.CancelledError):
                logger.error(
                    "下载文件失败: %s -> %s, 错误: %s",
                    _log_token(redact_outbound_url(url)),
                    _log_token(target_path),
                    _log_token(error),
                )
            try:
                target_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                logger.warning(
                    "Failed to remove partial download: %s -> %s: %s",
                    _log_token(redact_outbound_url(url)),
                    _log_token(target_path),
                    _log_token(cleanup_error),
                )
            raise

    async def fetch_release_info(self, url: str, latest: bool = True) -> list:
        """请求版本信息。
        返回一个列表，每个元素是一个字典，包含版本号、发布时间、更新内容、commit hash等信息。
        """
        try:
            result = await fetch_json(url, JSON_FETCH)
            if not result:
                return []
            if not isinstance(result, list):
                raise OutboundRequestError("The remote response is not a JSON array.")
            ret = []
            for release in result:
                if not isinstance(release, dict):
                    raise OutboundRequestError(
                        "The remote response is not a JSON array of objects."
                    )
                ret.append(
                    {
                        "version": release["name"],
                        "published_at": release["published_at"],
                        "body": release["body"],
                        "tag_name": release["tag_name"],
                        "zipball_url": release["zipball_url"],
                    },
                )
        except OutboundRequestError as e:
            logger.error(
                "请求版本信息失败: %s, 错误: %s",
                redact_outbound_url(url),
                e,
            )
            raise Exception("解析版本信息失败") from e
        except Exception as e:
            logger.error("解析版本信息时发生异常: %s", e)
            raise Exception("解析版本信息失败") from e
        return ret

    def github_api_release_parser(self, releases: list) -> list:
        """解析 GitHub API 返回的 releases 信息。
        返回一个列表，每个元素是一个字典，包含版本号、发布时间、更新内容、commit hash等信息。
        """
        ret = []
        for release in releases:
            ret.append(
                {
                    "version": release["name"],
                    "published_at": release["published_at"],
                    "body": release["body"],
                    "tag_name": release["tag_name"],
                    "zipball_url": release["zipball_url"],
                },
            )
        return ret

    def compare_version(self, v1: str, v2: str) -> int:
        """Semver 版本比较"""
        return VersionComparator.compare_version(v1, v2)

    def select_newer_release(
        self,
        update_data: list,
        current_version: str,
        consider_prerelease: bool = True,
    ) -> ReleaseInfo | None:
        """Return the first newer release, or None when already up to date."""

        if not update_data:
            return None

        sel_release_data = None
        tag_name = None
        if consider_prerelease:
            tag_name = update_data[0]["tag_name"]
            sel_release_data = update_data[0]
        else:
            for data in update_data:
                if re.search(
                    r"[\-_.]?(alpha|beta|rc|dev)[\-_.]?\d*$",
                    data["tag_name"],
                    re.IGNORECASE,
                ):
                    continue
                tag_name = data["tag_name"]
                sel_release_data = data
                break

        if not sel_release_data or not tag_name:
            logger.error("未找到合适的发布版本")
            return None

        if self.compare_version(current_version, tag_name) >= 0:
            return None
        return ReleaseInfo(
            version=tag_name,
            published_at=sel_release_data["published_at"],
            body=f"{tag_name}\n\n{sel_release_data['body']}",
        )

    async def check_update(
        self,
        url: str,
        current_version: str,
        consider_prerelease: bool = True,
    ) -> ReleaseInfo | None:
        update_data = await self.fetch_release_info(url)
        return self.select_newer_release(
            update_data,
            current_version,
            consider_prerelease,
        )

    async def download_from_repo_url(
        self, target_path: str, repo_url: str, proxy=""
    ) -> None:
        author, repo, branch = self.parse_github_url(repo_url)

        logger.info("正在下载更新 %s ...", _log_token(repo))
        if branch:
            release_url = (
                f"https://github.com/{author}/{repo}/archive/refs/heads/{branch}.zip"
            )
            logger.info(
                "正在从分支 %s 下载 %s/%s",
                _log_token(branch),
                _log_token(author),
                _log_token(repo),
            )
        else:
            release_url = f"https://github.com/{author}/{repo}/archive/HEAD.zip"
            logger.info(
                "正在从默认引用 HEAD 下载 %s/%s",
                _log_token(author),
                _log_token(repo),
            )

        policy = PLUGIN_REPOSITORY
        if proxy:
            mirror = validate_github_mirror_origin(proxy)
            policy = policy_for_github_mirror_download(mirror.hostname)
            release_url = compose_github_mirror_url(proxy, release_url)
            logger.info(
                "检查到设置了镜像站，将使用镜像站下载 %s/%s 仓库源码: %s",
                _log_token(author),
                _log_token(repo),
                _log_token(redact_outbound_url(release_url)),
            )

        await self._download_file(
            release_url,
            target_path + ".zip",
            policy=policy,
        )

    def parse_github_url(self, url: str):
        """使用正则表达式解析 GitHub 仓库 URL，支持 `.git` 后缀和 `tree/branch` 结构
        Returns:
            tuple[str, str, str]: 返回作者名、仓库名和分支名
        Raises:
            ValueError: 如果 URL 格式不正确
        """
        cleaned_url = url.rstrip("/")
        pattern = r"^https://github\.com/([a-zA-Z0-9_-]+)/([a-zA-Z0-9_-]+)(\.git)?(?:/tree/([a-zA-Z0-9_-]+))?$"
        match = re.match(pattern, cleaned_url)

        if match:
            author = match.group(1)
            repo = match.group(2)
            branch = match.group(4)
            return author, repo, branch
        raise ValueError("无效的 GitHub URL")

    def unzip_file(self, zip_path: str, target_dir: str) -> None:
        """Extract an archive into staging and transactionally replace top-level items."""
        ensure_dir(target_dir)
        target_root = Path(target_dir).resolve()
        with path_lock(target_root), zipfile.ZipFile(zip_path, "r") as z:
            update_dir = self._resolve_archive_root_dir(z.namelist())
            with staging_dir(target_root, ".ab-", backup_name="b") as (
                staging_root,
                backups_dir,
            ):
                payload_dir = staging_root / "p"
                safe_extract_zip(
                    z, payload_dir, entry_filter=lambda n: not is_macos_metadata(n)
                )
                logger.debug(f"Finished extracting archive: {_log_token(zip_path)}")
                source_root = payload_dir / update_dir if update_dir else payload_dir
                items = sorted(source_root.iterdir()) if source_root.is_dir() else []
                if not items:
                    raise ValueError("Update archive contains no files.")
                for item in items:
                    dst = target_root / item.name
                    if dst.is_symlink() or dst.is_junction() or dst.is_mount():
                        raise ValueError(f"Refusing to overwrite special path: {dst}")
                    if dst.exists() and dst.is_dir() != item.is_dir():
                        raise ValueError(f"Archive entry type conflict: {item.name}")
                with ExitStack() as stack:
                    for item in items:
                        stack.enter_context(
                            replace_dir_with_rollback(
                                item,
                                target_root / item.name,
                                backup_dir=backups_dir / item.name,
                                label=f"Archive entry '{item.name}'",
                            )
                        )

        try:
            os.remove(zip_path)
        except Exception:
            logger.warning(
                "Failed to delete the update file; delete it manually: "
                f"{_log_token(zip_path)}"
            )

    @staticmethod
    def _resolve_archive_root_dir(entries: list[str]) -> str:
        if len(entries) > DEFAULT_MAX_ENTRIES:
            raise ValueError(f"Archive contains too many entries ({len(entries)}).")
        portable = [
            (raw, norm)
            for raw in entries
            if (norm := normalize_zip_entry(raw)) and not is_macos_metadata(norm)
        ]
        parent_dirs: set[str] = set()
        for _, norm in portable:
            while norm := norm.rpartition("/")[0]:
                parent_dirs.add(norm)

        candidates: list[list[str]] = []
        for raw, norm in portable:
            if raw.endswith(("/", "\\")) or norm in parent_dirs:
                candidates.append(norm.split("/"))
            elif parent := norm.rpartition("/")[0]:
                candidates.append(parent.split("/"))
            else:
                return ""

        common: list[str] = []
        for level in zip(*candidates, strict=False):
            if len(set(level)) != 1:
                break
            common.append(level[0])
        return os.sep.join(common)

    def _finalize_extracted_archive(
        self,
        zip_path: str,
        target_dir: str,
        update_dir: str,
    ) -> None:
        target_root_path = os.path.normpath(target_dir)

        def _join_under_root(root: str, *parts: str) -> str:
            path = os.path.normpath(os.path.join(root, *parts))
            try:
                if os.path.commonpath([root, path]) != root:
                    raise ValueError("path escapes root directory")
            except ValueError as exc:
                raise ValueError("path escapes root directory") from exc
            return path

        if not update_dir:
            try:
                os.remove(zip_path)
            except Exception:
                logger.warning(
                    "Failed to delete the update file; delete it manually: "
                    f"{_log_token(zip_path)}"
                )
            return

        update_root_path = _join_under_root(target_root_path, update_dir)

        files = os.listdir(update_root_path)
        for f in files:
            update_item_path = _join_under_root(update_root_path, f)
            target_item_path = _join_under_root(target_root_path, f)
            if target_item_path == target_root_path:
                raise ValueError("path escapes root directory")
            if os.path.islink(update_item_path) or os.path.islink(target_item_path):
                raise ValueError(f"Unsafe archive entry: {f}")
            if os.path.isdir(update_item_path):
                if os.path.exists(target_item_path):
                    shutil.rmtree(target_item_path, onerror=on_error)
            elif os.path.exists(target_item_path):
                os.remove(target_item_path)
            shutil.move(update_item_path, target_root_path)

        try:
            logger.debug(
                "Delete temporary update files: "
                f"{_log_token(zip_path)} and {_log_token(update_root_path)}"
            )
            shutil.rmtree(update_root_path, onerror=on_error)
            os.remove(zip_path)
        except Exception:
            logger.warning(
                "Failed to delete update files; delete them manually: "
                f"{_log_token(zip_path)} and {_log_token(update_root_path)}"
            )

    def format_name(self, name: str) -> str:
        return name.replace("-", "_").lower()
