# docker build -t ghcr.io/lene/go-3/server .
# docker run [--net=host] -t ghcr.io/lene/go-3/server:latest
# hardened: docker run --read-only --tmpfs /tmp -v go3d-saves:/go-3/saves -p 6030:6030 <image>

FROM sbtscala/scala-sbt:eclipse-temurin-27.0.1.1_4_1.x AS builder
ARG version=0.7.113

WORKDIR /go-3
COPY . /go-3
RUN ci/sbt-retry.sh "Universal / packageBin"
RUN ci/apt-retry.sh update && ci/apt-retry.sh install -y --no-install-recommends unzip \
    && rm -rf /var/lib/apt/lists/*
RUN unzip -oq /go-3/target/universal/go-3d-${version}.zip
RUN mv go-3d-${version}/??? . && rm -r go-3d-*.*.* target

FROM eclipse-temurin:27-jre@sha256:e75a6c838b4ae25e225bd1c3d9cec1e705a2f451ab766b14315b93882623267d
ARG version=0.7.113
ENV SAVE_DIR=saves
ENV PORT=6030

WORKDIR /go-3
# the runtime stage has no copy of the repository: the retry script is mounted for this step only
RUN --mount=type=bind,source=ci/apt-retry.sh,target=/usr/local/bin/apt-retry \
    apt-retry update && apt-retry upgrade -y \
    && apt-retry install -y --no-install-recommends curl jq time \
    && rm -rf /var/lib/apt/lists/* \
    && useradd go-3d && mkdir -p "${SAVE_DIR}" && chown -R go-3d .
USER go-3d
COPY --from=builder /go-3/bin /go-3/bin/
COPY --from=builder /go-3/lib /go-3/lib/

EXPOSE ${PORT}
ENTRYPOINT ["/bin/sh", "-c", "exec ./bin/go-server --port $PORT --save-dir $SAVE_DIR"]
HEALTHCHECK CMD curl --fail http://localhost:${PORT}/health