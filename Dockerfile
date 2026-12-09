FROM python:3.12-slim

# 国内网络可保持默认清华源;海外构建可传
#   --build-arg PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --index-url "$PIP_INDEX_URL" --retries 5 -r requirements.txt

COPY src ./src
COPY static ./static

RUN mkdir -p /app/downloads /app/data

EXPOSE 8080

CMD ["python", "-m", "src.main"]
