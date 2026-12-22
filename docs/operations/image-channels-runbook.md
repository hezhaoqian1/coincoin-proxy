---
type: runbook
status: active
owner: platform
audience: [operator, developer, agent]
updated: 2026-12-22
canonical_for: image-channels
---

# 图片通道运维手册

## 请求怎么走

GPT 图片模型（`gpt-image-*`）的四个入口都经过 `app/openai_images.py`，规则一致：

| 入口 | 用途 | 账单里的 endpoint |
| --- | --- | --- |
| `/v1/images/generations` | 同步文生图 | `images/generations` |
| `/v1/images/edits` | 同步图生图，网页端带参考图时使用 | `images/edits` |
| `/v1/image-jobs/generations` | 异步文生图，网页端纯文字生图使用 | `image-jobs/generations` |
| `/v1/responses` + `image_generation` 工具 | GPT 对话里生图或改图，Codex 使用 | `responses:image_generation` |

Gemini 图片模型走单独的 CPA / Vertex 通道，不适用下面的规则。

## 什么时候换渠道

| 上游返回 | 处理 |
| --- | --- |
| 400 / 413 / 415 / 422 | 请求本身有问题，直接返回客户，不换渠道。正文写明余额不足、没有可用渠道或模型不存在的除外 |
| 余额不足（402，或正文写明） | 换渠道；该渠道暂停生图 10 分钟 |
| 401 / 403 / 404 | 换渠道；该渠道暂停生图 5 分钟 |
| 429、5xx、超时、连不上、返回 HTML 或坏 JSON | 换渠道 |
| 200 但没有图片 | 换渠道 |

- 暂停只影响生图，同一渠道的文本请求不受影响。状态保存在各进程内存里，重启后清空。
- 暂停中的渠道排到最后，其他渠道都失败时仍会尝试。
- 600 秒后不再开始新的尝试，因为 Railway 边缘在 900 秒时断开连接。
- 全部失败时，优先返回余额以外的错误，避免客户误以为自己没额度。

## 多张图、计费和返回格式

- `n > 1` 拆成多个单图请求同时发出，各自换渠道。部分失败时返回成功的图片，按实际张数计费。
- 全部失败时记一条 0 元流水。
- 上游只给 `url` 时，网关下载后转成 `b64_json`。只下载公网地址，单图上限 30 MB。下载失败则保留原 `url`。客户传 `response_format=url` 时不转换。
- `stream: true` 返回 `image_generation.completed` 或 `image_edit.completed`，没有中间预览图。

## 异步任务

- 任务运行时每 15 秒更新 `updated_at`。超过 90 秒没有更新，说明进程已退出，任务重新排队。
- 每个任务最多执行 2 次；创建超过 30 分钟的不再重试，标记为 `image_job_interrupted`。
- 网页端最多等待 12 分钟。

## 历史图片存在哪里

图片都在 MySQL 里，容器磁盘上没有需要保留的图片。重新部署不会丢图，换平台时只需要搬 MySQL。

| 来源 | 图片所在的表 |
| --- | --- |
| 异步任务（`source_type=image_job`） | `coincoin_image_jobs.result_payload_json`，和任务结果是同一份，不重复保存 |
| 同步接口和对话里的图片工具（`source_type=request`） | `coincoin_media_artifact_blobs`，按 `artifact_id` 对应 |

- 列表信息在 `coincoin_media_artifacts`。客户通过 `/v1/media-artifacts/{id}/content` 取图，只能取自己的。
- `coincoin_media_artifact_blobs` 每个用户只保留最近 200 张，写入新图时删除更早的，防止大量 API 生图占满数据库磁盘。被删的图片返回 404，列表记录保留。异步任务的图片不受这个上限影响。
- 一张图平均约 1.5 MB。查占用：`SELECT COUNT(*), SUM(LENGTH(content)) FROM coincoin_media_artifact_blobs`。
- 客户传 `response_format=url` 时只保存上游给的临时地址，过期后打不开。
- 2026-12-22 之前，同步接口的图片只在容器临时目录里，之前部署时已经丢失，这些旧记录返回 404。

## GPT 对话里的图片工具

上游渠道对官方 `image_generation` 工具的支持不一致，所以由网关执行（`app/responses_image_tool.py`）：上游看到普通函数 `generate_image`，模型调用后网关去图片渠道生图，客户收到标准的 `image_generation_call`。

与官方的差别：图片出来后本轮结束，模型不会再评论图片；没有中间预览图。强制 `tool_choice` 为图片工具时，仍直接走图片接口。

## 只接受流式的渠道

个别上游对部分 GPT 模型的非流式请求返回 400 `请求被拒绝`。`app/responses_stream_only.py` 会改用流式重发，再拼成普通 JSON 返回，并在 10 分钟内记住该渠道。

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `COINCOIN_IMAGE_FANOUT_CONCURRENCY` | `4` | 单个请求内同时生成的图片数 |
| `COINCOIN_IMAGE_JOB_CONCURRENCY` | `3` | 每个进程同时处理的异步任务数 |
| `COINCOIN_RESPONSES_IMAGE_TOOL_ENABLED` | `true` | 关闭后，GPT 文本模型的图片工具会被忽略 |
| `COINCOIN_IMAGE_NONSTREAM_KEEPALIVE_INTERVAL_SECONDS` | `15` | 同步接口保活间隔 |
| `COINCOIN_MEDIA_ARTIFACT_KEEP_PER_USER` | `200` | 每个用户在 `coincoin_media_artifact_blobs` 里保留的图片数，`0` 表示全部保留 |

## 排障

1. 在部署日志里搜 `image attempt failed`，每次失败都有渠道、状态码和原因。
2. `failed on every channel` 表示所有渠道都失败，需要处理。
3. 常见情况：

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 客户看到"当前服务额度不足" | 所有可用渠道的上游余额都不足，不是客户余额 | 给上游充值 |
| 某渠道反复 403 | 上游余额不足或 key 没有生图权限 | 充值、换 key，或停用该渠道的图片路由 |
| `model_not_found` | 模型不在 `config/model_catalog.json`，或没有启用的路由 | 补目录并部署，再加路由 |
| 任务报 `image_job_interrupted` | 执行中的进程退出了两次 | 查同一时间的 worker 重启日志 |

模型目录必须提交到 Git。`gpt-image-medium`、`gpt-image-2.5-flare`、`gpt-image-2.5-sunburst` 曾只随一次手工部署上线，之后的 Git 部署把它们冲掉了。
