FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ \
    --trusted-host mirrors.aliyun.com --timeout 120 \
    -r requirements.txt
COPY main.py .
# 测试也带进镜像 —— 否则只能靠 docker cp 临时塞进去，重建就没了，
# 「跑一下测试」这件事就变成了摆设
COPY test_breaker.py .
EXPOSE 8079
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8079"]
