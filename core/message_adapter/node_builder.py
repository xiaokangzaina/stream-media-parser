"""消息节点构建器，将解析结果转换为可发送消息节点。"""
import os
from typing import Dict, Any, List, Optional, Union

from ..logger import logger

from astrbot.api.message_components import Plain, Image, Video

from ..downloader.utils import strip_media_prefixes
from ..types import BuildAllNodesResult, LinkBuildMeta


TEXT_SECTION_SEPARATOR = "-------------------------------------"


def _resolve_output_flag(
    metadata: Dict[str, Any],
    key: str,
    default: bool
) -> bool:
    value = metadata.get(key)
    if value is None:
        return bool(default)
    return bool(value)


def _append_media_skip_summary(text_parts: List[str], metadata: Dict[str, Any]) -> None:
    """将媒体跳过统计和逐项原因追加到文本节点。"""
    video_reasons = metadata.get('video_skip_reasons', []) or []
    image_reasons = metadata.get('image_skip_reasons', []) or []
    video_count = metadata.get('video_count', len(metadata.get('video_urls', [])))
    image_count = metadata.get('image_count', len(metadata.get('image_urls', [])))
    skipped_videos = [
        (idx + 1, reason)
        for idx, reason in enumerate(video_reasons)
        if reason
    ]
    skipped_images = [
        (idx + 1, reason)
        for idx, reason in enumerate(image_reasons)
        if reason
    ]
    if not skipped_videos and not skipped_images:
        return

    summary_parts = []
    if video_count:
        summary_parts.append(f"视频 {len(skipped_videos)}/{video_count}")
    if image_count:
        summary_parts.append(f"图片 {len(skipped_images)}/{image_count}")
    if summary_parts:
        text_parts.append(f"媒体跳过：{', '.join(summary_parts)}")

    for idx, reason in skipped_videos[:5]:
        text_parts.append(f"  视频[{idx}]：{reason}")
    for idx, reason in skipped_images[:5]:
        text_parts.append(f"  图片[{idx}]：{reason}")


def _mark_media_failure(
    metadata: Dict[str, Any],
    kind: str,
    index: int,
    reason: str
) -> None:
    """节点构建失败时回填跳过原因，供文本节点或调试使用。"""
    key = 'video_skip_reasons' if kind == 'video' else 'image_skip_reasons'
    modes_key = 'video_modes' if kind == 'video' else 'image_modes'
    count_key = 'failed_video_count' if kind == 'video' else 'failed_image_count'
    reasons = metadata.setdefault(key, [])
    while len(reasons) <= index:
        reasons.append(None)
    if not reasons[index]:
        reasons[index] = reason
    modes = metadata.setdefault(modes_key, [])
    while len(modes) <= index:
        modes.append('skip')
    modes[index] = 'skip'
    try:
        metadata[count_key] = int(metadata.get(count_key, 0) or 0) + 1
    except (TypeError, ValueError):
        metadata[count_key] = 1


def _translated_text(metadata: Dict[str, Any], field: str) -> str:
    translated_fields = metadata.get("_translated_fields")
    if isinstance(translated_fields, dict):
        value = str(translated_fields.get(field) or "").strip()
        if value:
            return value
    return ""



def build_media_nodes(
    metadata: Dict[str, Any],
    use_local_files: bool = False,
    enable_rich_media: bool = True
) -> List[Union[Image, Video]]:
    """构建媒体节点

    Args:
        metadata: 元数据字典
        use_local_files: 是否使用本地文件
        enable_rich_media: 是否构建富媒体节点

    Returns:
        媒体节点列表（Image或Video节点）
    """
    nodes = []
    url = metadata.get('url', '')

    if not enable_rich_media:
        logger.debug(f"富媒体输出已关闭，跳过媒体节点: {url}")
        return nodes
    
    if metadata.get('exceeds_max_size'):
        logger.debug(f"媒体超过大小限制，跳过节点构建: {url}")
        return nodes
    
    has_valid_media = metadata.get('has_valid_media')
    if has_valid_media is None:
        logger.warning(f"元数据中has_valid_media字段为None，视为False: {url}")
        has_valid_media = False
    
    if has_valid_media is False:
        logger.debug(f"媒体无效，跳过节点构建: {url}")
        return nodes
    
    video_urls = metadata.get('video_urls', [])
    image_urls = metadata.get('image_urls', [])
    file_paths = metadata.get('file_paths', [])
    video_modes = metadata.get('video_modes') or []
    image_modes = metadata.get('image_modes') or []
    
    logger.debug(
        f"构建媒体节点: {url}, "
        f"视频: {len(video_urls)}, 图片: {len(image_urls)}, "
        f"文件路径: {len(file_paths)}, 使用本地文件: {use_local_files}"
    )
    
    if not video_urls and not image_urls and not file_paths:
        logger.debug(f"无媒体内容，跳过节点构建: {url}")
        return nodes
    
    file_idx = 0
    
    for idx, url_list in enumerate(video_urls):
        mode = video_modes[idx] if idx < len(video_modes) else (
            'local' if use_local_files else 'direct'
        )
        if mode == 'skip':
            file_idx += 1
            continue
        if not url_list or not isinstance(url_list, list):
            file_idx += 1
            continue
        
        video_url = url_list[0] if url_list else None
        if not video_url:
            file_idx += 1
            continue
        
        if mode == 'local' and file_idx < len(file_paths) and file_paths[file_idx] and os.path.exists(file_paths[file_idx]):
            try:
                nodes.append(Video.fromFileSystem(file_paths[file_idx]))
            except Exception as e:
                logger.warning(f"构建视频节点失败: {file_paths[file_idx]}, 错误: {e}")
                _mark_media_failure(metadata, 'video', idx, f"构建本地视频节点失败: {e}")
        elif mode == 'local':
            _mark_media_failure(metadata, 'video', idx, "本地视频文件不存在或不可访问")
        else:
            actual_video_url = strip_media_prefixes(video_url)
            try:
                nodes.append(Video.fromURL(actual_video_url))
            except Exception as e:
                logger.warning(f"构建视频节点失败: {actual_video_url}, 错误: {e}")
                _mark_media_failure(metadata, 'video', idx, f"构建视频URL节点失败: {e}")
        
        file_idx += 1
    
    for image_idx, url_list in enumerate(image_urls):
        mode = image_modes[image_idx] if image_idx < len(image_modes) else (
            'local' if use_local_files else 'direct'
        )
        if mode == 'skip':
            file_idx += 1
            continue
        if not url_list or not isinstance(url_list, list):
            file_idx += 1
            continue
        
        image_url = url_list[0] if url_list else None
        if not image_url:
            file_idx += 1
            continue
        
        if mode == 'local' and file_idx < len(file_paths) and file_paths[file_idx]:
            try:
                nodes.append(Image.fromFileSystem(file_paths[file_idx]))
            except Exception as e:
                logger.warning(f"构建图片节点失败: {file_paths[file_idx]}, 错误: {e}")
                _mark_media_failure(metadata, 'image', image_idx, f"构建本地图片节点失败: {e}")
        elif mode == 'local':
            _mark_media_failure(metadata, 'image', image_idx, "本地图片文件不存在或不可访问")
        else:
            try:
                nodes.append(Image.fromURL(image_url))
            except Exception as e:
                logger.warning(f"构建图片节点失败: {image_url}, 错误: {e}")
                _mark_media_failure(metadata, 'image', image_idx, f"构建图片URL节点失败: {e}")
        
        file_idx += 1
    
    logger.debug(f"构建媒体节点完成: {url}, 共 {len(nodes)} 个节点")
    return nodes


def build_nodes_for_link(
    metadata: Dict[str, Any],
    use_local_files: bool = False,
    max_video_size_mb: float = 0.0,
    enable_text_metadata: bool = True,
    enable_rich_media: bool = True
) -> List[Union[Plain, Image, Video]]:
    """构建单个链接的节点列表

    Args:
        metadata: 元数据字典
        use_local_files: 是否使用本地文件
        max_video_size_mb: 最大允许的视频大小(MB)，用于显示详细的错误信息
        enable_text_metadata: 是否发送图文文本消息
        enable_rich_media: 是否发送图片/视频

    Returns:
        节点列表（Plain、Image、Video对象）
    """
    nodes, _ = _build_node_parts_for_link(
        metadata,
        use_local_files,
        max_video_size_mb,
        enable_text_metadata,
        enable_rich_media,
    )
    return nodes


def _build_node_parts_for_link(
    metadata: Dict[str, Any],
    use_local_files: bool = False,
    max_video_size_mb: float = 0.0,
    enable_text_metadata: bool = True,
    enable_rich_media: bool = True
) -> tuple[List[Union[Plain, Image, Video]], Optional[Plain]]:
    nodes: List[Union[Plain, Image, Video]] = []
    effective_text_metadata = _resolve_output_flag(
        metadata,
        "_enable_text_metadata",
        enable_text_metadata,
    )
    effective_rich_media = _resolve_output_flag(
        metadata,
        "_enable_rich_media",
        enable_rich_media,
    )

    metadata_text_node: Optional[Plain] = None
    if effective_text_metadata:
        text_parts: List[str] = []
        title = str(metadata.get("title") or "").strip()
        author = str(metadata.get("author") or "").strip()
        desc = str(metadata.get("desc") or "").strip()
        timestamp = str(metadata.get("timestamp") or "").strip()
        source_url = str(metadata.get("url") or "").strip()

        if title:
            text_parts.append(f"标题：{title}")
        if author:
            text_parts.append(f"作者：{author}")
        if timestamp:
            text_parts.append(f"时间：{timestamp}")
        if desc:
            text_parts.append(desc)
        if source_url:
            text_parts.append(f"链接：{source_url}")
        _append_media_skip_summary(text_parts, metadata)

        if text_parts:
            metadata_text_node = Plain("\n".join(text_parts))
            nodes.append(metadata_text_node)

    media_nodes = build_media_nodes(
        metadata,
        use_local_files,
        effective_rich_media,
    )
    nodes.extend(media_nodes)

    return nodes, metadata_text_node


def is_pure_image_gallery(nodes: List[Union[Plain, Image, Video]]) -> bool:
    """判断节点列表是否是纯图片图集

    Args:
        nodes: 节点列表

    Returns:
        是否为纯图片图集
    """
    has_video = False
    has_image = False
    has_text = False
    for node in nodes:
        if isinstance(node, Video):
            has_video = True
            break
        elif isinstance(node, Image):
            has_image = True
        elif isinstance(node, Plain):
            text = str(getattr(node, "text", "") or getattr(node, "message", "") or "").strip()
            if "标题：" in text or "价格：" in text or "链接：" in text:
                has_text = True
    # 闲鱼商品纯图也必须把标题/价格文本一起纳入普通打包流程，
    # 避免只把图片作为图集节点发送。
    return has_image and not has_video and not has_text


def summarize_node_counts(
    all_link_nodes: List[List[Union[Plain, Image, Video]]]
) -> Dict[str, int]:
    """统计最终可发送节点数量，用于条件打包判定。"""
    image_count = 0
    video_count = 0
    node_count = 0

    for link_nodes in all_link_nodes:
        for node in link_nodes:
            if node is None:
                continue
            node_count += 1
            if isinstance(node, Image):
                image_count += 1
            elif isinstance(node, Video):
                video_count += 1

    return {
        "image_count": image_count,
        "video_count": video_count,
        "node_count": node_count,
    }


def build_all_nodes(
    metadata_list: List[Dict[str, Any]],
    pack_mode: Any,
    large_video_threshold_mb: float = 0.0,
    max_video_size_mb: float = 0.0,
    enable_text_metadata: bool = True,
    enable_rich_media: bool = True
) -> BuildAllNodesResult:
    """构建所有链接的节点，处理消息打包逻辑

    Args:
        metadata_list: 元数据列表
        pack_mode: 打包模式，仅用于日志
        large_video_threshold_mb: 大视频阈值(MB)
        max_video_size_mb: 最大允许的视频大小(MB)，用于显示错误信息
        enable_text_metadata: 是否发送图文文本消息
        enable_rich_media: 是否发送图片/视频

    Returns:
        BuildAllNodesResult 命名元组
    """
    all_link_nodes = []
    link_metadata = []
    temp_files = []
    video_files = []
    
    logger.debug(f"开始构建所有节点，元数据数量: {len(metadata_list)}, 打包模式: {pack_mode}")
    
    for idx, metadata in enumerate(metadata_list):
        url = metadata.get('url', '')
        max_video_size = metadata.get('max_video_size_mb')
        exceeds_max_size = metadata.get('exceeds_max_size', False)
        is_large_media = False
        # 仅当管理员显式配置 large_video_threshold_mb > 0 时才分流大媒体；
        # 默认不因 Twitter 视频大小而拆分，保持标题/视频进入同一个打包流程。
        if large_video_threshold_mb > 0 and max_video_size is not None and not exceeds_max_size:
            if max_video_size > large_video_threshold_mb:
                is_large_media = True
        
        use_local_files = metadata.get('use_local_files', False)
        
        logger.debug(
            f"构建节点[{idx}]: {url}, "
            f"大媒体: {is_large_media}, 使用本地文件: {use_local_files}"
        )
        
        link_nodes, metadata_text_node = _build_node_parts_for_link(
            metadata,
            use_local_files,
            max_video_size_mb,
            enable_text_metadata,
            enable_rich_media,
        )
        
        logger.debug(f"节点构建完成[{idx}]: {url}, 节点数量: {len(link_nodes)}")
        
        link_file_paths = metadata.get('file_paths', [])
        link_video_files = []
        link_temp_files = []
        
        video_urls = metadata.get('video_urls', [])
        video_count = len(video_urls)
        video_modes = metadata.get('video_modes') or []
        image_modes = metadata.get('image_modes') or []

        for fp_idx, file_path in enumerate(link_file_paths):
            if not file_path:
                continue
            if fp_idx < video_count:
                mode = video_modes[fp_idx] if fp_idx < len(video_modes) else ''
                if mode == 'local':
                    link_video_files.append(file_path)
                    video_files.append(file_path)
            else:
                img_idx = fp_idx - video_count
                mode = image_modes[img_idx] if img_idx < len(image_modes) else ''
                if mode == 'local':
                    link_temp_files.append(file_path)
                    temp_files.append(file_path)
        
        if link_nodes:
            all_link_nodes.append(link_nodes)
            link_metadata.append(LinkBuildMeta(
                metadata_index=idx,
                link_nodes=link_nodes,
                is_large_media=is_large_media,
                is_normal=not is_large_media,
                video_files=link_video_files,
                temp_files=link_temp_files,
                platform=str(metadata.get('platform') or ''),
                parser_name=str(metadata.get('parser_name') or ''),
                metadata_text_node=metadata_text_node,
            ))
        else:
            logger.debug(f"节点为空，跳过发送队列: {url}")
    
    logger.debug(
        f"所有节点构建完成: "
        f"链接节点: {len(all_link_nodes)}, "
        f"临时文件: {len(temp_files)}, "
        f"视频文件: {len(video_files)}"
    )
    
    return BuildAllNodesResult(all_link_nodes, link_metadata, temp_files, video_files)


