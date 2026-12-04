# python:3.14-slim-trixie（Debian 13）是多架构镜像（linux/amd64、linux/arm64），
# 在哪种机器上 build 就得到对应架构；也可以用 buildx 一次构建两种。
# 固定到补丁版本和摘要：同一个提交每次构建出的镜像都一样；Dependabot（docker）每周检查，
# 有新的补丁版本或者同一版本重新发布（系统包的安全更新）时提 PR 到 DEV。
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
# requirements.txt 是带哈希的锁定文件（由 requirements.in 生成，含全部间接依赖）：同一个提交每次装到的都是同一批文件，
# --require-hashes 拒绝任何没登记的包或被替换过的文件。
# 所有依赖在 amd64/arm64 上都有预编译 wheel；--only-binary 保证不会意外走源码编译
RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r requirements.txt

COPY bot ./bot
RUN useradd --create-home app && mkdir -p /app/data && chown app:app /app/data
USER app

# 健康检查见 bot/health.py：配置错误（机器人不退出，免得 Docker 反复重启）或机器人卡住时显示 unhealthy，
# docker inspect 里能看到说明
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s \
    CMD ["python", "-m", "bot.health"]

CMD ["python", "-m", "bot"]
