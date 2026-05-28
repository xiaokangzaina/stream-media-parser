"""消息发送封装，统一不同会话场景下的发送行为。"""
import os
from typing import Any, List, Optional

from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import Nodes, Plain, Image, Video, File, Node, Reply

from .node_builder import is_pure_image_gallery
from ..logger import logger


class MessageSender:

    """消息发送器，封装统一的私聊/群聊发送接口。"""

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
    ) -> None:
        # 未打包模式下 Video 也走大视频兜底，避免本地视频超过平台 sendMsg 阈值后失败。
        if isinstance(node, Video):
            local_path = self._video_local_path(node)
            candidates = []
            if local_path:
                candidates.append(local_path)
            candidates.extend([p for p in (video_files or []) if p and p not in candidates])
            for file_path in candidates:
                if await self._send_large_video_file(event, file_path):
                    return

        content = []
        if quote_message_id:
            content.append(Reply(id=quote_message_id))
        content.append(node)
        try:
            await event.send(event.chain_result(content))
            return
        except Exception:
            if not isinstance(node, Video):
                raise

        # Video 段发送失败后再次尝试文件兜底。
        local_path = self._video_local_path(node)
        candidates = []
        if local_path:
            candidates.append(local_path)
        candidates.extend([p for p in (video_files or []) if p and p not in candidates])
        for file_path in candidates:
            if await self._send_large_video_file(event, file_path):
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

        私聊沿用 AstrBot 原生发送；群聊若原生 send_group_forward_msg 失败，
        继续尝试 NapCat/OneBot 常见兼容 action，仍保持 Nodes 打包发送，
        不拆分为普通消息。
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

        group_ids = [group_id]
        if group_id.isdigit():
            group_ids.append(int(group_id))

        # 已确认 nodes 参数会返回“未指定消息内容”，所以只使用标准 messages 参数。
        message_variants = [
            ("onebot_name_uin_nodes", onebot_name_uin_nodes),
            ("onebot_user_nickname_nodes", onebot_user_nickname_nodes),
            ("astrbot_messages", astrbot_messages),
            ("sender_nodes", sender_nodes),
        ]
        last_error = None
        attempts = []
        for gid in group_ids:
            for label, msgs in message_variants:
                attempts.append(("send_group_forward_msg", label, {"group_id": gid, "messages": msgs}))
                attempts.append(("send_forward_msg", label, {"message_type": "group", "group_id": gid, "messages": msgs}))

        for action, label, params in attempts:
            try:
                await bot.call_action(action, **params)
                logger.info(f"[media_parser] 群聊合并转发兼容发送成功: {action}, variant={label}")
                return
            except Exception as compat_e:
                last_error = compat_e
                logger.warning(f"[media_parser] 群聊合并转发兼容发送失败: {action}, variant={label}, 错误: {compat_e}")

        raise last_error

    async def _send_nodes_unpacked_fallback(
        self,
        event: AstrMessageEvent,
        flat_nodes: List[Node],
    ) -> None:
        """合并转发失败后拆开发送；Video 优先按文件/群文件兜底。"""
        separator = "-------------------------------------"
        for node_idx, forward_node in enumerate(flat_nodes):
            content = list(getattr(forward_node, "content", None) or [])
            if not content:
                continue
            for comp in content:
                if comp is None:
                    continue
                try:
                    await self._send_single_node(event, comp)
                except Exception as e:
                    logger.warning(
                        f"[media_parser] 合并转发失败后拆开发送节点失败: {e}"
                    )
            if node_idx < len(flat_nodes) - 1:
                try:
                    await event.send(event.plain_result(separator))
                except Exception as e:
                    logger.warning(f"[media_parser] 拆开发送分隔符失败: {e}")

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
        normal_metadata = [
            meta for meta in link_metadata if meta.get('is_normal', True)
        ]
        large_media_metadata = [
            meta for meta in link_metadata if meta.get('is_large_media', False)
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
                    await self._send_nodes_unpacked_fallback(event, flat_nodes)

        if large_media_link_nodes:
            await self.send_large_media_results(
                event,
                large_media_metadata,
                large_media_link_nodes,
                sender_name,
                sender_id,
                large_video_threshold_mb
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

    async def _send_large_video_file(
        self,
        event: AstrMessageEvent,
        file_path: str,
    ) -> bool:
        if not file_path or not os.path.exists(file_path):
            return False

        abs_path = os.path.abspath(file_path)
        file_name = os.path.basename(abs_path)

        # 1. AstrBot 标准 File 组件，适配多数平台。
        try:
            await event.send(event.chain_result([
                File(name=file_name, file=abs_path)
            ]))
            logger.info(f"[media_parser] 大视频已按文件发送: {abs_path}")
            return True
        except Exception as e:
            logger.warning(
                f"[media_parser] 大视频 File 组件发送失败: {abs_path}, 错误: {e}"
            )

        # 2. aiocqhttp/NapCat 群聊兜底：直接调用 upload_group_file。
        bot = getattr(event, "bot", None)
        try:
            platform = event.get_platform_name()
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            platform = ""
            group_id = ""

        if platform == "aiocqhttp" and group_id and bot is not None:
            group_ids = [group_id]
            if group_id.isdigit():
                group_ids.append(int(group_id))
            path_variants = [abs_path, abs_path.replace("\\", "/")]
            last_error = None
            for gid in group_ids:
                for upload_path in path_variants:
                    try:
                        await bot.call_action(
                            "upload_group_file",
                            group_id=gid,
                            file=upload_path,
                            name=file_name,
                        )
                        logger.info(
                            f"[media_parser] 大视频已通过 upload_group_file 发送: {upload_path}"
                        )
                        return True
                    except Exception as upload_e:
                        last_error = upload_e
                        logger.warning(
                            f"[media_parser] upload_group_file 发送失败: "
                            f"group={gid}, file={upload_path}, 错误: {upload_e}"
                        )
            if last_error:
                logger.warning(f"[media_parser] 大视频 OneBot 文件兜底失败: {last_error}")

        return False

    async def _send_large_media_node(
        self,
        event: AstrMessageEvent,
        node: Any,
        video_files: Optional[List[str]] = None,
    ) -> None:
        # 大视频优先按文件发送，避免 NapCat/NTQQ sendMsg 发送 Video 超时。
        if isinstance(node, Video):
            local_path = self._video_local_path(node)
            candidates = []
            if local_path:
                candidates.append(local_path)
            candidates.extend([p for p in (video_files or []) if p and p not in candidates])
            for file_path in candidates:
                if await self._send_large_video_file(event, file_path):
                    return
        try:
            await event.send(event.chain_result([node]))
        except Exception as e:
            logger.warning(f"发送大媒体节点失败: {e}")
            if isinstance(node, Video):
                local_path = self._video_local_path(node)
                candidates = []
                if local_path:
                    candidates.append(local_path)
                candidates.extend([p for p in (video_files or []) if p and p not in candidates])
                for file_path in candidates:
                    if await self._send_large_video_file(event, file_path):
                        return
                try:
                    await event.send(event.plain_result("大视频发送失败：视频消息和文件兜底均未成功，请检查 QQ/NapCat 文件发送限制。"))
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
        separator = "-------------------------------------"
        threshold_mb = (
            int(large_video_threshold_mb)
            if large_video_threshold_mb > 0
            else 50
        )
        notice_text = (
            f"⚠️ 链接中包含超过{threshold_mb}MB的视频时"
            f"将单独发送所有媒体"
        )
        await event.send(event.plain_result(notice_text))
        for link_idx, link_nodes in enumerate(link_nodes_list):
            meta = metadata[link_idx] if link_idx < len(metadata) and isinstance(metadata[link_idx], dict) else {}
            video_files = meta.get("video_files") or []
            for node in link_nodes:
                if node is not None:
                    await self._send_large_media_node(event, node, video_files)
            if link_idx < len(link_nodes_list) - 1:
                try:
                    await event.send(event.plain_result(separator))
                except Exception as e:
                    logger.warning(f"发送分隔符失败: {e}")

    async def send_unpacked_results(
        self,
        event: AstrMessageEvent,
        all_link_nodes: list,
        link_metadata: Optional[List[dict]] = None,
        *,
        quote_user_message: bool = False,
        quote_message_id: str = "",
    ) -> None:
        """发送非打包的结果（独立发送）

        Args:
            event: 消息事件对象
            all_link_nodes: 所有链接节点列表
            link_metadata: 每条链接的构建辅助信息
            quote_user_message: 是否引用对应的用户消息
            quote_message_id: 被引用的用户消息 ID
        """
        separator = "-------------------------------------"
        quote_message_id = str(quote_message_id or "").strip()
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
            if link_idx < len(all_link_nodes) - 1:
                await event.send(event.plain_result(separator))


