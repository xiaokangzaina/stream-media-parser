"""配置管理模块，负责默认值处理、类型转换与配置兜底。"""
import os
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

from .logger import logger

from .constants import Config
from .downloader.utils import check_cache_dir_available
from .parser.platform import (
    BilibiliParser,
    DouyinParser,
    TikTokParser,
    KuaishouParser,
    WeiboParser,
    XiaohongshuParser,
    XianyuParser,
    ToutiaoParser,
    XiaoheiheParser,
    TwitterParser
)

BILIBILI_QUALITY_MAP = {
    "不限制": 0,
    "4K": 120,
    "1080P60": 116,
    "1080P+": 112,
    "1080P": 80,
    "720P": 64,
    "480P": 32,
    "360P": 16,
}

PARSER_OUTPUT_KEYS = (
    "bilibili",
    "douyin",
    "tiktok",
    "kuaishou",
    "weibo",
    "xiaohongshu",
    "xianyu",
    "toutiao",
    "xiaoheihe",
    "twitter",
)

OUTPUT_MODE_DISABLED = "关闭"
OUTPUT_MODE_ENABLED = "开启"
OUTPUT_MODE_ALL = "全部发送"  # 兼容旧配置
OUTPUT_MODE_TEXT_ONLY = "仅文本"  # 兼容旧配置
OUTPUT_MODE_RICH_ONLY = "仅富媒体"  # 兼容旧配置

OUTPUT_MODE_FLAGS = {
    OUTPUT_MODE_DISABLED: (False, False),
    OUTPUT_MODE_ENABLED: (True, True),
    OUTPUT_MODE_ALL: (True, True),
    OUTPUT_MODE_TEXT_ONLY: (True, False),
    OUTPUT_MODE_RICH_ONLY: (False, True),
}

PACK_MODE_NONE = "不打包"
PACK_MODE_ALL = "全部打包"
PACK_MODE_CONDITIONAL = "按条件打包"
PACK_MODES = {
    PACK_MODE_NONE,
    PACK_MODE_ALL,
    PACK_MODE_CONDITIONAL,
}


def _is_docker_environment() -> bool:
    """判断当前是否运行在 Docker 容器内。"""
    return os.path.exists("/.dockerenv")


def _get_astrbot_plugin_cache_dir() -> str:
    """获取默认媒体缓存目录；非 AstrBot 运行时回退到项目 cache 目录。"""
    try:
        from astrbot.core import astrbot_config
        data_dir = str(astrbot_config.get("data_dir") or "").strip()
        if data_dir:
            prefix = os.path.join(
                data_dir,
                "plugin_data",
                Config.PLUGIN_NAME,
            )
            return Config.build_cache_dir(prefix)
    except Exception:
        pass

    try:
        from astrbot.core.utils.io import get_astrbot_data_path
        prefix = os.path.join(
            get_astrbot_data_path(),
            "plugin_data",
            Config.PLUGIN_NAME,
        )
        return Config.build_cache_dir(prefix)
    except Exception:
        pass

    prefix = os.getcwd()
    return Config.build_cache_dir(prefix)


# ── 配置分组 dataclass ──────────────────────────────────


@dataclass
class TriggerConfig:
    auto_parse: bool = True
    keywords: List[str] = field(default_factory=lambda: ["视频解析", "解析视频"])
    reply_trigger: bool = False

    def has_keyword(self, text: str) -> bool:
        for kw in self.keywords:
            if kw in text:
                return True
        return False

    def should_parse(self, message_str: str) -> bool:
        if self.auto_parse:
            return True
        return self.has_keyword(message_str)


@dataclass
class MessageConfig:
    pack_mode: str = PACK_MODE_NONE
    pack_image_threshold: int = 3
    pack_video_threshold: int = 2
    pack_node_threshold: int = 5
    opening_enabled: bool = True
    opening_content: str = "流媒体解析bot为您服务 ٩( 'ω' )و"
    parser_outputs: Dict[str, str] = field(default_factory=dict)

    def has_any_output(self) -> bool:
        """至少有一个解析器会发送富媒体。"""
        return any(
            any(OUTPUT_MODE_FLAGS.get(mode, (False, False)))
            for mode in self.parser_outputs.values()
        )

    def should_pack(
        self,
        image_count: int,
        video_count: int,
        node_count: int
    ) -> bool:
        """根据打包模式和实际节点数量判断是否发送消息集合。"""
        if self.pack_mode == PACK_MODE_ALL:
            return True
        if self.pack_mode != PACK_MODE_CONDITIONAL:
            return False

        thresholds = (
            (self.pack_image_threshold, image_count),
            (self.pack_video_threshold, video_count),
            (self.pack_node_threshold, node_count),
        )
        return any(
            threshold > 0 and count >= threshold
            for threshold, count in thresholds
        )

    def _flags_for_mode(self, mode: str) -> Tuple[bool, bool]:
        return OUTPUT_MODE_FLAGS.get(mode, OUTPUT_MODE_FLAGS[OUTPUT_MODE_ALL])

    def output_for_controller(self, controller: Any) -> Tuple[bool, bool]:
        """返回指定解析器的文本/富媒体发送开关。"""
        key = str(controller or "").strip()
        mode = self.parser_outputs.get(key, OUTPUT_MODE_ALL)
        return self._flags_for_mode(mode)

    def controller_has_any_output(self, controller: Any) -> bool:
        """指定解析器是否至少会发送一种输出。"""
        return any(self.output_for_controller(controller))

    def output_for_metadata(
        self,
        metadata: Dict[str, Any]
    ) -> Tuple[bool, bool]:
        """按 metadata 的平台名或解析器名返回有效输出开关。"""
        keys = [
            str(metadata.get("platform") or "").strip(),
            str(metadata.get("parser_name") or "").strip(),
        ]
        seen = set()
        for key in keys:
            if not key or key in seen:
                continue
            seen.add(key)
            if key in self.parser_outputs:
                return self._flags_for_mode(self.parser_outputs[key])
        return OUTPUT_MODE_FLAGS[OUTPUT_MODE_ALL]


@dataclass
class PermissionConfig:
    admin_id: str = ""
    whitelist_enable: bool = False
    whitelist_user: List[str] = field(default_factory=list)
    whitelist_group: List[str] = field(default_factory=list)
    blacklist_enable: bool = False
    blacklist_user: List[str] = field(default_factory=list)
    blacklist_group: List[str] = field(default_factory=list)

    def check(self, is_private: bool, sender_id: Any, group_id: Any) -> bool:
        """检查用户或群组是否有权限使用解析"""
        sender_id_str = str(sender_id or "").strip()
        group_id_str = "" if is_private else str(group_id or "").strip()

        if self.admin_id and sender_id_str == self.admin_id:
            return True

        allowed = None
        if self.whitelist_enable and sender_id_str in self.whitelist_user:
            allowed = True
        elif self.blacklist_enable and sender_id_str in self.blacklist_user:
            allowed = False
        elif self.whitelist_enable and group_id_str and group_id_str in self.whitelist_group:
            allowed = True
        elif self.blacklist_enable and group_id_str and group_id_str in self.blacklist_group:
            allowed = False

        if allowed is None:
            allowed = not self.whitelist_enable

        return allowed


@dataclass
class DownloadConfig:
    max_video_size_mb: float = 1000.0
    large_video_threshold_mb: float = Config.DEFAULT_LARGE_VIDEO_THRESHOLD_MB
    twitter_private_relay_user_id: str = "3948398292"
    cache_dir: str = ""
    cache_dir_available: bool = False
    max_concurrent_downloads: int = Config.DOWNLOAD_MANAGER_MAX_CONCURRENT


@dataclass
class ProxyConfig:
    address: str = ""
    xiaoheihe_use_video_proxy: bool = True
    twitter_use_parse_proxy: bool = False
    twitter_use_image_proxy: bool = True
    twitter_use_video_proxy: bool = True
    tiktok_use_proxy: bool = False


@dataclass
class BilibiliEnhancedConfig:
    use_cookie: bool = False
    cookie: str = ""
    max_quality: int = 0
    cookie_feature_requested: bool = False
    cookie_runtime_enabled: bool = False
    cookie_runtime_file: str = ""
    enable_admin_assist: bool = False
    admin_reply_timeout_minutes: int = 1440
    admin_request_cooldown_minutes: int = 1440




@dataclass
class AdminConfig:
    clean_cache_keyword: str = "清理媒体"
    debug_mode: bool = False


# ── 配置管理器 ──────────────────────────────────────────


class ConfigManager:

    """配置读取门面，向业务层提供类型安全的配置访问。"""
    def __init__(self, config: dict):
        self.bilibili_parser = None
        self._parse_config(config)

    # ── 内部解析 ────────────────────────────────────────

    def _parse_config(self, config: dict):
        """解析原始 dict，填充各领域配置分组。"""

        # --- trigger ---
        trigger_raw = config.get("trigger", {})
        self.trigger = TriggerConfig(
            auto_parse=trigger_raw.get("auto_parse", True),
            keywords=trigger_raw.get("keywords", ["视频解析", "解析视频"]),
            reply_trigger=bool(trigger_raw.get("reply_trigger", False)),
        )
        if (
            not self.trigger.auto_parse
            and not self.trigger.keywords
            and not self.trigger.reply_trigger
        ):
            logger.warning(
                "自动解析已关闭且未配置任何触发关键词，"
                "回复触发也已禁用，解析功能将完全不可用"
            )

        # --- parsers/output modes ---
        parsers_raw = config.get("parsers", {})
        self.parser_outputs = self._parse_parser_outputs(parsers_raw)
        self._enable_bilibili = self._parser_enabled("bilibili")
        self._enable_douyin = self._parser_enabled("douyin")
        self._enable_tiktok = self._parser_enabled("tiktok")
        self._enable_kuaishou = self._parser_enabled("kuaishou")
        self._enable_weibo = self._parser_enabled("weibo")
        self._enable_xiaohongshu = self._parser_enabled("xiaohongshu")
        self._enable_xianyu = self._parser_enabled("xianyu")
        self._enable_toutiao = self._parser_enabled("toutiao")
        self._enable_xiaoheihe = self._parser_enabled("xiaoheihe")
        self._enable_twitter = self._parser_enabled("twitter")

        # --- message ---
        message_raw = config.get("message", {})
        if not isinstance(message_raw, dict):
            message_raw = {}
        opening = message_raw.get("opening", {})
        packing = message_raw.get("packing", {})
        if not isinstance(opening, dict):
            opening = {}
        if not isinstance(packing, dict):
            packing = {}
        pack_thresholds = packing.get("thresholds", {})
        if not isinstance(pack_thresholds, dict):
            pack_thresholds = {}
        self.message = MessageConfig(
            pack_mode=self._parse_pack_mode(
                packing.get("mode", PACK_MODE_NONE)
            ),
            pack_image_threshold=self._parse_non_negative_int(
                pack_thresholds.get("image_count", 3), 3
            ),
            pack_video_threshold=self._parse_non_negative_int(
                pack_thresholds.get("video_count", 2), 2
            ),
            pack_node_threshold=self._parse_non_negative_int(
                pack_thresholds.get("node_count", 5), 5
            ),
            opening_enabled=opening.get("enable", True),
            opening_content=opening.get(
                "content", "流媒体解析bot为您服务 ٩( 'ω' )و"
            ),
            parser_outputs=self.parser_outputs,
        )
        if not self.message.has_any_output():
            logger.warning(
                "所有解析器输出均已关闭，插件将不会触发解析。"
            )

        # --- permissions ---
        permissions_raw = config.get("permissions", {})
        whitelist = permissions_raw.get("whitelist", {})
        blacklist = permissions_raw.get("blacklist", {})
        admin_id = str(permissions_raw.get("admin_id", "") or "").strip()
        wl_user = self._normalize_id_list(whitelist.get("user", []))
        if admin_id and admin_id not in wl_user:
            wl_user.append(admin_id)

        self.permission = PermissionConfig(
            admin_id=admin_id,
            whitelist_enable=whitelist.get("enable", False),
            whitelist_user=wl_user,
            whitelist_group=self._normalize_id_list(
                whitelist.get("group", [])
            ),
            blacklist_enable=blacklist.get("enable", False),
            blacklist_user=self._normalize_id_list(
                blacklist.get("user", [])
            ),
            blacklist_group=self._normalize_id_list(
                blacklist.get("group", [])
            ),
        )

        # --- download ---
        download_raw = config.get("download", {})

        max_video_size_mb = self._parse_non_negative_float(
            download_raw.get("max_video_size_mb", 1000.0), 1000.0
        )
        large_video_threshold_mb = self._parse_non_negative_float(
            download_raw.get(
                "large_video_threshold_mb",
                Config.MAX_LARGE_VIDEO_THRESHOLD_MB
            ),
            Config.MAX_LARGE_VIDEO_THRESHOLD_MB
        )
        if large_video_threshold_mb > 0:
            large_video_threshold_mb = min(
                large_video_threshold_mb,
                Config.MAX_LARGE_VIDEO_THRESHOLD_MB
            )

        twitter_private_relay_user_id = str(
            download_raw.get("twitter_private_relay_user_id", "3948398292") or ""
        ).strip()

        configured_cache_dir = str(download_raw.get("cache_dir", "") or "").strip()
        if _is_docker_environment():
            cache_dir = configured_cache_dir or Config.DEFAULT_CACHE_DIR
        else:
            cache_dir = _get_astrbot_plugin_cache_dir()

        max_concurrent = min(
            self._parse_positive_int(
                download_raw.get(
                    "max_concurrent",
                    Config.DOWNLOAD_MANAGER_MAX_CONCURRENT
                ),
                Config.DOWNLOAD_MANAGER_MAX_CONCURRENT
            ),
            20
        )

        self.download = DownloadConfig(
            max_video_size_mb=max_video_size_mb,
            large_video_threshold_mb=large_video_threshold_mb,
            twitter_private_relay_user_id=twitter_private_relay_user_id,
            cache_dir=cache_dir,
            cache_dir_available=check_cache_dir_available(cache_dir),
            max_concurrent_downloads=max_concurrent,
        )


        # --- bilibili enhanced ---
        bili_raw = config.get("bilibili_enhanced", {})
        if not isinstance(bili_raw, dict):
            bili_raw = {}
        admin_assist_raw = bili_raw.get("admin_assist", {})
        if not isinstance(admin_assist_raw, dict):
            admin_assist_raw = {}
        use_cookie = bool(bili_raw.get("use_cookie", False))
        self.bilibili = BilibiliEnhancedConfig(
            use_cookie=use_cookie,
            cookie=str(bili_raw.get("cookie", "") or ""),
            max_quality=BILIBILI_QUALITY_MAP.get(
                str(bili_raw.get("max_quality", "不限制") or "不限制"),
                0,
            ),
            cookie_feature_requested=use_cookie,
            cookie_runtime_enabled=use_cookie and self.download.cache_dir_available,
            cookie_runtime_file=str(Path(self.download.cache_dir) / "bilibili_cookie.json") if self.download.cache_dir else "",
            enable_admin_assist=bool(admin_assist_raw.get("enable", False)),
            admin_reply_timeout_minutes=self._parse_positive_int(
                admin_assist_raw.get("reply_timeout_minutes", 1440), 1440
            ),
            admin_request_cooldown_minutes=self._parse_positive_int(
                admin_assist_raw.get("request_cooldown_minutes", 1440), 1440
            ),
        )

        # --- proxy ---
        proxy_raw = config.get("proxy", {})
        twitter_proxy = proxy_raw.get("twitter", {})
        self.proxy = ProxyConfig(
            address=proxy_raw.get("address", ""),
            xiaoheihe_use_video_proxy=proxy_raw.get("xiaoheihe_video", True),
            twitter_use_parse_proxy=twitter_proxy.get("parse", False),
            twitter_use_image_proxy=twitter_proxy.get("image", True),
            twitter_use_video_proxy=twitter_proxy.get("video", True),
            tiktok_use_proxy=proxy_raw.get("tiktok", False),
        )

        # --- admin ---
        admin_raw = config.get("admin", {})
        self.admin = AdminConfig(
            clean_cache_keyword=str(
                admin_raw.get("clean_cache_keyword", "清理媒体") or "清理媒体"
            ).strip(),
            debug_mode=admin_raw.get("debug", False),
        )
        if self.admin.debug_mode:
            import logging
            logger.setLevel(logging.DEBUG)
            logger.debug("Debug模式已启用")

    # ── 工厂方法 ────────────────────────────────────────

    def _parser_enabled(self, parser_name: str) -> bool:
        return any(
            OUTPUT_MODE_FLAGS.get(
                self.parser_outputs.get(parser_name, OUTPUT_MODE_ALL),
                OUTPUT_MODE_FLAGS[OUTPUT_MODE_ALL],
            )
        )


    def create_parsers(self) -> List:
        """根据配置创建并返回解析器列表。

        Raises:
            ValueError: 没有启用任何解析器时
        """
        parsers = []
        proxy_addr = self.proxy.address or None

        if self._enable_bilibili:
            self.bilibili_parser = BilibiliParser(
                cookie_runtime_enabled=self.bilibili.cookie_runtime_enabled,
                configured_cookie=self.bilibili.cookie,
                max_quality=self.bilibili.max_quality,
                admin_assist_enabled=self.bilibili.enable_admin_assist,
                credential_path=self.bilibili.cookie_runtime_file,
            )
            parsers.append(self.bilibili_parser)
        if self._enable_douyin:
            parsers.append(DouyinParser())
        if self._enable_tiktok:
            parsers.append(TikTokParser(
                use_proxy=self.proxy.tiktok_use_proxy,
                proxy_url=proxy_addr,
            ))
        if self._enable_kuaishou:
            parsers.append(KuaishouParser())
        if self._enable_weibo:
            parsers.append(WeiboParser())
        if self._enable_xiaohongshu:
            parsers.append(XiaohongshuParser())
        if self._enable_xianyu:
            parsers.append(XianyuParser())
        if self._enable_toutiao:
            _, toutiao_rich_enabled = self.message.output_for_controller(
                "toutiao"
            )
            if toutiao_rich_enabled and self.download.cache_dir_available:
                parsers.append(ToutiaoParser())
            else:
                parsers.append(ToutiaoParser(article_image_refreshes=1))
        if self._enable_xiaoheihe:
            parsers.append(XiaoheiheParser(
                use_video_proxy=self.proxy.xiaoheihe_use_video_proxy,
                proxy_url=proxy_addr,
            ))
        if self._enable_twitter:
            parsers.append(TwitterParser(
                use_parse_proxy=self.proxy.twitter_use_parse_proxy,
                use_image_proxy=self.proxy.twitter_use_image_proxy,
                use_video_proxy=self.proxy.twitter_use_video_proxy,
                proxy_url=proxy_addr,
            ))

        if not parsers:
            raise ValueError(
                "至少需要启用一个视频解析器。"
                "请检查配置中的 parsers 设置。"
            )

        return parsers

    # ── 静态辅助 ────────────────────────────────────────

    @staticmethod
    def _parse_parser_outputs(values) -> Dict[str, str]:
        if not isinstance(values, dict):
            values = {}

        normalized: Dict[str, str] = {}
        valid_modes = set(OUTPUT_MODE_FLAGS)
        for key in PARSER_OUTPUT_KEYS:
            raw_mode = values.get(key, OUTPUT_MODE_ALL)
            mode = str(raw_mode or OUTPUT_MODE_ALL).strip()
            if mode not in valid_modes:
                mode = OUTPUT_MODE_ALL
            normalized[key] = mode
        return normalized

    @staticmethod
    def _parse_pack_mode(value) -> str:
        mode = str(value or "").strip()
        if mode in PACK_MODES:
            return mode
        return PACK_MODE_NONE


    @staticmethod
    def _parse_positive_int(value, default: int) -> int:
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return max(1, int(default))

    @staticmethod
    def _parse_non_negative_float(value, default: float) -> float:
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            return max(0.0, float(default))

    @staticmethod
    def _parse_non_negative_int(value, default: int) -> int:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return max(0, int(default))

    @staticmethod
    def _normalize_id_list(values) -> List[str]:
        if not isinstance(values, list):
            return []
        normalized: List[str] = []
        seen = set()
        for value in values:
            if value is None:
                continue
            value_str = str(value).strip()
            if not value_str or value_str in seen:
                continue
            seen.add(value_str)
            normalized.append(value_str)
        return normalized
