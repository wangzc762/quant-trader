FROM python:3.11-slim

WORKDIR /app

# 系统依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc g++ && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ta-requirements.txt ./
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ \
    --trusted-host mirrors.aliyun.com \
    --timeout 120 \
    -r requirements.txt \
    -r ta-requirements.txt

COPY . .

ENV PYTHONPATH=/app:/ta
ENV PYTHONUNBUFFERED=1

# 代码版本注入点（规格书 §12.3 要求日报/周报/回测带正确提交号）。
# 容器里没有 .git 也没有 git 命令，因此必须在构建时把版本写进文件。
# 用法：
#   docker compose build --build-arg CODE_VERSION=$(git rev-parse --short HEAD)
ARG CODE_VERSION=unknown
RUN echo "$CODE_VERSION" > /app/CODE_VERSION
ENV CODE_VERSION=${CODE_VERSION}

# 不启用 --reload：生产环境 backend/ 是源码挂载，带上 --reload 会让 uvicorn 在
# 文件一变化时自己重启进程（git pull 之后 API 立刻换成新代码，而 scheduler 容器
# 还在跑旧代码），CODE_VERSION 与实际运行的代码从此对不上。
# 改代码 → 重建/重启容器，是这里唯一该走的路。
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8888"]
