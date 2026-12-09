FROM rust:1.99.1-bookworm AS build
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

FROM debian:bookworm-slim AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl libssl3 \
    && useradd --create-home --uid 10001 moneyhub \
    && mkdir -p /data /bank-key /helper && chown moneyhub /data /bank-key /helper && chmod 700 /bank-key /helper
COPY --from=build /src/rust/target/release/moneyhub /usr/local/bin/moneyhub
COPY --from=build /src/NOTICES /usr/share/doc/plainbook/NOTICES
COPY LICENSE /usr/share/doc/plainbook/LICENSE
RUN for name in bal spent due subs txn cats trial; do ln -s moneyhub /usr/local/bin/$name; done
ENV MONEYHUB_DATA_DIR=/data \
    MONEYHUB_BIND=0.0.0.0 \
    MONEYHUB_PORT=8151

USER moneyhub
WORKDIR /data
VOLUME /data
EXPOSE 8151
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl --fail --silent --max-time 3 "http://127.0.0.1:${MONEYHUB_PORT}/api/health" >/dev/null
CMD ["moneyhub", "serve"]

FROM python:3.12-slim-bookworm AS plugins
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
