# The base image is pinned by digest (E09).  `ubuntu:24.04` is republished
# every week or two, and a new base invalidates every layer below it: of the 14
# weeklies from 2026-10-09 to 2026-12-03, 6 rebuilt the whole image (0 CACHED)
# and every one of those 6 resolved a different `ubuntu:24.04` digest than the
# run before; the cache manifest itself was found each time (`importing cache
# manifest from gha:…`), so it was never an eviction.  Each miss cost ~77 s
# instead of ~11 s, and with the Python dependencies now baked in below it
# would also cost their install.
#
# The price of a pin is that security updates stop arriving by themselves —
# both the base layers and the apt layer below, which is cached until something
# above it changes.  Bump it deliberately, e.g. monthly or on an Ubuntu
# security notice for a package this image installs:
#   docker buildx imagetools inspect ubuntu:24.04 --format '{{json .Manifest.Digest}}'
# and paste the new digest here (the first weekly after a bump rebuilds the
# image once, ~1.5-3 min).  This is the multi-arch index digest, so local arm64
# builds keep working.
ARG BASE_IMAGE=ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive
ENV TZ=Asia/Jerusalem
ENV DJANGO_SETTINGS_MODULE=sefaria.settings
ENV MONGO_HOST=mongodb
ENV MONGO_PORT=27017
ENV MONGO_DB_NAME=sefaria
ENV PIP_NO_CACHE_DIR=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
ENV PYTHONUNBUFFERED=1

# Every network call in a build layer is a single point of failure for the whole
# weekly cycle: a Launchpad 504 inside `add-apt-repository` once killed one four
# minutes in.  apt-get retries through Acquire::Retries, everything else through
# this wrapper.
RUN printf '%s\n' \
    '#!/bin/sh' \
    'for attempt in 1 2 3; do' \
    '  "$@" && exit 0' \
    '  status=$?' \
    '  echo "retry $attempt/3 failed (exit $status): $*" >&2' \
    '  [ "$attempt" -lt 3 ] || exit "$status"' \
    '  sleep $((attempt * 5))' \
    'done' \
    'exit 1' > /usr/local/bin/retry && chmod +x /usr/local/bin/retry

# Install base system dependencies.  24.04 (noble) ships Python 3.12 itself, so
# there is no deadsnakes PPA — and therefore no software-properties-common, no
# gpg-agent and no Launchpad round-trip — in this layer at all.
RUN apt-get -o Acquire::Retries=3 update -y && \
    apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
    aria2 \
    pigz \
    ca-certificates \
    tar \
    zstd \
    wget \
    netcat-openbsd \
    git \
    curl \
    jq \
    unzip \
    python3.12 \
    python3.12-venv \
    python3.12-dev \
    libre2-dev \
    pybind11-dev \
    build-essential \
    cmake \
    ninja-build \
    libpq-dev \
    sudo \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# 24.04 marks the system interpreter externally managed (PEP 668), so the
# pipeline installs into its own virtualenv instead of fighting apt.  It is
# first on PATH, so the plain `python` / `python3` / `pip` the numbered scripts
# already use keep resolving to it, and the image no longer fetches get-pip.py.
ENV VIRTUAL_ENV=/opt/venv
ENV PATH=/opt/venv/bin:$PATH
RUN python3.12 -m venv "$VIRTUAL_ENV"

# Install MongoDB Database Tools (detect architecture).  100.9.4 predates noble,
# so no ubuntu2404 build of the pinned version exists; the jammy build runs
# unchanged here (same libssl 3 soname).
ENV TOOLS_VER=100.9.4
RUN ARCH=$(dpkg --print-architecture) && \
    if [ "$ARCH" = "arm64" ]; then \
        MONGO_ARCH="arm64"; \
    else \
        MONGO_ARCH="x86_64"; \
    fi && \
    TOOLS_DIR="mongodb-database-tools-ubuntu2204-${MONGO_ARCH}-${TOOLS_VER}" && \
    retry wget -q -O "${TOOLS_DIR}.tgz" "https://fastdl.mongodb.org/tools/db/${TOOLS_DIR}.tgz" && \
    tar -xzf "${TOOLS_DIR}.tgz" && \
    mv "${TOOLS_DIR}/bin"/* /usr/local/bin/ && \
    rm -rf "${TOOLS_DIR}"*

# Install GitHub CLI (optional, for releases)
RUN retry curl -fsSL -o /usr/share/keyrings/githubcli-archive-keyring.gpg https://cli.github.com/packages/githubcli-archive-keyring.gpg && \
    chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg && \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | tee /etc/apt/sources.list.d/github-cli.list > /dev/null && \
    apt-get -o Acquire::Retries=3 update && \
    apt-get -o Acquire::Retries=3 install -y gh && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# zstd 1.5.7, built from the upstream release tarball (pinned by sha256) and
# installed to /usr/local/bin, ahead of noble's 1.5.5 on PATH.  Same flags,
# fewer bytes: on the identical 2026-12-03 tar stream, 1.5.7 at -19 wrote
# 990,828,023 B where the runner's 1.5.5 wrote 1,003,596,125 B (-1.27%,
# issue #8 E03 benchmark).  That pays back most of the +1.6% that step 17's
# move from -19 to -18 costs, so the archive stays about the size it was while
# the longest stage of the job gets about a quarter faster.  The output is
# still a standard zstd frame with a window <= 2^27, which every consumer's
# decoder (zstd CLI via tar, zstd-jni) reads with its default limits; step 17
# checks the level/window bounds itself.  `zstd -H` lists `-T#` only when the
# binary was compiled with ZSTD_MULTITHREAD (zstdcli.c), so a build that
# silently lost threading - and with it 3/4 of step 17's speed - fails here.
ENV ZSTD_VERSION=1.5.7
ENV ZSTD_SHA256=eb33e51f49a15e023950cd7825ca74a4a2b43db8354825ac24fc1b7ee09e6fa3
RUN retry curl -fsSL -o /tmp/zstd.tar.gz \
        "https://github.com/facebook/zstd/releases/download/v${ZSTD_VERSION}/zstd-${ZSTD_VERSION}.tar.gz" && \
    echo "${ZSTD_SHA256}  /tmp/zstd.tar.gz" | sha256sum -c - && \
    tar -xzf /tmp/zstd.tar.gz -C /tmp && \
    make -C "/tmp/zstd-${ZSTD_VERSION}" -j"$(nproc)" zstd-release && \
    install -m 0755 "/tmp/zstd-${ZSTD_VERSION}/programs/zstd" /usr/local/bin/zstd && \
    rm -rf /tmp/zstd.tar.gz "/tmp/zstd-${ZSTD_VERSION}" && \
    zstd -V | grep -F "v${ZSTD_VERSION}" && \
    zstd -H | grep -q -- '-T#' && \
    printf 'probe' | zstd -q -19 --long=27 -T2 -c | zstd -q -d -c | grep -qx probe

# Sefaria-Project's Python dependencies, baked into the image (E08).  They used
# to be installed by step 07 in the entrypoint on every run — ~75 s in run
# 47136540548, including three `git clone`s of git+https requirements — where
# BuildKit can never cache them.  release.yml resolves the upstream commit once
# (resolve_sefaria_project_ref.sh) and drops that commit's requirements.txt
# into build/sefaria-requirements/; this layer is keyed on those bytes (plus
# the two install scripts), so a week in which upstream did not touch
# requirements.txt is a cache hit.  It sits above `COPY *.sh *.py` on purpose:
# editing a pipeline script must not reinstall 240 packages.
#
# The directory is tracked through its .gitignore, so this COPY always has a
# source.  Without the resolve step (a local `docker compose up`, a plain
# `docker build`) it holds no requirements.txt, nothing is baked, and step 07
# installs at runtime exactly as before.  The copy kept in the venv is what
# step 07 compares the runtime checkout's requirements.txt against, byte for
# byte, before it skips pip.
COPY build/sefaria-requirements/ /opt/sefaria-build/requirements/
COPY 07_pip_install_requirements.sh 08_fallback_built_google_re2.sh /opt/sefaria-build/
RUN cd /opt/sefaria-build && \
    if [ -s requirements/requirements.txt ]; then \
        # A failed bake must never fail the image: master installed at run
        # time from the full checkout, and still does whenever no marker is
        # written (e.g. upstream starts using `-r other.txt` / `-e ./pkg`,
        # which a lone requirements.txt here cannot resolve).  The venv is
        # emptied so a half-finished install cannot leak into that path.
        if { bash ./07_pip_install_requirements.sh requirements || \
             bash ./08_fallback_built_google_re2.sh requirements; }; then \
            cp requirements/requirements.txt "$VIRTUAL_ENV/.sefaria-requirements.txt"; \
        else \
            echo "⚠️  Baking Sefaria's requirements failed; step 07 installs them at runtime." && \
            python3.12 -m venv --clear "$VIRTUAL_ENV"; \
        fi; \
    else \
        echo "No Sefaria-Project requirements in the build context; step 07 installs them at runtime."; \
    fi

# The upstream commit those requirements came from.  Step 05 checks this commit
# out when SEFARIA_PROJECT_REF is not set, so the runtime checkout is exactly
# the one whose dependencies are installed.  Its own layer, below the pip one:
# the SHA changes on nearly every upstream push.
COPY build/sefaria-ref/ /opt/sefaria-build/ref/

WORKDIR /app

# Copy all scripts and Python files
COPY *.sh *.py ./
# Data the pipeline reads at run time: the collections the export was profiled
# to read (create_critical_indexes.py's default `read` index set).  Without it
# the index pass falls back to the full upstream set — safe, but 4-6 min slower.
COPY export_read_collections.json ./

# Make all scripts executable
RUN chmod +x *.sh

# Create exports and output directories
RUN mkdir -p /app/exports /app/output
ENV SEFARIA_EXPORT_PATH=/app/exports

# Copy entrypoint script
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# Recorded in output/provenance/environment.json.  Declared last so the value
# is not part of any expensive layer's cache key.
ARG BASE_IMAGE
ENV EXPORTER_BASE_IMAGE=${BASE_IMAGE}

ENTRYPOINT ["/app/entrypoint.sh"]
