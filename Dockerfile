FROM python:3.11-slim-bookworm

# 构建阶段可选代理（国内源都拉不动时再用）：在 .env 里设 BUILD_PROXY=http://192.168.2.7:7890
ARG HTTP_PROXY=
ARG HTTPS_PROXY=

# 国内源：默认清华，想换在 .env 里设 APT_MIRROR / PIP_INDEX 覆盖
ARG APT_MIRROR=mirrors.tuna.tsinghua.edu.cn
ARG PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    LANG=C.UTF-8

RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; do \
        if [ -f "$f" ]; then \
            sed -i "s|http://deb.debian.org|http://${APT_MIRROR}|g" "$f"; \
            sed -i "s|http://security.debian.org|http://${APT_MIRROR}|g" "$f"; \
            sed -i -E "s|^Components: *main *$|Components: main contrib non-free non-free-firmware|" "$f"; \
        fi; \
    done; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        p7zip-full \
        unar \
        libarchive-tools \
        unzip \
        gosu \
        ca-certificates \
        tzdata \
        curl \
        file; \
    apt-get install -y --no-install-recommends unrar \
        || echo ">>> unrar 装不上（源里没有 non-free），RAR 会退回 7z/unar"; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -i "${PIP_INDEX}" \
        --trusted-host "$(echo "${PIP_INDEX}" | sed -E 's|https?://([^/]+).*|\1|')" \
        -r requirements.txt

COPY app ./app
COPY entrypoint.sh /entrypoint.sh
# 构建上下文里的文件可能是 0600 或不属于 PUID，统一放开可读，
# 否则 gosu 切到 PUID 后 python 读不了自己的代码
RUN chmod -R a+rX /app/app && chmod +x /entrypoint.sh && mkdir -p /data /config /library

EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]
