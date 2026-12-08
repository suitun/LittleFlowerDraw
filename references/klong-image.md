# Klong Image 接入参考

本文件是接入「小恐龙 API」时的内部参考，不包含密钥、运行时脚本或上游完整源码。

- 官方文档：<https://docs.klong.lat/docs/image/gpt-image-2>
- 请求规则：<https://docs.klong.lat/docs/image/openai-parameters>
- 参考 Skill：<https://github.com/yukkcat/klong-skills/tree/main/skills/klong-image>
- 参考 Skill 使用 MIT 许可证，本文件只保留与小花绘有关的接口结论。
- 说明：模型、渠道和分组策略会变化，模型可用性最终以 Key 对应控制台和实际请求为准。

## 接口选择

| 模型族 | 协议 | 入口 |
| --- | --- | --- |
| `gpt-image-*` | OpenAI Images | `/v1/images/generations`、`/v1/images/edits` |
| `nano-banana*` | OpenAI Images | `/v1/images/generations`、`/v1/images/edits` |
| `gemini-*` 图片模型 | Gemini 原生 | `/v1beta/models/{model}:generateContent` |

Base URL 可以填服务根地址 `https://api.klong.lat`，也可以填 OpenAI SDK 风格地址 `https://api.klong.lat/v1`；小花绘当前使用后者。

## 模型

GPT Image 2.6：

```text
gpt-image-2.6
gpt-image-2.6-1k
gpt-image-2.6-exact
gpt-image-2.6-flare
gpt-image-2.6-sunburst
```

还有 2.5、2 系列，以及 `-high`、`-vip` 等渠道别名：

```text
gpt-image-2.5
gpt-image-2.5-exact
gpt-image-2.5-flare
gpt-image-2.5-sunburst
gpt-image-2
gpt-image-2-exact
gpt-image-2-high
gpt-image-2-vip
```

Nano Banana / Gemini 常见模型：

```text
nano-banana2
nano-banana-pro
gemini-3.1-flash-image-preview
gemini-3-pro-image-preview
```

`-1k` 固定使用 1K 档，不做本地超分或精确尺寸重采样。  
`-exact` 只有同时提供明确的像素 `size` 才触发严格缩放，每边 64-4096，总像素不超过 4096x4096。  
`-flare` 偏向速度，`-sunburst` 偏向精度，但仍受当前渠道配置影响。  
模型 ID 是否可用取决于 Key 对应分组和当前路由，不要只根据名字推断。

## 尺寸

推荐使用明确像素尺寸或“比例 + 档位”：

```text
{"size":"2048x1152"}
{"aspect_ratio":"16:9","image_size":"2K"}
```

优先级：

```text
明确像素 size
> aspect_ratio / image_size
> size=auto
```

注意事项：

- 明确像素 `size` 优先级最高，会覆盖比例和档位。
- 旧写法 `size:"16:9"` 会覆盖同时传入的 `aspect_ratio`；新请求不要混用旧比例 `size` 和专用字段。
- 只传 `image_size` 时，另一维由渠道或上游决定，不保证得到某个固定像素。
- `-exact` 必须显式给像素 `size`；只给比例或档位不会触发精确缩放。
- 普通模型可能对结果做超分，最终尺寸以返回图片为准。

参考图比例很多时，使用：

```text
size=auto
aspect_ratio=auto
image_size=2K
```

不要同时设置固定像素 `size`，否则会锁死比例。`aspect_ratio=auto` 只是让上游决定，不保证一定完全等于参考图比例；首次使用应分别测试横图和竖图。

## 返回方式

`response_format` 决定图片如何进入响应：

- `url`：返回临时下载链接，可能需要立即下载，链接会过期。
- `b64_json`：返回 Base64，避免二次下载。

Klong 当前部署默认可能是 URL，且分组策略可以强制 URL；请求 `b64_json` 不保证覆盖分组强制策略。小花绘不再自动把 Klong 改成 `b64_json`：URL 响应更小、通常明显更快，但需要立即下载；`b64_json` 省掉下载，适合 URL 不稳定时，但大体量 Base64 会增加传输和解析时间。

`response_format` 和 `output_format` 独立：

```text
response_format=url + output_format=webp
```

返回的是 WebP 文件链接，不是扩展名伪装。

## 编码和接口位置

- 非流式 Images：`data[].url` 或 `data[].b64_json`
- Images SSE：完成事件含 `url` 或 `b64_json`；URL 完成事件是平台扩展，不要只按 `b64_json` 解析
- Gemini 普通/SSE：`parts[].inline_data.data`，也可能出现 `file_data.file_uri`
- Chat / Responses 的图片位置不同，不能把 `response_format` 直接套到 Chat

## 异步任务

Klong 新增统一的异步生图接口：

```text
POST /v1/images/tasks
GET  /v1/images/tasks/{task_id}
```

提交后立即返回 `id`，状态为 `queued` / `in_progress` / `completed` / `failed`，成功结果在 `data[].url`，链接约 24 小时有效。失败任务由 Klong 自动退费。

小花绘的异步模式会持久化上游 `task_id`，插件重启后重新排队轮询，不重复提交；如果结果链接已过期，只能失败退次数。

## 输入参考图

- 编辑接口支持 multipart 文件，也支持 JSON 中的 Base64/Data URL 或 HTTPS URL。
- Klong 文档限制一次最多读取 10 个输入图像，单张最大 50 MiB，总计最大 100 MiB。
- 小花绘自由绘画最多加载 8 个角色图，并受自身图片限制约束。
- 小花绘上传前会把单边超过 4096 的输入图缩到 4096，避免上游返回 `invalid_image_file`；单边 4096 的输入仍应按渠道实际限制验证。
- 参考图太多时优先减少输入数量，不要把重试当成尺寸/数量校验。

## 限制与注意事项

- `stream`：Klong 当前 SSE 只发送完成图，不提供可靠中间帧；小花绘不需要流式接收。
- `mask` / `markup`：需要额外图片输入，当前插件没有对应 UI。
- `background=transparent`：Klong 当前不保证透明背景。
- GIF / SVG：当前插件固定 PNG，不处理这两种输出。
- `n>1`：小花绘当前只取第一张结果。
- `output_compression`：Klong 文档未列为受支持控制项。
- 图片 URL 下载失败时先重试原链接，不要直接重新生图，以免重复扣费。
- 如果上游已经成功但下载失败，优先检查结果存储/R2/URL，而不是反复提交新任务。
- 401/403 检查 Key 和分组权限；402 检查余额；404 检查 Base URL 和模型入口；400 检查内容审核或参数。

## 与小花绘当前实现的对应

- 支持非流式 `url` 和 `b64_json`，并兼容 Google 的 `inlineData.data`。
- 结果图 URL 下载单次超时 45 秒，最多重试 2 次，避免拖到任务 600 秒超时。
- 支持 `aspect_ratio`、`image_size`、`quality`（含 `standard`/`hd`）和 `-exact` 的 4096 像素。
- 未实现 SSE、mask、GIF/SVG 和单次多图返回；这些属于当前机器人链路不需要或未验证的能力。
