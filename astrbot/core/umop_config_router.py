import fnmatch
from collections.abc import Mapping

from astrbot import logger
from astrbot.core.utils.shared_preferences import SharedPreferences


class UmopConfigRouter:
    """UMOP 配置路由器"""

    def __init__(self, sp: SharedPreferences) -> None:
        self.umop_to_conf_id: dict[str, str] = {}
        """UMOP 到配置文件 ID 的映射"""
        self.sp = sp

    async def initialize(self) -> None:
        await self._load_routing_table()

    async def _load_routing_table(self) -> None:
        """加载路由表"""
        # 从 SharedPreferences 中加载 umop_to_conf_id 映射
        sp_data = await self.sp.get_async(
            key="umop_config_routing",
            default={},
            scope="global",
            scope_id="global",
        )
        try:
            self.umop_to_conf_id = self._validated_routing_data(sp_data)
        except Exception:
            logger.warning("Ignoring invalid persisted UMO routing data.")
            self.umop_to_conf_id = {}

    @classmethod
    def _validated_routing_data(cls, routing_data: object) -> dict[str, str]:
        if not isinstance(routing_data, Mapping):
            raise ValueError("routing data must be a mapping")

        routes: dict[str, str] = {}
        for umo, conf_id in routing_data.items():
            if cls._split_umo(umo) is None:
                raise ValueError(
                    "umop keys must be strings in the format "
                    "[platform_id]:[message_type]:[session_id], "
                    "with optional wildcards * or empty for all",
                )
            if not isinstance(conf_id, str) or not conf_id:
                raise ValueError(
                    "routing data values must be non-empty configuration IDs",
                )
            routes[umo] = conf_id
        return routes

    @staticmethod
    def _split_umo(umo: str) -> tuple[str, str, str] | None:
        """将 UMO 拆分为 3 个部分，同时保留 session_id 中的 ':'"""
        if not isinstance(umo, str):
            return None
        parts = umo.split(":", 2)
        if len(parts) != 3:
            return None
        return parts[0], parts[1], parts[2]

    def _is_umo_match(self, p1: str, p2: str) -> bool:
        """判断 p2 umo 是否逻辑包含于 p1 umo"""
        p1_ls = self._split_umo(p1)
        p2_ls = self._split_umo(p2)

        if p1_ls is None or p2_ls is None:
            return False  # 非法格式

        return all(
            p == "" or fnmatch.fnmatchcase(t, p)
            for p, t in zip(p1_ls, p2_ls, strict=True)
        )

    @staticmethod
    def _segment_priority(segment: str) -> tuple[int, int]:
        """Return a sortable priority for a single route segment.

        Routing priority is explicit and stable:
        1. exact literal segment
        2. partial wildcard pattern (for example ``group-*``)
        3. catch-all segment (``*`` or empty string)

        Longer literal content wins within the same category. Final ties keep
        insertion order because ``sorted()`` is stable.
        """
        if segment in {"", "*"}:
            return (0, 0)

        has_glob = any(ch in segment for ch in "*?[]")
        if has_glob:
            literal_length = len(segment.translate(str.maketrans("", "", "*?[]")))
            return (1, literal_length)

        return (2, len(segment))

    def _route_priority(self, pattern: str) -> tuple[tuple[int, int], ...]:
        """Build a comparable priority tuple for a route pattern."""
        parts = self._split_umo(pattern)
        if parts is None:
            return ((-1, -1), (-1, -1), (-1, -1))
        return tuple(self._segment_priority(part) for part in parts)

    def get_conf_id_for_umop(self, umo: str) -> str | None:
        """根据 UMO 获取对应的配置文件 ID

        Args:
            umo (str): UMO 字符串

        Returns:
            str | None: 配置文件 ID，如果没有找到则返回 None

        """
        ranked_routes = sorted(
            self.umop_to_conf_id.items(),
            key=lambda item: self._route_priority(item[0]),
            reverse=True,
        )
        for pattern, conf_id in ranked_routes:
            if self._is_umo_match(pattern, umo):
                return conf_id
        return None

    async def update_routing_data(self, new_routing: dict[str, str]) -> None:
        """更新路由表

        Args:
            new_routing (dict[str, str]): 新的 UMOP 到配置文件 ID 的映射。umo 由三个部分组成 [platform_id]:[message_type]:[session_id]。
                umop 可以是 "::" (代表所有), 可以是 "[platform_id]::" (代表指定平台下的所有类型消息和会话)。

        Raises:
            ValueError: 如果 new_routing 中的 key 格式不正确

        """
        routes = self._validated_routing_data(new_routing)
        await self.sp.global_put("umop_config_routing", routes)
        self.umop_to_conf_id = routes

    async def update_route(self, umo: str, conf_id: str) -> None:
        """更新一条路由

        Args:
            umo (str): UMO 字符串
            conf_id (str): 配置文件 ID

        Raises:
            ValueError: 如果 umo 格式不正确

        """
        if self._split_umo(umo) is None:
            raise ValueError(
                "umop must be a string in the format [platform_id]:[message_type]:[session_id], with optional wildcards * or empty for all",
            )
        if not isinstance(conf_id, str) or not conf_id:
            raise ValueError("conf_id must be a non-empty string")

        routes = dict(self.umop_to_conf_id)
        routes[umo] = conf_id
        await self.sp.global_put("umop_config_routing", routes)
        self.umop_to_conf_id = routes

    async def delete_route(self, umo: str) -> None:
        """删除一条路由

        Args:
            umo (str): 需要删除的 UMO 字符串

        Raises:
            ValueError: 当 umo 格式不正确时抛出
        """

        if self._split_umo(umo) is None:
            raise ValueError(
                "umop must be a string in the format [platform_id]:[message_type]:[session_id], with optional wildcards * or empty for all",
            )

        if umo in self.umop_to_conf_id:
            routes = dict(self.umop_to_conf_id)
            del routes[umo]
            await self.sp.global_put("umop_config_routing", routes)
            self.umop_to_conf_id = routes
