from typing import Any, TypeVar

from pydantic import JsonValue

_VT = TypeVar("_VT")


class PluginKVStoreMixin:
    """为插件提供键值存储功能的 Mixin 类"""

    plugin_id: str
    context: Any

    async def put_kv_data(
        self,
        key: str,
        value: JsonValue,
    ) -> None:
        """为指定插件存储一个键值对"""
        await self.context.storage.set(key, value)

    async def get_kv_data(self, key: str, default: _VT) -> _VT | None:
        """获取指定插件存储的键值对"""
        return await self.context.storage.get(key, default)

    async def delete_kv_data(self, key: str) -> None:
        """删除指定插件存储的键值对"""
        await self.context.storage.delete(key)
