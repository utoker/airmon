# The airmon server and its dashboard in one image. Stage one builds web/
# into static files. Stage two runs the FastAPI server, which serves them
# when AIRMON_STATIC_DIR is set, the same app the Pi runs under systemd.
# Nothing here is tied to one CPU: it builds for linux/amd64 and linux/arm64.
#
# The same image is the cloud replica on AWS Lambda (docs/cloud-replica.md):
# it carries boto3 for the DynamoDB store and the Lambda Web Adapter, and
# Lambda sets AIRMON_STORE=dynamodb. Anywhere else both sit unused.

# The dashboard build only emits static files, so it runs on the build
# machine's own platform even when the image targets another one.
FROM --platform=$BUILDPLATFORM node:22-trixie-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.13-slim-trixie
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore
WORKDIR /app
# requirements-cloud.txt is requirements.txt plus boto3, which only the
# replica imports.
COPY server/requirements.txt server/requirements-cloud.txt ./
RUN pip install -r requirements-cloud.txt
COPY server/app/ ./app/
COPY --from=web /web/dist/ ./static/

# A fixed non-root user. It owns /data, where the database lives, so a fresh
# named volume mounted there is writable too.
RUN groupadd --gid 10001 airmon \
    && useradd --uid 10001 --gid airmon --no-create-home --shell /usr/sbin/nologin airmon \
    && mkdir /data \
    && chown airmon:airmon /data
USER airmon

# The Lambda Web Adapter. Lambda starts anything in /opt/extensions next to
# the container's command; the adapter then passes each Lambda request to the
# server over HTTP, on the port uvicorn listens on below, once /api/health
# answers. Outside Lambda nothing runs it.
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 /lambda-adapter /opt/extensions/lambda-adapter

ENV AIRMON_DB_PATH=/data/server.db \
    AIRMON_STATIC_DIR=/app/static \
    AWS_LWA_PORT=8000 \
    AWS_LWA_READINESS_CHECK_PATH=/api/health
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --start-interval=1s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
