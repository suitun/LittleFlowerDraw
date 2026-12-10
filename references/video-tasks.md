# 视频任务设计草案

本文只确定视频任务的数据边界和模块划分，具体 API 配置、请求字段和轮询协议等待接口文档后实现。

## 模块划分

视频任务独立于绘图任务，避免视频的长耗时轮询阻塞绘图队列：

```text
绘图任务  drawing_tasks.sqlite3  -> 绘图任务 / 绘图历史 / 绘图 API
视频任务  video_tasks.sqlite3    -> 视频任务 / 视频历史 / 视频 API
```

- 两套任务各自维护序号，视频任务从 `1` 开始。
- 两套任务共用发起人、群聊、账号、白名单和权限语义，但队列和并发上限独立。
- 视频任务不写入绘图任务表，绘图统计也不混入视频数据。
- 任务元数据默认长期保留；视频文件、参考图和缩略图按保留策略清理。

## 任务状态

```text
queued      排队中
running     生成中
succeeded   已完成
failed      失败
cancelled   已取消
```

`stage` 建议值：

```text
preparing       校验参数与准备素材
uploading       上传参考素材（如果接口需要）
submitting      提交生成任务
polling         轮询异步任务
downloading     下载结果
saving          保存视频和缩略图
```

## 视频任务表

建议数据库：`video_tasks.sqlite3`

```sql
CREATE TABLE video_task_sequence (
    name TEXT PRIMARY KEY,
    next_id INTEGER NOT NULL
);
INSERT OR IGNORE INTO video_task_sequence(name, next_id) VALUES ('video', 1);

CREATE TABLE video_tasks (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    stage TEXT NOT NULL DEFAULT '',
    command_id TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'text_to_video',

    requester_id TEXT NOT NULL,
    requester_group_name TEXT NOT NULL DEFAULT '',
    requester_qq_name TEXT NOT NULL DEFAULT '',
    group_id TEXT NOT NULL DEFAULT '',
    account_id TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    source_message_id TEXT NOT NULL DEFAULT '',
    source_key TEXT NOT NULL,

    prompt TEXT NOT NULL DEFAULT '',
    negative_prompt TEXT NOT NULL DEFAULT '',
    final_prompt TEXT NOT NULL DEFAULT '',

    api_profile_id TEXT NOT NULL DEFAULT '',
    api_model TEXT NOT NULL DEFAULT '',
    api_mode TEXT NOT NULL DEFAULT '',

    resolution TEXT NOT NULL DEFAULT '',
    aspect_ratio TEXT NOT NULL DEFAULT '',
    duration_seconds REAL NOT NULL DEFAULT 0,
    fps INTEGER NOT NULL DEFAULT 0,
    seed INTEGER,
    generate_audio INTEGER NOT NULL DEFAULT 0,
    watermark INTEGER NOT NULL DEFAULT 0,
    output_format TEXT NOT NULL DEFAULT '',

    reference_count INTEGER NOT NULL DEFAULT 0,
    source_image_count INTEGER NOT NULL DEFAULT 0,
    source_video_count INTEGER NOT NULL DEFAULT 0,
    source_audio_count INTEGER NOT NULL DEFAULT 0,

    api_request_json TEXT NOT NULL DEFAULT '{}',
    api_response_json TEXT NOT NULL DEFAULT '{}',
    api_async_task_id TEXT NOT NULL DEFAULT '',
    api_async_status TEXT NOT NULL DEFAULT '',
    poll_count INTEGER NOT NULL DEFAULT 0,
    next_poll_at INTEGER NOT NULL DEFAULT 0,

    output_path TEXT NOT NULL DEFAULT '',
    thumbnail_path TEXT NOT NULL DEFAULT '',
    output_url TEXT NOT NULL DEFAULT '',
    output_mime TEXT NOT NULL DEFAULT '',
    output_width INTEGER NOT NULL DEFAULT 0,
    output_height INTEGER NOT NULL DEFAULT 0,
    output_duration_ms INTEGER NOT NULL DEFAULT 0,
    output_size_bytes INTEGER NOT NULL DEFAULT 0,
    output_has_audio INTEGER NOT NULL DEFAULT 0,

    error TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,

    quota_counted INTEGER NOT NULL DEFAULT 0,
    quota_refunded INTEGER NOT NULL DEFAULT 0,
    group_quota_window_start INTEGER NOT NULL DEFAULT 0,

    cost REAL NOT NULL DEFAULT 0,
    cost_currency TEXT NOT NULL DEFAULT 'USD',
    created_at INTEGER NOT NULL,
    started_at INTEGER NOT NULL DEFAULT 0,
    finished_at INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX video_task_requester_status
ON video_tasks(requester_id, status);
CREATE INDEX video_task_queue_order
ON video_tasks(status, id);
CREATE INDEX video_task_finished
ON video_tasks(status, finished_at);
CREATE INDEX video_task_group_finished
ON video_tasks(group_id, finished_at);
CREATE INDEX video_task_profile_finished
ON video_tasks(api_profile_id, finished_at);
```

`mode` 首批建议值：

```text
text_to_video       文生视频
image_to_video      首帧/参考图生视频
first_last_frame    首尾帧生视频
video_to_video      视频重绘/风格转换
```

具体支持哪些模式以 API 文档为准；不支持的组合必须在提交前拒绝，而不是提交后依赖上游报错。

## 素材表

视频任务的参考素材比绘图复杂，单独建表，避免在任务行里堆多个 JSON 路径：

```sql
CREATE TABLE video_task_assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    role_name TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    path TEXT NOT NULL DEFAULT '',
    mime TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    FOREIGN KEY (task_id) REFERENCES video_tasks(id) ON DELETE CASCADE
);
CREATE INDEX video_task_assets_task
ON video_task_assets(task_id, position);
```

`kind` 建议值：

```text
reference_image   参考图
first_frame       首帧
last_frame        尾帧
reference_video   参考视频
reference_audio   参考音频
output            结果视频
thumbnail         结果缩略图
```

任务详情按 `kind + position` 恢复素材顺序；生成结果也放进素材表，任务行保留主输出路径，便于查询。

当前 MVP 先把参考素材路径存在 `video_tasks.reference_paths_json`，每次 API 尝试存在 `api_attempts_json`，任务表本身已经独立；等视频素材类型稳定后再拆成 `video_task_assets` / `video_task_api_attempts`，避免第一版过度设计。

## API 尝试表

视频接口通常需要“提交 + 多次轮询 + 下载”多段请求，每次请求单独记录：

```sql
CREATE TABLE video_task_api_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    attempt_no INTEGER NOT NULL,
    action TEXT NOT NULL,
    at INTEGER NOT NULL,
    status TEXT NOT NULL,
    status_code INTEGER,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    request_json TEXT NOT NULL DEFAULT '{}',
    response_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (task_id) REFERENCES video_tasks(id) ON DELETE CASCADE
);
CREATE INDEX video_task_attempts_task
ON video_task_api_attempts(task_id, attempt_no);
```

`action` 建议值：

```text
submit
poll
download
```

轮询次数和下一次轮询时间放任务行，完整的每次响应放尝试表；不要把每次轮询的大响应反复覆盖到任务行。

## 按天统计表

```sql
CREATE TABLE video_daily_stats (
    date TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    model TEXT NOT NULL,
    runs INTEGER NOT NULL DEFAULT 0,
    succeeded INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    cancelled INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    output_duration_ms INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    cost_currency TEXT NOT NULL DEFAULT 'USD',
    PRIMARY KEY (date, scope_type, scope_id, mode, model)
);
```

如果视频接口不返回费用，`cost` 保持 0；不要用图片的 Token 字段硬套视频计费。

## 视频 API 配置草案

等文档后再定字段，但配置模型至少需要容纳：

```text
profile_id
name
provider
base_url
api_key
model
mode / operation
submit_endpoint
poll_endpoint
download_mode
auth_style
async_tasks
poll_interval_seconds
async_timeout_seconds
request_timeout_seconds
default_resolution
default_aspect_ratio
default_duration_seconds
default_fps
supports_audio
supports_first_last_frame
supports_reference_video
supports_reference_audio
response_format
extra_parameters_json
active / routes
```

提交参数需要支持按接口能力生成，而不是把所有字段都无条件发给所有模型。

## 已确认的接入规则

- 默认模型 `seedance2.5-flash`，默认分辨率 `480p`，默认比例 `Auto`。
- 默认模板：`小花视频{角色名列表} {x秒} {提示词}`；模板可在插件设置中修改。
- 消息素材（视频、GIF、图片）在前，角色列表图片在后。
- 参考视频不额外限制数量；图片 + GIF + 角色图默认最多 9 张，API 配置可按模型调整。
- GIF 原文件作为图片参考发送时只会被当作静态图；需要保留动画时必须转成 MP4 后作为参考视频。插件现在会自动把动图 GIF 转为 H.264 MP4，静止 GIF 仍作为图片。
- 如果参考素材含动图 GIF，完成结果会优先转成循环 GIF 发回 QQ；GIF 使用原素材的宽高、平均帧率，并按原 GIF 动画时长裁掉生成视频多出的部分。原 MP4 成品继续保留，GIF 转换或发送失败时回退到 MP4 视频。
- 无素材且指令没有 `N秒` 时拒绝提交并回复；有图片但没有时长时使用默认 4 秒。
- 有视频/GIF 且未写时长时，取第一段有 duration 的素材时长，再按 API 配置的 min/max 夹紧。
- 指令中的 `N秒` 优先于自动时长。
- 第一期只做生成，不做 `edit` / `extend` / 首尾帧。
- 视频次数独立于绘图次数；默认仅管理员可用；视频队列独立，默认并发 1。
- 视频任务序号独立，从 1 开始；结果产物默认保留 30 天。
- 视频完成后从成品 MP4 读取实际时长，完成回复支持 `{时长}`（例如 `5.1s`）。
- 发送结果时先尝试 `send.custom("video")`，失败再尝试普通文件；不改变绘图任务的发送逻辑。

## 待确认/后续

1. 视频接口是同步返回、异步任务，还是需要上传素材后再提交。
2. 请求字段名、素材字段名、轮询状态值和结果 URL 结构。
3. 支持的分辨率、比例、时长、帧率、音频和水印参数。
4. 是否支持首尾帧、参考视频和参考音频。
5. 结果下载鉴权方式、链接有效期和文件大小上限。
6. 失败是否计费、是否退还次数，以及审核失败的判定字段。
7. 默认并发、队列上限和最长轮询时间。
