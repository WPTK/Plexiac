# syntax=docker/dockerfile:1
# Debian 13 base: its SQLite (3.46) has the FTS5 features the index needs, and its FFmpeg has zscale and libplacebo.
FROM python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS build
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

# The speech reader's program (whisper.cpp) and its two model files. Everything is fetched here, when the image is built,
# and checked against the digests below; the app downloads nothing when it runs. One set of processor variants is built
# and the program picks one at start, so the same image runs on old and new processors.
FROM python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS whisper-build
ARG WHISPER_TAG=v1.9.6
ARG WHISPER_SHA256=7ab15dc88022d2425ad94dcffd8abbf1b6d7018089b4e48d6b40780738e0b445
ARG MODEL_REV=5359861c739e955e79d9a303bcbc70fb988958b1
ARG MODEL_SHA256=4baf70dd0d7c4247ba2b81fafd9c01005ac77c2f9ef064e00dcf195d0e2fdd2f
ARG VAD_REV=9ffd54a1e1ee413ddf265af9913beaf518d1639b
ARG VAD_SHA256=29940d98d42b91fbd05ce489f3ecf7c72f0a42f027e4875919a28fb4c04ea2cf
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /w
RUN curl -fsSL -o src.tar.gz "https://github.com/ggml-org/whisper.cpp/archive/refs/tags/${WHISPER_TAG}.tar.gz" \
    && echo "${WHISPER_SHA256}  src.tar.gz" | sha256sum -c - \
    && tar xzf src.tar.gz --strip-components=1 \
    && cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON -DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON \
       -DGGML_NATIVE=OFF -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_EXAMPLES=ON -DWHISPER_BUILD_SERVER=OFF \
    && cmake --build build -j"$(nproc)" --target whisper-cli \
    && mkdir -p /out/bin /out/lib /out/models \
    && cp build/bin/whisper-cli /out/bin/ \
    && find build -name '*.so*' -exec cp -P {} /out/lib/ \; \
    && curl -fsSL -o /out/models/ggml-base.en-q5_1.bin "https://huggingface.co/ggerganov/whisper.cpp/resolve/${MODEL_REV}/ggml-base.en-q5_1.bin" \
    && echo "${MODEL_SHA256}  /out/models/ggml-base.en-q5_1.bin" | sha256sum -c - \
    && curl -fsSL -o /out/models/ggml-silero-v5.1.2.bin "https://huggingface.co/ggml-org/whisper-vad/resolve/${VAD_REV}/ggml-silero-v5.1.2.bin" \
    && echo "${VAD_SHA256}  /out/models/ggml-silero-v5.1.2.bin" | sha256sum -c -

FROM python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
ARG PLEXIAC_VERSION=dev
ENV PLEXIAC_VERSION=${PLEXIAC_VERSION} \
    PLEXIAC_DATA_DIR=/data \
    PLEXIAC_MEDIA_ROOT=/media \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LP_NUM_THREADS=2 \
    MESA_SHADER_CACHE_DIR=/tmp/mesa
# mesa-vulkan-drivers gives FFmpeg's libplacebo filter a Vulkan device (Dolby Vision profile 5 colour). Only the software
# driver is kept: the hardware ones are about 70 MB that a container without a graphics card cannot use. LP_NUM_THREADS
# above holds that driver to two threads; left alone it starts one for every processor the host shows. It also keeps a
# shader cache under HOME, which is /data and outside the cache limit, so MESA_SHADER_CACHE_DIR moves it to /tmp.
# intel-media-va-driver (Intel) and mesa-va-drivers (AMD) let FFmpeg decode video on a graphics card through VA-API, when
# compose.yaml passes one in; without one they are never loaded. The Intel package exists for x86 only.
# tesseract-ocr with its English data is the picture-subtitle reader's text recognition; the page-direction data that
# comes with it is never used and is removed.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini mesa-vulkan-drivers mesa-va-drivers tesseract-ocr tesseract-ocr-eng \
       $([ "$(dpkg --print-architecture)" = amd64 ] && echo intel-media-va-driver) \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /usr/share/tesseract-ocr/*/tessdata/osd.traineddata \
    && (cd /usr/lib/*-linux-gnu && rm -f libvulkan_intel.so libvulkan_intel_hasvk.so libvulkan_radeon.so \
        libvulkan_nouveau.so libvulkan_virtio.so libvulkan_gfxstream.so) \
    && (cd /usr/share/vulkan/icd.d && ls | grep -v '^lvp_icd.json$' | xargs -r rm -f) \
    && useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin plexiac \
    && mkdir -p /data /media && chown plexiac:plexiac /data \
    # The app installs nothing at run time, so the installer and the libraries bundled inside it do not ship.
    && python -m pip uninstall -y pip
COPY --from=build /install /usr/local
# The speech program looks for its processor libraries beside itself, so it lives in their folder and is linked onto the
# path; ldconfig lets it find the shared libraries it was built with.
COPY --from=whisper-build /out/lib/ /usr/local/lib/whisper/
COPY --from=whisper-build /out/bin/whisper-cli /usr/local/lib/whisper/whisper-cli
COPY --from=whisper-build /out/models/ /opt/models/
RUN ln -s /usr/local/lib/whisper/whisper-cli /usr/local/bin/whisper-cli \
    && echo /usr/local/lib/whisper > /etc/ld.so.conf.d/whisper.conf && ldconfig
USER plexiac
VOLUME ["/data"]
EXPOSE 7539
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:7539/healthz', timeout=4).status == 200 else 1)"]
ENTRYPOINT ["tini", "--"]
CMD ["plexiac", "serve"]
