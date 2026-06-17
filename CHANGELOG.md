# v1.2.4-local-douyin-watermark0

- 抖音视频源选择改为优先构造 `watermark=0` 无水印播放接口。
- 过滤明显水印地址标记，如 `playwm`、`watermark=1`、`wm=1`。
- 页面返回的 CDN 仅作为无水印接口后的后备候选。

# v1.2.3-local-douyin-no-watermark

- 调整抖音视频候选地址顺序，优先使用无水印播放地址。
- 移除优先使用 download_addr 的逻辑，避免下载到带抖音水印的视频。

# v1.2.2-local-douyin-fix

- 修复部分抖音视频媒体下载失败：优先使用页面返回的真实 CDN 播放地址，补充 download_addr/bit_rate 候选。
- 抖音下载请求头增强：移动端 UA、Douyin Referer/Origin、identity 编码和 Range 兜底。

