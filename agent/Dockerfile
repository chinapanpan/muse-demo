FROM --platform=linux/amd64 public.ecr.aws/docker/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AWS_REGION=ap-northeast-1 \
    AWS_DEFAULT_REGION=ap-northeast-1 \
    DOCKER_CONTAINER=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY main.py ./
COPY muse/ ./muse/
COPY knowledge/ ./knowledge/
COPY mock_docs/ ./mock_docs/

RUN useradd --create-home --uid 1000 bedrock_agentcore && chown -R bedrock_agentcore /app
USER bedrock_agentcore

EXPOSE 8080

CMD ["python", "main.py"]
