FROM python:3.12-slim

WORKDIR /app

# 预创建挂载点目录（解决 Docker 存储驱动挂载权限问题）
RUN mkdir -p /app/data

# 版本全部钉死。此前这里是无版本号的 pip install，每次 build 都会拉当天最新版，
# 意味着 `git pull && docker compose up -d --build` 随时可能构建出一个跑不起来的镜像，
# 而旧镜像因为共用 epic-kiosk-web:local 这个 tag 已被覆盖，回滚困难。
# 下面的版本取自 2026-07-27 线上实际运行且验证通过的容器。
# loguru 是给 app/utils.py 用的 —— app/ 目录由 web 与 worker 共用，
# 而 utils.py 在模块级 import loguru，web 这边此前没装，导致 main.py
# 一旦 import app.utils 就会崩。版本与 worker 镜像里的保持一致。
RUN pip install --no-cache-dir \
    fastapi==0.139.2 \
    uvicorn==0.51.0 \
    redis==8.0.1 \
    apscheduler==3.11.3 \
    python-multipart==0.0.32 \
    jinja2==3.1.6 \
    httpx==0.28.1 \
    cryptography==50.0.2 \
    starlette==1.3.1 \
    pydantic==2.13.4 \
    loguru==0.7.3

RUN groupadd --gid 1002 app && useradd --uid 1002 --gid 1002 --create-home app

# 不把私有运维脚本、测试数据或工作区中的其他文件复制到公开服务。
COPY --chown=1002:1002 main.py pyproject.toml ./
COPY --chown=1002:1002 templates ./templates
COPY --chown=1002:1002 app/alerts.py app/secure_store.py app/utils.py app/queue_ops.py app/safety.py ./app/
COPY --chown=1002:1002 scripts/requeue_cycle.py scripts/migrate_secure_storage.py scripts/rollback_secure_storage.py ./scripts/

USER app

# 路径中含任务或人工会话标识，避免写进容器访问日志。
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

# 放在最后，版本号变化不会让前面的层失效缓存。
ARG GIT_SHA=unknown
ARG BUILD_TIME=unknown
ENV GIT_SHA=$GIT_SHA BUILD_TIME=$BUILD_TIME
LABEL org.opencontainers.image.revision=$GIT_SHA org.opencontainers.image.created=$BUILD_TIME
