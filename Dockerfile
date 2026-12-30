# syntax=docker/dockerfile:1
# Comic Sol Studio container image.
#
# The native engine binary is NOT built inside this image: supply the
# pinned `comic-sol` executable on the build context at `engine/comic-sol`
# (see docs/container-deployment.md for how to produce it). Runtime deps
# install from the hash-locked requirements file on linux/amd64; other
# architectures resolve the pure-Python wheel normally.
ARG PYTHON_IMAGE=python:3.12-slim

FROM ${PYTHON_IMAGE} AS builder
WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY comic_sol_web ./comic_sol_web
RUN pip install --no-cache-dir "build==1.5.0" "setuptools==84.0.0" \
    && python -m build --no-isolation --wheel .

FROM ${PYTHON_IMAGE} AS runtime
ARG TARGETARCH=amd64
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    COMIC_SOL_BIN=/usr/local/bin/comic-sol \
    COMIC_SOL_WEB_DATA_ROOT=/data \
    COMIC_SOL_WEB_HOST=0.0.0.0 \
    COMIC_SOL_WEB_CONTAINER_BIND=1 \
    COMIC_SOL_WEB_PORT=8765

RUN useradd --system --uid 10001 --create-home comic-sol \
    && mkdir -p /data \
    && chown comic-sol:comic-sol /data

COPY requirements/locks /tmp/locks
COPY --from=builder /build/dist/ /tmp/wheels/
# Pinned native engine binary supplied on the build context.
COPY engine/comic-sol /usr/local/bin/comic-sol
RUN chmod 0555 /usr/local/bin/comic-sol \
    && if [ "$TARGETARCH" = "amd64" ]; then \
         pip install --no-cache-dir --require-hashes -r /tmp/locks/web-linux-x86_64.txt; \
       fi \
    && pip install --no-cache-dir /tmp/wheels/*.whl \
    && rm -rf /tmp/locks /tmp/wheels

USER comic-sol
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz',timeout=4).status==200 else 1)"

CMD ["python", "-m", "comic_sol_web"]
