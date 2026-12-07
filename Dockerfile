# quality-report CI image: the CLI plus the analysis tools it shells out to.
# amd64 only. No USER directive on purpose: Woodpecker steps share a root-owned
# workspace; the GitHub composite action passes --user itself.
# The base is the official Python 3.13 image so vulture parses 3.12+ syntax (PEP 695
# generics and the like); Node 22 for jscpd is copied in from the official Node image.
# Base images are pinned by digest (the multi-arch index; Dependabot bumps them), Python
# packages come from docker/requirements.txt with hashes, and jscpd's npm tree from
# docker/package-lock.json. The apt packages are not pinned: they come from the current
# bookworm repositories and can change between rebuilds. The README says how to
# regenerate the locks.
FROM docker.io/library/node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS node

FROM docker.io/library/node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS machete
ARG MACHETE_VERSION=0.9.2
ARG MACHETE_SHA256=48200087f54c55aabcd4db4af1e25742b49846c02a1b1bfa134711945b35b2e9
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && curl -fsSL -o /tmp/machete.tgz \
       "https://github.com/bnjbvr/cargo-machete/releases/download/v${MACHETE_VERSION}/cargo-machete-v${MACHETE_VERSION}-x86_64-unknown-linux-musl.tar.gz" \
    && echo "${MACHETE_SHA256}  /tmp/machete.tgz" | sha256sum -c - \
    && tar -xzf /tmp/machete.tgz -C /tmp --strip-components=1 \
       "cargo-machete-v${MACHETE_VERSION}-x86_64-unknown-linux-musl/cargo-machete"

FROM docker.io/library/python:3.13.16-slim-bookworm@sha256:73aa5faee130c60da030e105ec971ccf57473fbd22ce73bd6fc9ba99a40b838d
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY docker/package.json docker/package-lock.json /opt/jscpd/
RUN cd /opt/jscpd \
    && npm ci --omit=dev --no-audit --no-fund \
    && npm cache clean --force \
    && ln -s /opt/jscpd/node_modules/.bin/jscpd /usr/local/bin/jscpd
COPY --from=machete /tmp/cargo-machete /usr/local/bin/cargo-machete
COPY docker/requirements.txt /tmp/requirements.txt
RUN python3.13 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --require-hashes --only-binary=:all: \
       -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY . /src
# The project itself: no dependencies (the lock has them; pip check fails the build if
# pyproject.toml needs a package the lock lacks, though not a missing extra) and no build
# isolation, so the build uses the locked setuptools instead of fetching one.
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps --no-build-isolation /src \
    && /opt/venv/bin/pip check \
    && rm -rf /src
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /work
