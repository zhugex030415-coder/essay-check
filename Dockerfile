FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 libpangocairo-1.0-0 libcairo2 libgdk-pixbuf-2.0-0 \
    fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY . ./

ENV PYTHONUNBUFFERED=1
# 多线程 + 原生库（Pango/Cairo）在 512MB 实例上更容易因 glibc 多 arena 占满内存
ENV MALLOC_ARENA_MAX=2
EXPOSE 10000
CMD ["python", "server.py"]
