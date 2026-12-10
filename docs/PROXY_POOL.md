# 代理池配置（WARP + 机场）

本项目支持把多个 HTTP 代理容器拼成一个**扁平槽位池**，让账号分散到不同出口 IP，降低单一 IP 被 Epic 风控的概率。

## 运行逻辑

1. `web` 服务按小时生成周免任务，写入 Redis `task_queue`。
2. `worker` 取任务后调用 `get_warp_index_for_email()`：按邮箱 SHA-256 哈希稳定分配一个槽位。
3. `ensure_warp_ready()` 从该槽位开始依次探测：TCP 连通 → 请求 `api.ipify.org` 获取真实出口 IP → 跳过 Redis 中拉黑的 IP。
4. 任务失败重试时 `next_retry_warp_index()` 自动顺延到下一个槽位，避免反复撞同一个出口。
5. 浏览器任务把选中的 `http://host:port` 注入 `HTTP_PROXY` / `HTTPS_PROXY`；`app/deploy.py` 再把它传给 Camoufox。

配置 `PROXY_POOLS_JSON` 后启用多池扁平调度；不配置则保持旧的 primary/fallback 两段式逻辑。

## `PROXY_POOLS_JSON` 格式

```json
[
  {"name": "warp", "host": "zen-warp-1", "start_port": 19000, "count": 16, "enabled": true},
  {"name": "airport", "host": "epic-airport-proxy", "start_port": 19200, "count": 8, "enabled": true}
]
```

- 数组顺序就是优先级顺序；每个元素是一个代理容器。
- `start_port` 到 `start_port + count - 1` 是连续监听端口。
- `count` 必须与实际生成的 mihomo listeners 数量一致；只启用前 N 个时可以小于配置总数（金丝雀发布）。
- 总槽位数为所有 `count` 之和，账号按邮箱哈希分布到整个槽位空间。

相关环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PROXY_POOLS_JSON` | 空 | 多池配置；空则走旧版 primary/fallback |
| `PROXY_POOL_SCAN_LIMIT` | `24` | 每次任务最多顺延探测多少个槽位 |
| `CLOUDFLARE_WAIT_SECONDS` | `35` | 页面返回 403/503 挑战时，等待 Cloudflare 托管挑战放行的秒数 |

## 机场代理容器

`deploy/epic-airport-proxy/docker-compose.yml` 定义了一个只加入 `zen-proxy` Docker 网络、不映射宿主端口的 mihomo 容器：

```bash
docker compose -f deploy/epic-airport-proxy/docker-compose.yml up -d
```

它挂载的配置文件由 `scripts/epic_proxy_pool.py` 生成。一个 listener 对应一个已验证的出口 IP，因此不要把端口直接暴露到公网。

## 生成/刷新代理池

订阅地址属于敏感信息，放在仓库外、权限 `0600` 的文件中：

```bash
install -d -m 700 /opt/epic-kiosk-private/secrets
printf '%s\n' '<订阅地址>' > /opt/epic-kiosk-private/secrets/proxy_subscription_url
chmod 600 /opt/epic-kiosk-private/secrets/proxy_subscription_url
```

生成配置并重启 mihomo：

```bash
python3 scripts/epic_proxy_pool.py --apply
```

常用参数：

- `--countries US,CA`：按节点名前缀筛选国家，默认 `US,CA`；空字符串表示不筛选。
- `--max-nodes 31`：只保留前 N 个独立出口 IP（按节点名排序，保证多次生成顺序稳定）。
- `--subscription-file /tmp/sub.yaml`：本地 YAML，用于离线验证，不需要订阅地址。
- `--no-probe`：跳过存活探测，仅按订阅顺序生成（不推荐生产使用）。
- `--only-if-idle`：检测到 `app/deploy.py` 正在运行就跳过重启，适合放到定时任务里。

脚本会输出 `state.json`（端口 → 节点名 / 出口 IP / 延迟），用于审计和排查。

## 验证

从 worker 容器内逐个探测端口：

```bash
docker exec -it epic-worker python3 - <<'PY'
import concurrent.futures, urllib.request

def probe(port):
    proxy = f"http://epic-airport-proxy:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    try:
        with opener.open("https://api.ipify.org", timeout=8) as response:
            return port, response.read().decode().strip()
    except Exception as exc:
        return port, type(exc).__name__

with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
    print(list(executor.map(probe, range(19200, 19208))))
PY
```

检查当前任务实际使用的出口：

```bash
docker exec epic-redis redis-cli GET metrics:warp:current
docker logs --tail=100 epic-worker | grep -E '\[warp\]|\[airport\]'
```

## 已知限制

- 机场节点多为机房 IP，`store.epicgames.com` 的 Cloudflare 托管挑战可能持续数十秒；`CLOUDFLARE_WAIT_SECONDS` 提供等待窗口，但永久拉黑的 IP 仍会失败并被记入避让名单。
- 账号按邮箱哈希稳定绑定槽位；如果某个机场节点长期不可用，需要调整 `PROXY_POOLS_JSON` 的 `count` 或重新生成配置。
- 订阅地址和生成的 mihomo 配置都包含凭据，不得提交到 Git，也不得写入日志或截图。
