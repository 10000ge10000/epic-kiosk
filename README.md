# Epic Kiosk

[![Blog](https://img.shields.io/badge/Blog-910501.xyz-orange)](https://blog.910501.xyz/)
[![Bilibili](https://img.shields.io/badge/B%E7%AB%99-59438380-00a1d6?logo=bilibili)](https://space.bilibili.com/59438380)
[![YouTube](https://img.shields.io/badge/YouTube-10000%20AI%20Share-ff0000?logo=youtube&logoColor=white)](https://www.youtube.com/channel/UCqgvZnCN9-9pZcL4SWxmnDw)
![License: GPL-3.0-or-later](https://img.shields.io/badge/License-GPL--3.0--or--later-blue.svg)
![Docker](https://img.shields.io/badge/Docker-Compose-blue?logo=docker)
![Python](https://img.shields.io/badge/Python-3.12-yellow?logo=python)

Epic Kiosk 是一个基于 Docker 的 Epic Games 每周免费游戏自动领取服务，支持多账号托管、验证码自动处理、队列调度和多 WARP 出口。

> 公益站点：[https://epic.910501.xyz/](https://epic.910501.xyz/)

<p align="center">
  <img src="assets/dashboard.png" alt="Epic Kiosk Dashboard" width="100%" style="max-width: 920px;">
</p>

## 特性

- **多账号托管**：在 Web 控制台提交 Epic 邮箱和密码，后续由 Worker 自动处理登录与领取。
- **人工核对**。验证未确认、登录失效或价格不明时，系统会保留原有资料并提示人工处理。
- **多游戏流程**：只有本周期全部周免均确认 `claimed/owned` 才会标记账号完成，失败项会延迟补跑。
- **周期调度**：Web 每小时检查当前周免集合；新周期按 5 个账号一批、每批间隔 10 分钟；周期内新增账号会自动补排，同周期已完成账号不会重复领取。
- **登录与领取分离**：托管账号时只验证登录并保存账号，实际领取由后续周免周期任务执行。
- **运行状态**。面板展示调度器心跳、队列和当前周期的完成情况。
- **Docker 部署**。核心服务为 Web、Worker 和 Redis，外部依赖需按实例配置。

## 快速开始

### 手动部署（推荐）

默认推荐 **Google Gemini 3.5 Flash Lite**（极速）搭配 **SiliconFlow** 降级兜底，也兼容 NVIDIA 和其他 OpenAI-compatible API 提供商。

```bash
git clone https://github.com/10000ge10000/epic-kiosk.git
cd epic-kiosk
test -e .env || cp .env.example .env
nano .env
```

仅首次安装时创建仓库外的 Secret 文件。已有实例请直接阅读[升级](#升级)，覆盖原凭据密钥将导致已保存的账号无法解密。

```bash
sudo install -d -m 0700 -o 1002 -g 1002 /etc/epic-kiosk/secrets
for file in captcha_gemini_api_key captcha_siliconflow_api_key captcha_nvidia_api_key; do
    target="/etc/epic-kiosk/secrets/$file"
    sudo test -e "$target" || sudo install -m 0600 -o 1002 -g 1002 /dev/null "$target"
done
sudo nano /etc/epic-kiosk/secrets/captcha_gemini_api_key
sudo nano /etc/epic-kiosk/secrets/captcha_siliconflow_api_key
```

请确认内部令牌与凭据密钥尚未创建，再执行以下首次初始化命令。

```bash
sudo test -s /etc/epic-kiosk/secrets/internal_api_token || openssl rand -hex 32 | sudo tee /etc/epic-kiosk/secrets/internal_api_token >/dev/null
sudo test -s /etc/epic-kiosk/secrets/epic_credential_keys || openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n' | sudo tee /etc/epic-kiosk/secrets/epic_credential_keys >/dev/null
sudo chown 1002:1002 /etc/epic-kiosk/secrets/*
sudo chmod 0600 /etc/epic-kiosk/secrets/*
```

确认 Compose 引用的外部网络已经存在。默认配置只监听服务器回环地址。首次启动前准备应用数据目录并检查配置。

```bash
sudo install -d -o 1002 -g 1002 -m 0700 data data/images data/logs data/runtime data/user_data
bash install.sh --check
GIT_SHA="$(git rev-parse --short HEAD)" BUILD_TIME="$(date -u +%FT%TZ)" docker compose up -d --build --wait
```

可在服务器本机检查控制台。其他设备应通过具有访问控制的 HTTPS 入口连接。

```text
http://127.0.0.1:18000
```

### Linux 安装脚本

仓库授权用户完成克隆后，可以运行交互式安装脚本。脚本默认按 SiliconFlow 兼容配置引导；如果使用 NVIDIA 或自定义 OpenAI-compatible 服务，建议使用上面的手动部署流程。

```bash
chmod +x install.sh
./install.sh
```

## 配置说明

### API Provider

项目通过 OpenAI-compatible `/v1/chat/completions` 接口调用模型。支持在多个提供商之间按优先级自动故障转移与熔断。

| Provider | API_BASE_URL | 说明 |
| --- | --- | --- |
| `google` | `https://generativelanguage.googleapis.com/v1beta/openai/v1` | **推荐主力**。Gemini 3.5 Flash Lite 极速响应（~1.2s），抗超时风控。 |
| `siliconflow` | `https://api.siliconflow.cn/v1` | **推荐备用/兜底**。GLM-4.5V / Kimi 多模型链，用于 Google 频控时自动无感切入。 |
| `nvidia` | `https://integrate.api.nvidia.com/v1` | 兼容旧版部署配置。 |
| `custom` | 自定义 `/v1` 地址 | 适合自建 OpenAI-compatible 网关。 |

推荐的双保险环境变量配置（示例）：

```env
INTERNAL_API_TOKEN_PATH=/etc/epic-kiosk/secrets/internal_api_token
EPIC_CREDENTIAL_KEYS_PATH=/etc/epic-kiosk/secrets/epic_credential_keys
CAPTCHA_GEMINI_API_KEY_PATH=/etc/epic-kiosk/secrets/captcha_gemini_api_key
CAPTCHA_SILICONFLOW_API_KEY_PATH=/etc/epic-kiosk/secrets/captcha_siliconflow_api_key

# 主力模型：Google Gemini 3.5 Flash Lite
API_PROVIDER=google
API_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/v1
PRIMARY_MODEL=gemini-3.5-flash-lite
CAPTCHA_PRIMARY_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/v1
CAPTCHA_PRIMARY_MODEL=gemini-3.5-flash-lite
CAPTCHA_PRIMARY_API_KEY_FILE=/run/secrets/captcha_gemini_api_key

# 备用降级链：SiliconFlow 兜底
CAPTCHA_SECONDARY_BASE_URL=https://api.siliconflow.cn/v1
CAPTCHA_SECONDARY_MODEL=zai-org/GLM-4.5V
CAPTCHA_TERTIARY_BASE_URL=https://api.siliconflow.cn/v1
CAPTCHA_TERTIARY_MODEL=moonshotai/Kimi-K2.7-Code
CAPTCHA_TOTAL_API_BUDGET=150
CAPTCHA_PROVIDER=none
```

`INTERNAL_API_TOKEN` 只用于 `web` 与 `worker` 的内部接口认证，必须是独立随机值，不能与模型 API Key 共用。Secret 文件应保持 `0600`，不要把真实内容写入 `.env`。

模型按以下顺序故障转移：

```text
Google (gemini-3.5-flash-lite)
  -> SiliconFlow (zai-org/GLM-4.5V)
  -> SiliconFlow (moonshotai/Kimi-K2.7-Code)
```

API Key 统一通过 Docker Secrets 机制安全注入容器内部 `/run/secrets/`，杜绝密钥泄露风险。

### WARP 出口

当前 Compose 使用单容器多 WARP 架构：

```text
epic-warp:19000-19009
控制接口：http://epic-warp:18080/restart/{idx}
实例数量：10
```

Worker 会根据账号邮箱稳定选择一个 WARP index，并把 `HTTP_PROXY` / `HTTPS_PROXY` 注入本次浏览器任务。网络超时或浏览器驱动异常时，系统优先重启对应 index，而不是重启整个 WARP 容器。

可调恢复参数：

```env
WARP_CONTROL_RESTART_RETRIES=3
WARP_CONTROL_RESTART_BACKOFF_SECONDS=5
WARP_CONTAINER_FALLBACK_RESTARTS=1
```

WARP 控制接口请求会显式绕过 `HTTP_PROXY` / `HTTPS_PROXY`，避免 Worker 调用 `epic-warp:18080` 时被自己的 WARP 代理劫持。当控制接口短暂返回 `503` 时，Worker 会先退避，并同时检查 `/health` 与代理端口连通性；只有单出口恢复失败时，才最多执行一次整容器兜底重启。

### 多代理池（WARP + 机场）

除 WARP 外，项目支持通过 `PROXY_POOLS_JSON` 把多个代理容器拼成扁平槽位池，账号按邮箱稳定分配到不同出口 IP，失败重试自动顺延。专用机场容器的启动、订阅刷新和验证方式见 [代理池配置](docs/PROXY_POOL.md)。

### 任务恢复

- 登录失败、会话失效及人工验证要求会保留账号和浏览器资料。请保留两步验证，必要时自行登录官方站点处理。
- 临时网络错误会进入延迟队列。验证任务延迟时请保留当前页面，待验证通过后完成保存。
- 价格、商品操作或入库状态不明确时请先核对官方游戏库。地区不可用的商品会单独标明。
- 公开面板仅显示匿名进度，任务详情需要当前会话。最近成功时间只统计有入库证据的领取任务。

### 周免调度与账号状态

- Web 服务启用 APScheduler，每 3600 秒检查一次 Epic 当前周免集合；Worker 不运行自己的每日调度器，只消费 Redis 任务队列。
- 当前周免集合会生成一个周期 ID。只有检测到新周期，或周期内出现尚未分配的新账号时，才会创建领取任务。
- 默认每批 5 个账号，批次间隔 600 秒。账号按邮箱排序分组，不是随机分组。
- 当前周期所有预期游戏均为 `claimed` 或 `owned` 后，账号才会标记为完成；已完成账号不会在同一周期重复领取。
- `verify` 模式只执行登录和验证码验证，不执行游戏领取；领取任务由后续周期调度触发。
- 周期中途新增的托管账号会在下一次小时刷新时自动补排，不需要等待下一个周免周期。

## 使用方法

1. 打开 Web 控制台。
2. 输入 Epic 邮箱和密码。
3. 点击「启动引擎」。
4. 系统只验证登录、处理验证码，并把账号加入后续周免周期调度。
5. 在「资产」和「本周免费」页面查看领取记录和当前免费游戏。

删除托管账号时需要重新输入密码确认。删除后会清除数据库记录和对应浏览器 profile。

## 目录结构

```text
epic-kiosk/
├── app/                    # FastAPI 后端、自动化和业务服务
├── templates/              # Web 页面模板
├── data/                   # SQLite、浏览器 profile、图片和日志
├── docs/                   # 部署与模型配置文档
├── worker.py               # Redis 队列 Worker
├── docker-compose.yml      # Docker Compose 编排
├── Dockerfile              # Web 镜像
├── Dockerfile.worker       # Worker 镜像
└── install.sh              # Linux 一键部署脚本
```

## 安全说明

- Epic 凭据使用 Fernet/MultiFernet 加密后保存在 `data/kiosk.db`；数据库、密钥文件和浏览器 profile 必须一起按敏感数据管理。
- Redis/APScheduler 任务只传递 `run_id`，不传递邮箱或密码。
- `.env` 不应提交到 Git；真实 API Key、内部令牌和凭据密钥只放在仓库外 Secret 文件中。
- 日志、截图、Issue、PR 中不要公开 API Key、Cookie、Token、Epic 密码或完整生产配置。
- 对外开放 Web 控制台前，应额外配置反向代理访问控制、面板鉴权或防火墙白名单。

## 验证与升级

使用 Python 3.12 或 3.13 的独立虚拟环境。轻量测试使用临时 SQLite 和内存 Redis，无需真实账号。新增测试若被本地忽略规则拦截，请在提交前确认文件名确实出现在 Git 中。

```bash
python3 -m pip install -r tests/requirements.txt
python3 -m pytest -q tests
```

升级前请确认工作区干净，保留原始数据和密钥的备份，并确保 Docker Compose 支持 `--wait`。已有运行实例可以使用以下命令。

```bash
git pull --ff-only
./scripts/safe_deploy.sh
```

发布脚本保留当前 Web 和 Worker 镜像，构建候选版并运行断网测试。等待空闲超时会取消切换。切换后若容器健康检查、镜像或版本不匹配，会尝试回滚这两个服务。脚本不回滚数据库，升级涉及数据迁移时须单独制定恢复步骤。

`/health/version` 显示应用版本、Git 提交及构建时间。`/health/ready` 检查 Web 所需的 Redis 和 SQLite。`/api/system_stats` 提供 Worker 心跳与本期进度，未完成的账号按状态分类。没有活动任务时面板显示待机。

## 故障排查

查看服务状态：

```bash
docker compose ps
docker exec epic-redis redis-cli LLEN task_queue
```

查看日志：

```bash
docker compose logs --tail=200 worker
docker compose logs --tail=200 web
ls data/logs/
tail -50 data/logs/runtime-$(date +%Y-%m-%d).log
```

常见问题：

- `未配置 API Key`：检查四个 Secret 路径存在、文件权限为 `0600`，并确认模型 Key 文件不是空文件。
- API 返回 `401` / `403`：Key 无效、额度不可用或 Provider 权限不足。
- API 返回 `404`：模型 ID 不存在，或当前账号无权调用该模型。
- 验证码一直失败：先看 Worker 日志中的模型名、API 错误码和 WARP 重启记录，再判断是模型能力、Provider 权限还是 Epic 风控。
- `Requires Base Game`：该免费项是 DLC，需要先拥有基础游戏，系统会跳过或记录失败原因。
- WARP 控制接口短暂 `503`：Worker 调用控制接口时会绕过环境代理，并按 `WARP_CONTROL_RESTART_RETRIES` 和 `WARP_CONTROL_RESTART_BACKOFF_SECONDS` 退避重试，同时检查 `/health` 与代理端口连通性，避免连续重启整个 `epic-warp` 容器。
- 爬虫访问 `robots.txt`、`sitemap.xml`、`llms.txt`、`security.txt`：这些公开元文件会返回 200；明显错误的 CSS `url(...)` 路径会返回 204，以减少无意义 404 日志。

## 相关文档

- [快速开始](docs/QUICKSTART.md)
- [模型配置](docs/MODEL_CONFIG.md)

## 许可证

`pyproject.toml` 声明本项目使用 `GPL-3.0-or-later`。当前仓库尚未包含独立 `LICENSE` 文件，建议后续补充完整许可证文本。

## 致谢

- 原项目：[QIN2DIM/epic-awesome-gamer](https://github.com/QIN2DIM/epic-awesome-gamer)
- OpenAI-compatible Provider：NVIDIA、SiliconFlow 及其他兼容服务

## 免责声明

本项目仅供学习和技术研究使用。请合理使用，遵守 Epic Games 服务条款。开发者不对因使用本项目导致的任何损失承担责任。

*Created by [一万](https://github.com/10000ge10000) | 公益站点：[epic.910501.xyz](https://epic.910501.xyz/)*
