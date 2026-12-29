"""如需修改配置，请在 `data/cmd_config.json` 中修改或者在管理面板中可视化修改。"""

from __future__ import annotations

import os

from astrbot import __version__
from astrbot.core.astr_agent_runtime.computer.local_policy import (
    DEFAULT_SHELL_BLOCKLIST,
)
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .defaults import assemble_config_metadata_2, assemble_config_metadata_3
from .defaults.config_defaults import DEFAULT_CONFIG
from .defaults.local_permissions import get_local_permission_defaults
from .defaults.platform import (
    PERSONAL_WECHAT_CONFIG_METADATA,
    WEBHOOK_SUPPORTED_PLATFORMS,
)
from .defaults.provider_templates_chat import JEV_SYSTEMONE_TEMPLATE
from .defaults.system import SYSTEM_CONFIG_GROUP

__all__ = [
    "CONFIG_METADATA_2",
    "CONFIG_METADATA_3",
    "CONFIG_METADATA_3_SYSTEM",
    "DB_PATH",
    "DEFAULT_CONFIG",
    "DEFAULT_SHELL_BLOCKLIST",
    "DEFAULT_VALUE_MAP",
    "JEV_SYSTEMONE_TEMPLATE",
    "LEGACY_DB_PATH",
    "PERSONAL_WECHAT_CONFIG_METADATA",
    "VERSION",
    "WEBHOOK_SUPPORTED_PLATFORMS",
    "get_local_permission_defaults",
]

VERSION = __version__

DB_PATH = os.path.join(get_astrbot_data_path(), "astrbot.db")
LEGACY_DB_PATH = os.path.join(get_astrbot_data_path(), "data_v4.db")

# AstrBot v3 时代的配置元数据，目前仅承担以下功能：
# 1. 保存配置时，配置项的类型验证
# 2. WebUI 展示提供商和平台适配器模版
# WebUI 的配置文件在 `CONFIG_METADATA_3` 中，未来将会逐步淘汰此配置元数据。
CONFIG_METADATA_2 = assemble_config_metadata_2()

# v4.7.0 之后，name, description, hint 等字段已经实现 i18n 国际化。国际化资源文件位于：
# - dashboard/src/i18n/locales/en-US/features/config-metadata.json
# - dashboard/src/i18n/locales/zh-CN/features/config-metadata.json
# 在此处添加新的配置字段时，请同步更新上述两个国际化资源文件。
CONFIG_METADATA_3 = assemble_config_metadata_3()
CONFIG_METADATA_3_SYSTEM = SYSTEM_CONFIG_GROUP

DEFAULT_VALUE_MAP = {
    "int": 0,
    "float": 0.0,
    "bool": False,
    "string": "",
    "text": "",
    "list": [],
    "file": [],
    "object": {},
    "template_list": [],
    "dict": {},
}
