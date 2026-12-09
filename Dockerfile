# Base images are pinned by digest. To update one, change its tag and digest together
# (docker buildx imagetools inspect IMAGE:TAG prints the digest).
FROM rust:1.99.1-bookworm@sha256:e6f2cff35d0f309acf8433b4f05878ed77092602c5065cc81801177da0bb3a9c AS build
RUN apt-get update && apt-get install -y --no-install-recommends libssl-dev pkg-config python3
WORKDIR /src
COPY rust ./rust
COPY moneyhub_oss/static ./moneyhub_oss/static
COPY moneyhub_oss/builtin_sort.json ./moneyhub_oss/builtin_sort.json
ARG CARGO_BUILD_JOBS=2
RUN CARGO_BUILD_JOBS=$CARGO_BUILD_JOBS cargo build --locked --release \
    --manifest-path rust/Cargo.toml -p server --bin moneyhub --features workers/bundled
# License notices for everything compiled into the binary (crates, C code, font, icons).
COPY tools/third_party_rust.py ./tools/
COPY tools/licenses ./tools/licenses
RUN python3 tools/third_party_rust.py --notices /src/NOTICES

# The release program for Linux: one static binary (musl, OpenSSL and SQLite built in) that runs on any distro.
# tools/release/build-linux.sh exports it with `--target static-bin --output type=local,dest=...`.
FROM rust:1.99.1-alpine@sha256:44819b27be4c97b0e4d7203bd2e02c4820f97700211b6a37fb4c246a2de59383 AS static-build
RUN apk add --no-cache musl-dev perl make python3
WORKDIR /src
COPY rust ./rust
COPY moneyhub_oss/static ./moneyhub_oss/static
COPY moneyhub_oss/builtin_sort.json ./moneyhub_oss/builtin_sort.json
ARG CARGO_BUILD_JOBS=2
# Without debug symbols: about half the download. Panic messages still name the file and line.
RUN CARGO_BUILD_JOBS=$CARGO_BUILD_JOBS CARGO_PROFILE_RELEASE_STRIP=symbols cargo build --locked --release \
    --manifest-path rust/Cargo.toml -p server --bin moneyhub --features workers/bundled,platform/vendored-openssl
COPY tools/third_party_rust.py ./tools/
COPY tools/licenses ./tools/licenses
RUN python3 tools/third_party_rust.py --notices /src/NOTICES \
    --features workers/bundled,platform/vendored-openssl --target "$(uname -m)-unknown-linux-musl"

FROM scratch AS static-bin
COPY --from=static-build /src/rust/target/release/moneyhub /src/NOTICES /

FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e AS base
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl libssl3 \
    && useradd --create-home --uid 10001 moneyhub \
    && mkdir -p /data /bank-key /helper && chown moneyhub /data /bank-key /helper && chmod 700 /bank-key /helper
COPY LICENSE /usr/share/doc/plainbook/LICENSE
ENV MONEYHUB_DATA_DIR=/data \
    MONEYHUB_BIND=0.0.0.0 \
    MONEYHUB_PORT=8151
WORKDIR /data
VOLUME /data
EXPOSE 8151
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl --fail --silent --max-time 3 "http://127.0.0.1:${MONEYHUB_PORT}/api/health" >/dev/null
CMD ["moneyhub", "serve"]

# Built from source here: what `docker compose up --build` uses in a copy of this repository.
FROM base AS runtime
COPY --from=build /src/rust/target/release/moneyhub /usr/local/bin/moneyhub
COPY --from=build /src/NOTICES /usr/share/doc/plainbook/NOTICES
RUN for name in plainbook bal spent due subs txn cats trial; do ln -s moneyhub /usr/local/bin/$name; done
USER moneyhub

# The published image (ghcr.io/ken-jee/plainbook): the release workflow's static binaries, one per platform,
# passed in as `--build-context dist=DIR` with DIR/amd64/ and DIR/arm64/ each holding moneyhub and NOTICES.
FROM base AS prebuilt
ARG TARGETARCH
COPY --from=dist ${TARGETARCH}/moneyhub /usr/local/bin/moneyhub
COPY --from=dist ${TARGETARCH}/NOTICES /usr/share/doc/plainbook/NOTICES
RUN chmod 755 /usr/local/bin/moneyhub \
    && for name in plainbook bal spent due subs txn cats trial; do ln -s moneyhub /usr/local/bin/$name; done
USER moneyhub

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS plugins
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl libssl3 \
    && pip install --no-cache-dir cryptography \
    && useradd --create-home --uid 10001 moneyhub \
    && mkdir -p /data /bank-key /helper && chown moneyhub /data /bank-key /helper && chmod 700 /bank-key /helper
COPY --from=runtime /usr/local/bin/ /usr/local/bin/
COPY --from=runtime /usr/share/doc/plainbook/ /usr/share/doc/plainbook/
COPY moneyhub_oss /opt/moneyhub/plugin-host/moneyhub_oss
COPY plugins /opt/moneyhub/plugin-host/plugins
ENV MONEYHUB_DATA_DIR=/data \
    MONEYHUB_BIND=0.0.0.0 \
    MONEYHUB_PORT=8151 \
    PYTHONPATH=/opt/moneyhub/plugin-host:/opt/moneyhub/plugin-host/plugins \
    PYTHONDONTWRITEBYTECODE=1
USER moneyhub
WORKDIR /data
VOLUME /data
EXPOSE 8151
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl --fail --silent --max-time 3 "http://127.0.0.1:${MONEYHUB_PORT}/api/health" >/dev/null
CMD ["moneyhub", "serve"]

FROM runtime AS core
