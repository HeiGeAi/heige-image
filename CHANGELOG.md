# Changelog

## Unreleased

### Fixed

- 批量生成和编辑会在提交前检查全部提示词、比例、尺寸和模型选项，错误提示标出任务序号。编辑还会逐张解码参考图，拒绝用其他任务的输出作为输入，避免并发改写。

- 生成与编辑在回包中断、读写超时或收到 HTTP 500、502、504 时标记「结果待确认」。这类任务不再自动重试，也不参加整批重跑。连接建立前失败、HTTP 429 和 503 保留原有退避策略。
- 生成或编辑请求成功后，暂时性下载错误与写入错误只重试原结果。校验、下载和落盘失败不再进入批级重跑。批量错误会保留服务端返回的请求 ID。

## 2.1.0

### Added

- 默认模型升级为 `gpt-image-2.6-sunburst`，新增 `gpt-image-2.6-flare`、`gpt-image-2.5-sunburst` / `2.5-flare` 能力识别（`scripts/model_profiles.py`）。已知模型不支持的能力在发请求前拦截，未知中转别名照旧放行。
- 动态 GIF 输出：`gen.py` / `edit.py` 新增 `--output-format gif`、`--frame-count`（2～16，默认 9）、`--frame-duration-ms`（20～2000，默认 200）。仅 `gpt-image-2.6-*` 支持，文生与图生两条路都通。
- GIF 帧尺寸按官方拼图预算自动推导：512×512 支持 2～16 帧，768×768 最多 12 帧，1024×1024 放不下；脚本在付费请求前拦截超限组合。
- 新增 `--size WxH` 自定义像素尺寸（2.5 / 2.6）、`--quality low|medium|high|xhigh|max|auto`、`--complexity low|medium|high`（仅 2.6）。
- 批量任务支持逐项 `output_format` / `frame_count` / `frame_duration_ms` / `quality` / `complexity` / `size`，整批参数在首个付费请求前校验完。

### Changed

- 输出产物不再限 PNG：新增完整 GIF 容器校验（GIF87a/89a、帧数、每帧尺寸、每帧时长、trailer、无尾随数据、Pillow 全帧解码），输出扩展名按格式校验。
- 合并本机正本 `references/style-library.md` 中远端缺失的两节：0 问问黑哥官方品牌画风、11 小红书手账风。

## 2.0.1

### Fixed

- 输出路径校验不再误拒符号链接父目录，macOS 的 /tmp、/var 下 -o 输出恢复可用（父目录解析为真实路径落盘，最终落点文件仍为 symlink 时依旧拒绝）。
- gen.py / edit.py 的 200 响应解析加防护：响应体非 JSON 或 data 为空/结构异常时统一返回失败信息，不再裸抛 traceback。
- 重试循环覆盖全部 httpx 网络异常（ReadError、RemoteProtocolError、DecodeError 等），批量模式下不再被单任务连接重置中断整批。
- 图片下载 URL 加 SSRF 防护：仅允许 https，拒绝字面内网地址与本机名。
- 日志打印下载 URL 时剥离 query 与 fragment，签名取图凭证不再落入会话或 CI 日志。

## 2.0.0

- 去掉固定画风预设，改为需求驱动：用户指定 > 配套文件推断 > 风格库默认三级决策链。
- 内置设计总监 agent（references/design-director.md）：出图前产《设计方案》，出图后按方案逐项验收，含无 Agent 工具环境的降级跑法。
- 新增风格库 references/style-library.md，十个风格词条备好 prompt 词汇与禁忌项，原粘土 3D 签名降为普通词条。
- 删除 references/heige-visual-signature.md，决策矩阵与反 AI 体检去品牌化。
- 模板默认色板换中性编辑黑，新增 custom 色板位供设计方案填入；修正注释中失实的「render.py 注入」说法。
- 三桶比例表修正：2.35:1 换成脚本实际支持的 5:4。

## 1.1.1

- 对 API 图片启用 20 MiB 流式上限，并验证完整 PNG 容器、CRC 与像素流。
- 在任何付费请求前拒绝 JPEG 扩展名错配、输出 symlink 及父目录 symlink，写入时再次校验并保留原子替换。
- CI 增加真实 Chromium 版式渲染与 2160×2880 PNG 门禁。
