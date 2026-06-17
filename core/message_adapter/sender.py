"""消息发送封装，统一不同会话场景下的发送行为。"""
import os
from typing import Any, List, Optional

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Nodes, Plain, Image, Video, Node, Reply, File

from .node_builder import is_pure_image_gallery
from ..logger import logger


class MessageSender:

    """消息发送器，封装统一的私聊/群聊发送接口。"""

    def __init__(self, twitter_private_relay_user_id: str = "3948398292"):
        self.twitter_private_relay_user_id = str(twitter_private_relay_user_id or "").strip()

    @staticmethod
    def _is_twitter_meta(meta: dict) -> bool:
        platform = str((meta or {}).get("platform") or "").lower()
        parser_name = str((meta or {}).get("parser_name") or "").lower()
        return platform == "twitter" or parser_name == "twitter"

    @staticmethod
    def _component_local_path(node: Any) -> str:
        for attr in ("path", "file"):
            value = str(getattr(node, attr, "") or "").strip()
            if value.startswith("file:///"):
                value = value[8:]
            if value and os.path.exists(value):
                return value
        return ""

    @staticmethod
    def _onebot_file_value(value: str) -> str:
        value = str(value or "").strip()
        if not value:
            return ""
        if value.startswith(("http://", "https://", "base64://", "file:///")):
            return value
        if os.path.exists(value):
            return "file:///" + os.path.abspath(value).replace("\\", "/")
        return value

    @staticmethod
    def _message_has_payload(message: Any) -> bool:
        if message is None:
            return False
        if isinstance(message, str):
            return bool(message.strip())
        if isinstance(message, list):
            return any(MessageSender._message_has_payload(item) for item in message)
        if isinstance(message, dict):
            seg_type = str(message.get("type") or "")
            data = message.get("data")
            if seg_type == "text" and isinstance(data, dict):
                return bool(str(data.get("text") or "").strip())
            return bool(message)
        return bool(message)

    @staticmethod
    def _metadata_for_link(
        link_metadata: Optional[List[dict]],
        link_idx: int
    ) -> dict:
        if not link_metadata or link_idx >= len(link_metadata):
            return {}
        meta = link_metadata[link_idx]
        return meta if isinstance(meta, dict) else {}

    async def _send_single_node(
        self,
        event: AstrMessageEvent,
        node: Any,
        *,
        quote_message_id: str = "",
        video_files: Optional[List[str]] = None,
        large_video_threshold_mb: float = 0.0,
        force_private_relay: bool = False,
    ) -> None:
        if force_private_relay and isinstance(node, (Image, Video)):
            if await self._relay_media_component_via_private(event, node):
                return
            local_path = self._component_local_path(node)
            if not local_path and isinstance(node, Video) and video_files:
                for candidate in video_files:
                    if candidate and os.path.exists(candidate):
                        local_path = candidate
                        break
            if local_path:
                file_name = os.path.basename(local_path) or "media"
                if await self._relay_group_file_via_private(event, local_path, file_name):
                    return

        if isinstance(node, Video):
            local_path = self._video_local_path(node)
            if not local_path and video_files:
                for candidate in video_files:
                    if candidate and os.path.exists(candidate):
                        local_path = candidate
                        break
            if local_path and large_video_threshold_mb > 0:
                try:
                    size_mb = os.path.getsize(local_path) / 1024 / 1024
                except Exception:
                    size_mb = 0
                if size_mb > large_video_threshold_mb and await self._send_large_video_file(event, local_path):
                    return

        content = []
        if quote_message_id:
            content.append(Reply(id=quote_message_id))
        content.append(node)
        try:
            await event.send(event.chain_result(content))
            return
        except Exception:
            if isinstance(node, Video):
                local_path = self._video_local_path(node)
                if not local_path and video_files:
                    for candidate in video_files:
                        if candidate and os.path.exists(candidate):
                            local_path = candidate
                            break
                if local_path and await self._send_large_video_file(event, local_path):
                    return
            raise

    def get_sender_info(self, event: AstrMessageEvent) -> tuple:
        """获取发送者信息

        Args:
            event: 消息事件对象

        Returns:
            包含发送者名称和ID的元组 (sender_name, sender_id)
        """
        sender_name = "流媒体解析"
        platform = event.get_platform_name()
        sender_id = event.get_self_id()
        if platform not in ("wechatpadpro", "webchat", "gewechat"):
            try:
                sender_id = int(sender_id)
            except (ValueError, TypeError):
                sender_id = 10000
        return sender_name, sender_id

    async def _send_nodes_packed_compat(
        self,
        event: AstrMessageEvent,
        flat_nodes: List[Node],
    ) -> None:
        """发送合并转发。

        私聊沿用 AstrBot 原生发送；aiocqhttp 群聊优先尝试一次 NapCat/OneBot
        兼容合并转发。首次失败后立即交给外层分段发送，不做多轮重试。
        """
        if not flat_nodes:
            return

        nodes_component = Nodes(flat_nodes)
        video_count = sum(1 for n in flat_nodes for c in (n.content or []) if isinstance(c, Video))
        image_count = sum(1 for n in flat_nodes for c in (n.content or []) if isinstance(c, Image))
        text_count = sum(1 for n in flat_nodes for c in (n.content or []) if isinstance(c, Plain))
        logger.info(f"[media_parser] 准备发送合并转发: nodes={len(flat_nodes)}, text={text_count}, image={image_count}, video={video_count}")

        # aiocqhttp/NapCat 群聊直接使用兼容 payload，避免原生 send_group_forward_msg
        # 先生成失败的 res_id 后再重试。私聊/其他平台继续走 AstrBot 原生发送。
        try:
            platform = event.get_platform_name()
        except Exception:
            platform = ""
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        bot = getattr(event, "bot", None)

        if not (platform == "aiocqhttp" and group_id and bot is not None):
            await event.send(event.chain_result([nodes_component]))
            return

        logger.info("[media_parser] aiocqhttp 群聊使用兼容合并转发发送")

        payload = await nodes_component.to_dict()
        astrbot_messages = payload.get("messages") or []

        async def _node_content_to_segments(node: Node) -> list:
            segments = []
            for comp in node.content or []:
                if isinstance(comp, Image):
                    try:
                        bs64 = await comp.convert_to_base64()
                        segments.append({"type": "image", "data": {"file": f"base64://{bs64}"}})
                    except Exception:
                        segments.append(comp.toDict())
                elif isinstance(comp, Plain):
                    segments.append(await comp.to_dict())
                elif isinstance(comp, Video):
                    file_value = str(getattr(comp, "file", "") or "").strip()
                    local_path = self._video_local_path(comp)
                    if local_path:
                        file_value = "file:///" + os.path.abspath(local_path).replace("\\", "/")
                    # 群合并转发对 video 段更严格，只保留 OneBot 标准 file 字段，
                    # 避免 AstrBot 额外 path/cover 字段导致 NapCat 生成转发失败。
                    segments.append({"type": "video", "data": {"file": file_value}})
                else:
                    segments.append(comp.toDict())
            return segments

        # NapCat / OneBot 实现之间存在两种常见节点格式：
        # 1. AstrBot 标准转换后的 {type: node, data: {...}}
        # 2. NapCat/OneBot 兼容的 {name, uin, content} 或 {sender, message}
        onebot_name_uin_nodes = []
        onebot_user_nickname_nodes = []
        sender_nodes = []
        for node in flat_nodes:
            content = await _node_content_to_segments(node)
            node_name = str(node.name or "流媒体解析")
            node_uin = str(node.uin or "10000")
            onebot_name_uin_nodes.append({
                "type": "node",
                "data": {
                    "name": node_name,
                    "uin": node_uin,
                    "content": content,
                },
            })
            onebot_user_nickname_nodes.append({
                "type": "node",
                "data": {
                    "user_id": node_uin,
                    "nickname": node_name,
                    "content": content,
                },
            })
            sender_nodes.append({
                "type": "node",
                "data": {
                    "sender": {
                        "nickname": node_name,
                        "user_id": int(node_uin) if node_uin.isdigit() else node_uin,
                    },
                    "message": content,
                },
            })

        # 只尝试一次打包发送。失败即交给外层分段发送，避免多轮兼容重试造成重复/延迟。
        action = "send_group_forward_msg"
        label = "onebot_name_uin_nodes"
        params = {"group_id": int(group_id) if group_id.isdigit() else group_id, "messages": onebot_name_uin_nodes}
        try:
            await bot.call_action(action, **params)
            logger.info(f"[media_parser] 群聊合并转发发送成功: {action}, variant={label}")
            return
        except Exception as compat_e:
            logger.warning(f"[media_parser] 群聊合并转发首次发送失败，切换分段发送: {action}, variant={label}, 错误: {compat_e}")
            raise compat_e

    async def _send_nodes_unpacked_fallback(
        self,
        event: AstrMessageEvent,
        flat_nodes: List[Node],
        large_video_threshold_mb: float = 0.0,
        force_private_relay: bool = False,
    ) -> None:
        """合并转发失败后拆开发送；超过阈值的视频优先按文件发送。"""
        for node_idx, forward_node in enumerate(flat_nodes):
            content = list(getattr(forward_node, "content", None) or [])
            if not content:
                continue
            for comp in content:
                if comp is None:
                    continue
                try:
                    await self._send_single_node(
                        event,
                        comp,
                        large_video_threshold_mb=large_video_threshold_mb,
                        force_private_relay=force_private_relay,
                    )
                except Exception as e:
                    logger.warning(
                        f"[media_parser] 合并转发失败后拆开发送节点失败: {e}"
                    )

    async def send_packed_results(
        self,
        event: AstrMessageEvent,
        link_metadata: list,
        sender_name: str,
        sender_id: Any,
        large_video_threshold_mb: float = 0.0
    ):
        """发送打包的结果（使用Nodes）

        Args:
            event: 消息事件对象
            link_metadata: 链接元数据列表
            sender_name: 发送者名称
            sender_id: 发送者ID
            large_video_threshold_mb: 大视频阈值(MB)
        """
        twitter_metadata = [
            meta for meta in link_metadata if self._is_twitter_meta(meta)
        ]
        non_twitter_metadata = [
            meta for meta in link_metadata if not self._is_twitter_meta(meta)
        ]
        normal_metadata = [
            meta for meta in non_twitter_metadata if meta.get('is_normal', True)
        ]
        large_media_metadata = [
            meta for meta in non_twitter_metadata if meta.get('is_large_media', False)
        ]
        normal_link_nodes = [
            meta['link_nodes'] for meta in normal_metadata
        ]
        large_media_link_nodes = [
            meta['link_nodes'] for meta in large_media_metadata
        ]
        separator = "-------------------------------------"

        if normal_link_nodes:
            flat_nodes = []
            for link_idx, link_nodes in enumerate(normal_link_nodes):
                if is_pure_image_gallery(link_nodes):
                    texts = [
                        node for node in link_nodes
                        if isinstance(node, Plain)
                    ]
                    images = [
                        node for node in link_nodes
                        if isinstance(node, Image)
                    ]
                    for text in texts:
                        flat_nodes.append(Node(
                            name=sender_name,
                            uin=str(sender_id),
                            content=[text]
                        ))
                    if images:
                        flat_nodes.append(Node(
                            name=sender_name,
                            uin=str(sender_id),
                            content=images
                        ))
                else:
                    for node in link_nodes:
                        if node is not None:
                            flat_nodes.append(Node(
                                name=sender_name,
                                uin=str(sender_id),
                                content=[node]
                            ))
                if link_idx < len(normal_link_nodes) - 1:
                    flat_nodes.append(Node(
                        name=sender_name,
                        uin=str(sender_id),
                        content=[Plain(separator)]
                    ))
            if flat_nodes:
                try:
                    await self._send_nodes_packed_compat(event, flat_nodes)
                except Exception as e:
                    logger.warning(
                        f"[media_parser] 合并转发全部方案失败，改为拆开发送: {e}"
                    )
                    await self._send_nodes_unpacked_fallback(
                        event,
                        flat_nodes,
                        large_video_threshold_mb=large_video_threshold_mb,
                    )

        if large_media_link_nodes:
            await self.send_large_media_results(
                event,
                large_media_metadata,
                large_media_link_nodes,
                sender_name,
                sender_id,
                large_video_threshold_mb
            )

        if twitter_metadata:
            twitter_link_nodes = [meta['link_nodes'] for meta in twitter_metadata]
            if not await self._relay_twitter_pack_via_private(event, twitter_link_nodes):
                logger.warning("[media_parser] X/Twitter 私聊打包转群失败，改为拆开发送兜底")
                flat_nodes = []
                for link_nodes in twitter_link_nodes:
                    for node in link_nodes or []:
                        if node is not None:
                            flat_nodes.append(Node(
                                name=sender_name,
                                uin=str(sender_id),
                                content=[node],
                            ))
                await self._send_nodes_unpacked_fallback(
                    event,
                    flat_nodes,
                    large_video_threshold_mb=large_video_threshold_mb,
                    force_private_relay=True,
                )

    @staticmethod
    def _video_local_path(node: Any) -> str:
        if not isinstance(node, Video):
            return ""
        for attr in ("path", "file"):
            value = str(getattr(node, attr, "") or "").strip()
            if value.startswith("file:///"):
                value = value[8:]
            if value and os.path.exists(value):
                return value
        return ""

    @staticmethod
    def _extract_message_id(result: Any) -> str:
        if result is None:
            return ""
        if isinstance(result, (str, int)):
            return str(result).strip()
        if isinstance(result, dict):
            candidates = [
                result.get("message_id"),
                result.get("id"),
                result.get("data", {}).get("message_id") if isinstance(result.get("data"), dict) else None,
                result.get("data", {}).get("id") if isinstance(result.get("data"), dict) else None,
            ]
            for item in candidates:
                if item is not None and str(item).strip():
                    return str(item).strip()
        return ""

    @staticmethod
    def _extract_forward_id_from_result(result: Any) -> str:
        if not isinstance(result, dict):
            return ""
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        candidates = [
            result.get("forward_id"),
            result.get("res_id"),
            data.get("forward_id"),
            data.get("res_id"),
        ]
        for item in candidates:
            if item is not None and str(item).strip():
                return str(item).strip()
        return ""

    @staticmethod
    def _extract_forward_messages(result: Any) -> list:
        data = result.get("data") if isinstance(result, dict) and isinstance(result.get("data"), dict) else result
        if isinstance(data, dict):
            messages = data.get("messages")
            if isinstance(messages, list):
                return messages
            message = data.get("message")
            if isinstance(message, list):
                return message
        if isinstance(data, list):
            return data
        return []

    def _build_forward_node_variants_from_messages(self, messages: list) -> list:
        name_uin_nodes = []
        user_nickname_nodes = []
        for item in messages:
            if not isinstance(item, dict):
                continue
            node_data = item.get("data") if item.get("type") == "node" and isinstance(item.get("data"), dict) else {}
            source = node_data or item

            content = source.get("content")
            if content is None:
                content = source.get("message")
            if not self._message_has_payload(content):
                continue

            sender = source.get("sender") if isinstance(source.get("sender"), dict) else {}
            nickname = str(
                sender.get("nickname")
                or sender.get("card")
                or source.get("nickname")
                or source.get("name")
                or "流媒体解析"
            )
            user_id = (
                sender.get("user_id")
                or sender.get("uin")
                or source.get("user_id")
                or source.get("uin")
                or self.twitter_private_relay_user_id
                or 10000
            )

            name_uin_nodes.append({
                "type": "node",
                "data": {
                    "name": nickname,
                    "uin": str(user_id),
                    "content": content,
                },
            })
            user_nickname_nodes.append({
                "type": "node",
                "data": {
                    "user_id": str(user_id),
                    "nickname": nickname,
                    "content": content,
                },
            })
        return [
            ("user_id_nickname_content", user_nickname_nodes),
            ("name_uin_content", name_uin_nodes),
        ]

    async def _sent_forward_has_content(
        self,
        bot: Any,
        result: Any,
    ) -> Optional[bool]:
        forward_id = self._extract_forward_id_from_result(result)
        if not forward_id:
            message_id = self._extract_message_id(result)
            if message_id:
                forward_id = await self._extract_forward_id_from_msg(bot, message_id)
        if not forward_id:
            return None
        try:
            forward_payload = await bot.call_action("get_forward_msg", id=forward_id)
            messages = self._extract_forward_messages(forward_payload)
            if not messages:
                return False
            variants = self._build_forward_node_variants_from_messages(messages)
            return any(nodes for _, nodes in variants)
        except Exception as e:
            logger.debug(f"[media_parser] 校验群合并转发内容失败，跳过校验: {e}")
            return None

    async def _send_group_forward_with_node_variants(
        self,
        bot: Any,
        group_id: str,
        variants: list,
        log_context: str,
        warn_on_failure: bool = True,
    ) -> bool:
        gid = int(group_id) if str(group_id).isdigit() else group_id
        last_error = None
        for label, nodes in variants:
            if not nodes:
                continue
            attempts = [
                ("send_group_forward_msg", {"group_id": gid, "messages": nodes}),
                ("send_forward_msg", {"message_type": "group", "group_id": gid, "messages": nodes}),
            ]
            for action, params in attempts:
                try:
                    result = await bot.call_action(action, **params)
                    has_content = await self._sent_forward_has_content(bot, result)
                    if has_content is False:
                        logger.warning(
                            f"[media_parser] {log_context}接口成功但集合内容为空，"
                            f"继续尝试下一格式: {action}, variant={label}"
                        )
                        continue
                    logger.info(f"[media_parser] {log_context}成功: {action}, variant={label}, nodes={len(nodes)}")
                    return True
                except Exception as e:
                    last_error = e
                    logger.debug(f"[media_parser] {log_context}失败: {action}, variant={label}, {e}")
        if last_error and warn_on_failure:
            logger.warning(f"[media_parser] {log_context}全部失败: {last_error}")
        elif last_error:
            logger.debug(f"[media_parser] {log_context}全部失败: {last_error}")
        return False

    async def _send_private_messages_for_forward_nodes(
        self,
        bot: Any,
        relay_user: str,
        forward_nodes: list,
    ) -> List[str]:
        uid = int(relay_user) if str(relay_user).isdigit() else relay_user
        message_ids: List[str] = []
        for node in forward_nodes:
            if not isinstance(node, dict):
                continue
            data = node.get("data") if isinstance(node.get("data"), dict) else {}
            content = data.get("content")
            if content is None:
                content = data.get("message")
            if not self._message_has_payload(content):
                continue
            message = content if isinstance(content, list) else [content]
            try:
                result = await bot.call_action(
                    "send_private_msg",
                    user_id=uid,
                    message=message,
                )
                message_id = self._extract_message_id(result)
                if message_id:
                    message_ids.append(message_id)
            except Exception as e:
                logger.debug(f"[media_parser] X/Twitter 私聊中转单节点发送失败: {e}")
        return message_ids

    async def _build_forward_nodes_from_private_msgs(
        self,
        bot: Any,
        message_ids: List[str],
    ) -> list:
        nodes = []
        for mid in message_ids:
            try:
                msg = await bot.call_action(
                    "get_msg",
                    message_id=int(mid) if str(mid).isdigit() else mid,
                )
                data = msg.get("data") if isinstance(msg, dict) and isinstance(msg.get("data"), dict) else msg
                message = data.get("message") if isinstance(data, dict) else None
                sender = data.get("sender") if isinstance(data, dict) else None
                if not message:
                    continue
                nodes.append({
                    "type": "node",
                    "data": {
                        "sender": sender or {
                            "nickname": "流媒体解析",
                            "user_id": int(self.twitter_private_relay_user_id) if str(self.twitter_private_relay_user_id).isdigit() else self.twitter_private_relay_user_id,
                        },
                        "message": message,
                    },
                })
            except Exception as e:
                logger.debug(f"[media_parser] get_msg 重建私聊转发节点失败: mid={mid}, {e}")
        return nodes

    async def _send_group_forward_by_private_ids(
        self,
        bot: Any,
        group_id: str,
        message_ids: List[str],
    ) -> bool:
        rebuilt_nodes = await self._build_forward_nodes_from_private_msgs(bot, message_ids)
        id_nodes = [
            {"type": "node", "data": {"id": int(mid) if str(mid).isdigit() else mid}}
            for mid in message_ids
        ]
        variants = []
        variants.append(("private_message_id_nodes", id_nodes))
        if rebuilt_nodes:
            variants.append(("rebuilt_private_messages", rebuilt_nodes))
        if await self._send_group_forward_with_node_variants(
            bot,
            group_id,
            variants,
            "X/Twitter 群合并转发",
        ):
            return True
        return False

    async def _extract_forward_id_from_msg(
        self,
        bot: Any,
        message_id: str,
    ) -> str:
        try:
            msg = await bot.call_action(
                "get_msg",
                message_id=int(message_id) if str(message_id).isdigit() else message_id,
            )
            data = msg.get("data") if isinstance(msg, dict) and isinstance(msg.get("data"), dict) else msg
            message = data.get("message") if isinstance(data, dict) else None
            if isinstance(message, list):
                for seg in message:
                    if not isinstance(seg, dict):
                        continue
                    if seg.get("type") == "forward":
                        seg_data = seg.get("data") or {}
                        forward_id = (
                            seg_data.get("id")
                            or seg_data.get("res_id")
                            or seg_data.get("forward_id")
                        )
                        if forward_id:
                            return str(forward_id)
            if isinstance(message, str) and "forward" in message and "id=" in message:
                import re
                m = re.search(r"id=([^,\]]+)", message)
                if m:
                    return m.group(1).strip()
        except Exception as e:
            logger.debug(f"[media_parser] 提取私聊合并转发 forward_id 失败: {e}")
        return ""

    async def _send_group_forward_from_forward_id(
        self,
        bot: Any,
        group_id: str,
        forward_id: str,
    ) -> bool:
        if not forward_id:
            return False
        try:
            result = await bot.call_action("get_forward_msg", id=forward_id)
            messages = self._extract_forward_messages(result)
            if not messages:
                return False
            variants = self._build_forward_node_variants_from_messages(messages)
            if not any(nodes for _, nodes in variants):
                logger.debug("[media_parser] get_forward_msg 返回为空节点，跳过群合并转发")
                return False
            return await self._send_group_forward_with_node_variants(
                bot,
                group_id,
                variants,
                "X/Twitter 已通过 get_forward_msg 重建群合并转发",
                warn_on_failure=False,
            )
        except Exception as e:
            logger.debug(f"[media_parser] get_forward_msg 读取私聊集合失败: {e}")
        return False

    async def _send_private_forward_then_relay_to_group(
        self,
        bot: Any,
        group_id: str,
        relay_user: str,
        forward_nodes: list,
    ) -> bool:
        uid = int(relay_user) if str(relay_user).isdigit() else relay_user
        try:
            result = await bot.call_action(
                "send_private_forward_msg",
                user_id=uid,
                messages=forward_nodes,
            )
            result_forward_id = self._extract_forward_id_from_result(result)
            private_forward_msg_id = self._extract_message_id(result)
            logger.debug(
                f"[media_parser] X/Twitter 私聊打包消息返回 "
                f"message_id={private_forward_msg_id}, forward_id={result_forward_id}, raw={result}"
            )

            if result_forward_id and await self._send_group_forward_from_forward_id(
                bot,
                str(group_id),
                result_forward_id,
            ):
                return True
            if not private_forward_msg_id:
                return False
        except Exception as e:
            logger.debug(f"[media_parser] X/Twitter 私聊打包消息发送失败: {e}")
            return False

        forward_id = await self._extract_forward_id_from_msg(bot, str(private_forward_msg_id))
        if forward_id:
            if await self._send_group_forward_from_forward_id(bot, str(group_id), forward_id):
                return True
            logger.debug(f"[media_parser] X/Twitter 私聊合并转发 forward_id={forward_id} 重建转群失败")
        else:
            logger.debug("[media_parser] X/Twitter 私聊打包消息未提取到 forward_id")

        relay_message_ids = await self._send_private_messages_for_forward_nodes(
            bot,
            relay_user,
            forward_nodes,
        )
        if relay_message_ids and await self._send_group_forward_by_private_ids(
            bot,
            str(group_id),
            relay_message_ids,
        ):
            return True

        original_variants = self._build_forward_node_variants_from_messages(forward_nodes)
        if await self._send_group_forward_with_node_variants(
            bot,
            str(group_id),
            original_variants,
            "X/Twitter 使用原始节点群合并转发",
            warn_on_failure=False,
        ):
            return True

        logger.warning(
            "[media_parser] X/Twitter 私聊打包消息已发送，但转群失败；"
            "已跳过 forward_group_single_msg，避免接口成功但群内容为空"
        )
        return False

    async def _relay_twitter_pack_via_private(
        self,
        event: AstrMessageEvent,
        link_nodes_list: list,
    ) -> bool:
        """X/Twitter 结果先打包预发到指定私聊，再用同一组节点打包发到群。"""
        bot = getattr(event, "bot", None)
        relay_user = self.twitter_private_relay_user_id
        if bot is None or not relay_user:
            return False
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        if not group_id:
            return False

        forward_nodes = []
        try:
            for link_nodes in link_nodes_list:
                for node in link_nodes or []:
                    if node is None:
                        continue
                    segment = await self._component_to_private_segment(node)
                    if not segment:
                        continue
                    forward_nodes.append({
                        "type": "node",
                        "data": {
                            "name": "流媒体解析",
                            "uin": relay_user,
                            "content": [segment],
                        },
                    })
            if not forward_nodes:
                logger.warning("[media_parser] X/Twitter 未构建出私聊合并转发节点")
                return False
            ok = await self._send_private_forward_then_relay_to_group(
                bot,
                group_id,
                relay_user,
                forward_nodes,
            )
            if ok:
                logger.info(f"[media_parser] X/Twitter 私聊中转流程已完成，群合并转发已发送: {len(forward_nodes)} 节点")
            return ok
        except Exception as e:
            logger.debug(f"[media_parser] X/Twitter 私聊打包转群失败，降级原发送路径: {e}")
            return False

    async def _component_to_private_segment(self, node: Any) -> Optional[dict]:
        if isinstance(node, Plain):
            return await node.to_dict()
        if isinstance(node, Image):
            local_path = self._component_local_path(node)
            file_value = self._onebot_file_value(
                local_path or str(getattr(node, "file", "") or getattr(node, "url", "") or "").strip()
            )
            return {"type": "image", "data": {"file": file_value}} if file_value else None
        if isinstance(node, Video):
            local_path = self._component_local_path(node)
            file_value = self._onebot_file_value(
                local_path or str(getattr(node, "file", "") or getattr(node, "url", "") or "").strip()
            )
            return {"type": "video", "data": {"file": file_value}} if file_value else None
        try:
            return await node.to_dict()
        except Exception:
            try:
                return node.toDict()
            except Exception:
                return None

    async def _relay_media_component_via_private(
        self,
        event: AstrMessageEvent,
        node: Any,
    ) -> bool:
        """X/Twitter 图片和视频先私聊发送，再按私聊消息 ID 转发到群。"""
        if not isinstance(node, (Image, Video)):
            return False
        bot = getattr(event, "bot", None)
        if bot is None:
            return False
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        if not group_id:
            return False
        media_type = "image" if isinstance(node, Image) else "video"
        local_path = self._component_local_path(node)
        file_value = self._onebot_file_value(
            local_path or str(getattr(node, "file", "") or getattr(node, "url", "") or "").strip()
        )
        if not file_value:
            return False
        relay_user = self.twitter_private_relay_user_id
        if not relay_user:
            return False
        try:
            result = await bot.call_action(
                "send_private_msg",
                user_id=int(relay_user) if relay_user.isdigit() else relay_user,
                message=[{"type": media_type, "data": {"file": file_value}}],
            )
            message_id = ""
            if isinstance(result, dict):
                message_id = str(result.get("message_id") or result.get("data", {}).get("message_id") or "").strip()
            if not message_id:
                return False
            await bot.call_action(
                "send_group_forward_msg",
                group_id=int(group_id) if group_id.isdigit() else group_id,
                messages=[{"type": "node", "data": {"id": int(message_id) if message_id.isdigit() else message_id}}],
            )
            logger.info(f"[media_parser] X/Twitter 媒体已通过私聊中转转发到群: {media_type}")
            return True
        except Exception as e:
            logger.debug(f"[media_parser] X/Twitter 媒体私聊中转失败，降级原发送路径: {e}")
            return False

    async def _relay_group_file_via_private(
        self,
        event: AstrMessageEvent,
        file_path: str,
        file_name: str,
    ) -> bool:
        """群聊大视频先发给指定私聊用户，再尝试从私聊消息转发到目标群。"""
        bot = getattr(event, "bot", None)
        if bot is None or not file_path or not os.path.exists(file_path):
            return False
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        if not group_id:
            return False

        relay_user = self.twitter_private_relay_user_id
        if not relay_user:
            return False
        try:
            result = await bot.call_action(
                "send_private_msg",
                user_id=int(relay_user) if relay_user.isdigit() else relay_user,
                message=[{"type": "file", "data": {"file": self._onebot_file_value(file_path), "name": file_name}}],
            )
            message_id = ""
            if isinstance(result, dict):
                message_id = str(result.get("message_id") or result.get("data", {}).get("message_id") or "").strip()
            if not message_id:
                logger.debug("[media_parser] 私聊中转已发送，但未取得 message_id")
                return False

            await bot.call_action(
                "send_group_forward_msg",
                group_id=int(group_id) if group_id.isdigit() else group_id,
                messages=[{"type": "node", "data": {"id": int(message_id) if message_id.isdigit() else message_id}}],
            )
            logger.info(f"[media_parser] 大视频已通过私聊中转转发到群: {file_name}")
            return True
        except Exception as e:
            logger.debug(f"[media_parser] 私聊中转转发失败，降级原上传路径: {e}")
            return False

    async def _upload_file_native(
        self,
        event: AstrMessageEvent,
        file_path: str,
        file_name: str,
    ) -> bool:
        """优先使用 OneBot/NapCat 原生文件上传，减少 File 组件额外包装开销。"""
        bot = getattr(event, "bot", None)
        if bot is None:
            return False
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        try:
            if group_id:
                await bot.call_action(
                    "upload_group_file",
                    group_id=int(group_id) if group_id.isdigit() else group_id,
                    file=os.path.abspath(file_path),
                    name=file_name,
                )
            else:
                user_id = str(event.get_sender_id() or "").strip()
                if not user_id:
                    return False
                await bot.call_action(
                    "upload_private_file",
                    user_id=int(user_id) if user_id.isdigit() else user_id,
                    file=os.path.abspath(file_path),
                    name=file_name,
                )
            logger.info(f"[media_parser] 视频文件已通过原生接口上传: {file_name}")
            return True
        except Exception as e:
            logger.debug(f"[media_parser] 原生文件上传失败，降级 File 组件: {e}")
            return False

    async def _send_large_video_file(
        self,
        event: AstrMessageEvent,
        file_path: str,
    ) -> bool:
        """将超过阈值的视频按文件发送。"""
        if not file_path or not os.path.exists(file_path):
            return False
        try:
            file_name = os.path.basename(file_path) or "video.mp4"
            if await self._upload_file_native(event, file_path, file_name):
                return True
            await event.send(event.chain_result([File(name=file_name, file=file_path)]))
            logger.info(f"[media_parser] 大视频已按文件发送: {file_name}")
            return True
        except Exception as e:
            logger.warning(f"[media_parser] 大视频按文件发送失败，降级为视频消息: {e}")
            return False

    async def _send_large_media_node(
        self,
        event: AstrMessageEvent,
        node: Any,
        video_files: Optional[List[str]] = None,
    ) -> None:
        if isinstance(node, Video):
            local_path = self._video_local_path(node)
            if not local_path and video_files:
                for candidate in video_files:
                    if candidate and os.path.exists(candidate):
                        local_path = candidate
                        break
            if local_path and await self._send_large_video_file(event, local_path):
                return
        try:
            await event.send(event.chain_result([node]))
        except Exception as e:
            logger.warning(f"发送大媒体节点失败: {e}")
            if isinstance(node, Video):
                try:
                    await event.send(event.plain_result("视频发送失败：文件发送和视频消息发送均失败。"))
                except Exception:
                    pass

    async def send_large_media_results(
        self,
        event: AstrMessageEvent,
        metadata: list,
        link_nodes_list: list,
        sender_name: str,
        sender_id: Any,
        large_video_threshold_mb: float = 0.0
    ):
        """发送大媒体结果（单独发送）

        Args:
            event: 消息事件对象
            metadata: 元数据列表
            link_nodes_list: 链接节点列表
            sender_name: 发送者名称
            sender_id: 发送者ID
            large_video_threshold_mb: 大视频阈值(MB)
        """
        threshold_mb = (
            int(large_video_threshold_mb)
            if large_video_threshold_mb > 0
            else 50
        )
        notice_text = (
            f"⚠️ 链接中包含超过{threshold_mb}MB的视频时"
            f"将按文件发送"
        )
        await event.send(event.plain_result(notice_text))
        for link_idx, link_nodes in enumerate(link_nodes_list):
            meta = metadata[link_idx] if link_idx < len(metadata) and isinstance(metadata[link_idx], dict) else {}
            video_files = meta.get("video_files") or []
            for node in link_nodes:
                if node is not None:
                    await self._send_large_media_node(event, node, video_files)

    async def send_unpacked_results(
        self,
        event: AstrMessageEvent,
        all_link_nodes: list,
        link_metadata: Optional[List[dict]] = None,
        *,
        quote_user_message: bool = False,
        quote_message_id: str = "",
        large_video_threshold_mb: float = 0.0,
        force_private_relay: bool = False,
    ) -> None:
        """发送非打包的结果（独立发送）

        Args:
            event: 消息事件对象
            all_link_nodes: 所有链接节点列表
            link_metadata: 每条链接的构建辅助信息
            quote_user_message: 是否引用对应的用户消息
            quote_message_id: 被引用的用户消息 ID
        """
        quote_message_id = str(quote_message_id or "").strip()
        if link_metadata and not force_private_relay:
            twitter_pairs = [
                (idx, meta) for idx, meta in enumerate(link_metadata)
                if self._is_twitter_meta(meta) and idx < len(all_link_nodes)
            ]
            if twitter_pairs:
                twitter_nodes = [all_link_nodes[idx] for idx, _ in twitter_pairs]
                if await self._relay_twitter_pack_via_private(event, twitter_nodes):
                    twitter_indexes = {idx for idx, _ in twitter_pairs}
                    all_link_nodes = [nodes for idx, nodes in enumerate(all_link_nodes) if idx not in twitter_indexes]
                    link_metadata = [meta for idx, meta in enumerate(link_metadata) if idx not in twitter_indexes]
                else:
                    logger.warning("[media_parser] X/Twitter 私聊打包转群失败，保留原节点走拆开发送兜底")
        for link_idx, link_nodes in enumerate(all_link_nodes):
            meta = self._metadata_for_link(link_metadata, link_idx)
            metadata_text_node = meta.get("metadata_text_node")
            if is_pure_image_gallery(link_nodes):
                texts = [
                    node for node in link_nodes
                    if isinstance(node, Plain)
                ]
                images = [
                    node for node in link_nodes
                    if isinstance(node, Image)
                ]
                for text in texts:
                    await self._send_single_node(
                        event,
                        text,
                        video_files=meta.get("video_files") or [],
                        large_video_threshold_mb=large_video_threshold_mb,
                        force_private_relay=force_private_relay or self._is_twitter_meta(meta),
                        quote_message_id=(
                            quote_message_id
                            if quote_user_message and text is metadata_text_node
                            else ""
                        ),
                    )
                if images:
                    await event.send(event.chain_result(images))
            else:
                for node in link_nodes:
                    if node is not None:
                        try:
                            await self._send_single_node(
                                event,
                                node,
                                video_files=meta.get("video_files") or [],
                                large_video_threshold_mb=large_video_threshold_mb,
                                force_private_relay=force_private_relay or self._is_twitter_meta(meta),
                                quote_message_id=(
                                    quote_message_id
                                    if (
                                        quote_user_message and
                                        node is metadata_text_node
                                    )
                                    else ""
                                ),
                            )
                        except Exception as e:
                            logger.warning(f"发送节点失败: {e}")
