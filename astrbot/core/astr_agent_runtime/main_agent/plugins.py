"""Session-scoped plugin filtering for tools and skills."""

from typing import TYPE_CHECKING

from astrbot.core.skills.skill_manager import (
    SkillInfo,
)

if TYPE_CHECKING:
    from astrbot.core.star.star import PluginRegistry


def _filter_skills_for_current_config(
    skills: list[SkillInfo],
    cfg: dict,
    plugins: PluginRegistry,
) -> list[SkillInfo]:
    plugin_set = cfg.get("plugin_set", ["*"])
    allowed_plugins = (
        None
        if not isinstance(plugin_set, list) or "*" in plugin_set
        else {str(name) for name in plugin_set}
    )
    plugin_by_root_dir = {
        metadata.root_dir_name: metadata
        for metadata in plugins.all()
        if metadata.root_dir_name
    }
    filtered: list[SkillInfo] = []
    for skill in skills:
        if skill.source_type != "plugin":
            filtered.append(skill)
            continue

        plugin = plugin_by_root_dir.get(skill.plugin_name)
        if not plugin or not plugin.activated:
            continue
        if plugin.reserved or allowed_plugins is None:
            filtered.append(skill)
            continue
        if plugin.name is not None and plugin.name in allowed_plugins:
            filtered.append(skill)
    return filtered
