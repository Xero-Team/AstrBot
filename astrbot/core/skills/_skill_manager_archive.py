import shutil
import zipfile
from contextlib import ExitStack
from pathlib import Path

from astrbot import logger
from astrbot.core.skills._skill_inventory import (
    _SKILL_NAME_RE,
    _is_ignored_zip_entry,
    _normalize_skill_markdown_path,
    _normalize_skill_name,
    _resolve_skill_dir,
    _validate_skill_dir_name,
)
from astrbot.core.utils.archive import (
    is_safe_path_component,
    normalize_zip_entry,
    path_lock,
    replace_dir_with_rollback,
    safe_extract_zip,
    staging_dir,
)


class SkillManagerArchiveMixin:
    skills_root: str

    def is_plugin_skill(self, name: str) -> bool: ...
    def is_builtin_skill(self, name: str) -> bool: ...
    def set_skill_active(self, name: str, active: bool) -> None: ...
    def _load_config(self) -> dict: ...
    def _save_config(self, config: dict) -> None: ...

    def delete_skill(self, name: str) -> None:
        skill_name = _validate_skill_dir_name(name)
        if self.is_plugin_skill(skill_name):
            raise PermissionError(
                "Plugin-provided skill cannot be deleted from local skill management."
            )
        if self.is_builtin_skill(skill_name):
            raise PermissionError(
                "Builtin preset skill cannot be deleted from local skill management."
            )

        skill_dir = _resolve_skill_dir(self.skills_root, skill_name)
        if skill_dir.is_symlink():
            skill_dir.unlink()
        elif skill_dir.exists():
            shutil.rmtree(skill_dir)

        config = self._load_config()
        if skill_name in config.get("skills", {}):
            config["skills"].pop(skill_name, None)
            self._save_config(config)

    def install_skill_from_zip(
        self,
        zip_path: str,
        *,
        overwrite: bool = True,
        skill_name_hint: str | None = None,
    ) -> str:
        zip_path_obj = Path(zip_path)
        if not zip_path_obj.exists():
            raise FileNotFoundError(f"Zip file not found: {zip_path}")
        if not zipfile.is_zipfile(zip_path):
            raise ValueError("Uploaded file is not a valid zip archive.")

        def _is_valid_name(name: str | None) -> bool:
            return bool(
                name and _SKILL_NAME_RE.fullmatch(name) and is_safe_path_component(name)
            )

        archive_skill_name = None
        if skill_name_hint is not None:
            archive_skill_name = _normalize_skill_name(skill_name_hint)
            if archive_skill_name and not _is_valid_name(archive_skill_name):
                raise ValueError("Invalid skill name.")

        with zipfile.ZipFile(zip_path) as zf:
            file_names = [
                norm
                for member in zf.infolist()
                if (norm := normalize_zip_entry(member))
                and not _is_ignored_zip_entry(norm)
                and not (member.is_dir() or member.filename.endswith(("/", "\\")))
            ]

            if not file_names:
                raise ValueError("Zip archive is empty.")

            file_name_set = set(file_names)
            root_mode = "SKILL.md" in file_name_set or "skill.md" in file_name_set
            skills_root = Path(self.skills_root)

            with (
                path_lock(skills_root),
                staging_dir(skills_root, ".skill-stage-", backup_name="backups") as (
                    staging_root,
                    backups_dir,
                ),
            ):
                payload_dir = staging_root / "payload"
                safe_extract_zip(
                    zf,
                    payload_dir,
                    entry_filter=lambda name: not _is_ignored_zip_entry(name),
                )

                plan: list[tuple[Path, str, Path]] = []
                if root_mode:
                    skill_name = _normalize_skill_name(
                        archive_skill_name or zip_path_obj.stem
                    )
                    if not _is_valid_name(skill_name):
                        raise ValueError("Invalid skill name.")
                    md_path = _normalize_skill_markdown_path(payload_dir)
                    if md_path is None or not md_path.is_file():
                        raise ValueError(
                            "SKILL.md not found in the root of the zip archive."
                        )
                    plan.append((payload_dir, skill_name, skills_root / skill_name))
                else:
                    top_dirs = sorted({name.split("/", 1)[0] for name in file_names})
                    for root_name in top_dirs:
                        if (
                            f"{root_name}/SKILL.md" not in file_name_set
                            and f"{root_name}/skill.md" not in file_name_set
                        ):
                            continue
                        skill_name = (
                            archive_skill_name
                            if archive_skill_name and len(top_dirs) == 1
                            else _normalize_skill_name(root_name)
                        )
                        src_dir = payload_dir / root_name
                        md_path = (
                            _normalize_skill_markdown_path(src_dir)
                            if _is_valid_name(skill_name)
                            else None
                        )
                        if md_path is not None and md_path.is_file():
                            plan.append((src_dir, skill_name, skills_root / skill_name))

                if not plan:
                    raise ValueError(
                        "No valid SKILL.md found in any folder of the zip archive."
                    )

                seen_targets: set[str] = set()
                for _, skill_name, _ in plan:
                    key = skill_name.casefold()
                    if key in seen_targets:
                        raise FileExistsError(f"Skill {skill_name} already exists.")
                    seen_targets.add(key)

                if not overwrite:
                    conflicts = [
                        str(dest)
                        for _, _, dest in plan
                        if dest.exists() or dest.is_symlink()
                    ]
                    if conflicts:
                        if root_mode:
                            raise FileExistsError(f"Skill {plan[0][1]} already exists.")
                        raise FileExistsError(
                            "One or more skills from the archive already exist and "
                            "overwrite=False. No skills were installed. Conflicting "
                            f"paths: {', '.join(conflicts)}"
                        )

                for _, _, dest in plan:
                    if (dest.exists() or dest.is_symlink()) and (
                        dest.is_symlink() or not dest.is_dir()
                    ):
                        raise NotADirectoryError(
                            f"Target path is not a directory: {dest}"
                        )

                missing = object()
                previous_config: dict[str, object] = {}
                config = self._load_config()
                skills_config = config.setdefault("skills", {})
                with ExitStack() as stack:
                    for src_dir, skill_name, dest_dir in plan:
                        stack.enter_context(
                            replace_dir_with_rollback(
                                src_dir,
                                dest_dir,
                                backup_dir=backups_dir / skill_name
                                if overwrite
                                else None,
                                label=f"Skill '{skill_name}'",
                            )
                        )
                    try:
                        for _, skill_name, _ in plan:
                            previous_config[skill_name] = skills_config.get(
                                skill_name, missing
                            )
                            self.set_skill_active(skill_name, True)
                    except BaseException:
                        for skill_name, prev in reversed(
                            list(previous_config.items())
                        ):
                            try:
                                config = self._load_config()
                                skills_config = config.setdefault("skills", {})
                                if prev is missing:
                                    skills_config.pop(skill_name, None)
                                else:
                                    skills_config[skill_name] = prev
                                self._save_config(config)
                            except BaseException as exc:
                                logger.warning(
                                    "Failed to roll back skill switch %s: %s",
                                    skill_name,
                                    exc,
                                )
                        raise
                return ", ".join(name for _, name, _ in plan)
