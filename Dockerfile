# syntax=docker/dockerfile:1
# Debian 13 base: its SQLite (3.46) has the FTS5 features the index needs, and its FFmpeg has zscale and libplacebo.
FROM python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
ARG PLEXIAC_VERSION=dev
ENV PLEXIAC_VERSION=${PLEXIAC_VERSION} \
    PLEXIAC_DATA_DIR=/data \
    PLEXIAC_MEDIA_ROOT=/media \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin plexiac \
    && mkdir -p /data /media && chown plexiac:plexiac /data \
    # The app installs nothing at run time, so the installer and the libraries bundled inside it do not ship.
    && python -m pip uninstall -y pip
COPY --from=build /install /usr/local
USER plexiac
VOLUME ["/data"]
EXPOSE 7539
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7539/healthz', timeout=4).status == 200 else 1)"]
ENTRYPOINT ["tini", "--"]
CMD ["plexiac", "serve"]
