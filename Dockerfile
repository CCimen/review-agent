ARG HERMES_IMAGE=nousresearch/hermes-agent:v2026.9.7@sha256:63bfb6d732f49a55d453e801057273785cc61e0f6ee43db3fa2f2a79846301b7
ARG REVIEW_AGENT_UV_IMAGE=ghcr.io/astral-sh/uv:0.12.7-python3.13-trixie@sha256:767ae9f0bb33c54c8b6d1fc7e1ec842f85b18146936d7d0b9f16a357cec4f3fe
FROM ${REVIEW_AGENT_UV_IMAGE} AS review_agent_uv
# The package's wheel is built here, so the build backend that pyproject.toml
# pins runs in this stage and never enters the image.
COPY pyproject.toml LICENSE NOTICE.md /source/
COPY src/review_agent/ /source/src/review_agent/
RUN uv build --no-config --no-cache --wheel --out-dir /dist /source
FROM ${HERMES_IMAGE}

ARG HERMES_IMAGE
ENV REVIEW_AGENT_HERMES_IMAGE=${HERMES_IMAGE}

USER root
# A digest pin makes the upstream filesystem reproducible, but security fixes
# published after that image was built still need to be applied to the release
# candidate. The configured review gateway uses Python; Hermes' frontend builds
# and npm-based tools are disabled. Remove their unused dependency trees.
# The managed reviewer uses HTTPS, text and prebuilt graph parsers. Remove
# unused SSH, XML, compiler and media packages, including the RIST libraries.
RUN apt-get -o Acquire::Retries=3 update \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 upgrade \
        -y --no-install-recommends \
    && DEBIAN_FRONTEND=noninteractive apt-get purge \
        -y linux-libc-dev openssh-client libxml2 librist4 libmbedcrypto16 \
    && rm -rf /var/lib/apt/lists/* \
        /usr/local/lib/node_modules/npm /opt/hermes/node_modules \
    && rm -f /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/uvx
COPY --chmod=0755 --from=review_agent_uv /usr/local/bin/uv /usr/local/bin/uv
COPY --chown=root:root requirements.txt /opt/review-agent-requirements.txt
COPY --chown=root:root requirements/requirements-hermes.txt /opt/review-agent-hermes-requirements.txt
# Hermes' project overrides must not replace Review Agent's dependency pins.
RUN uv pip install --no-config --no-cache --python /opt/hermes/.venv/bin/python \
        --requirement /opt/review-agent-requirements.txt \
        --requirement /opt/review-agent-hermes-requirements.txt

# Graph parsing runs in a separate service and environment. Its dependencies do
# not change the Hermes or gateway interpreter, and no CPU model is downloaded.
COPY --chown=root:root requirements/requirements-code-graph.txt /opt/review-agent-code-graph-requirements.txt
RUN uv venv --python /opt/hermes/.venv/bin/python /opt/review-agent-code-graph \
    && uv pip install --no-config --no-cache --python /opt/review-agent-code-graph/bin/python \
        --require-hashes --requirement /opt/review-agent-code-graph-requirements.txt \
    && mkdir -p /var/lib/review-agent-code-graph \
    && chown 10000:10000 /var/lib/review-agent-code-graph

# The repository keeps these apart; the image keeps the one directory that
# compose files, the Helm chart and the documentation name.
COPY --chown=hermes:hermes hermes/install.py hermes/install.sh hermes/config.yaml /opt/review-agent-bootstrap/
COPY --chown=hermes:hermes hermes/patches/ /opt/review-agent-bootstrap/hermes/
COPY --chown=hermes:hermes profiles/ /opt/review-agent-bootstrap/profiles/
ARG REVIEW_AGENT_VERSION=development
ARG REVIEW_AGENT_REVISION=unknown
LABEL org.opencontainers.image.version=$REVIEW_AGENT_VERSION \
      org.opencontainers.image.revision=$REVIEW_AGENT_REVISION
# Keep inference and quota reads bound to the selected account. Check upstream
# source before applying the pinned changes to its existing owners.
RUN printf '%s\n' \
        '1fae4b096f75878de687c8f1f6554b2458321a437a2febae45e317e58e3bb0b1  /opt/hermes/agent/auxiliary_client.py' \
        '57baab45e75e871b8dc150a1c0511a3f5ac2d3450faccfb5580a64e039a0f46a  /opt/hermes/agent/account_usage.py' \
        | sha256sum -c - \
    && git -C /opt/hermes apply --check /opt/review-agent-bootstrap/hermes/auxiliary-no-fallback.patch \
    && git -C /opt/hermes apply /opt/review-agent-bootstrap/hermes/auxiliary-no-fallback.patch \
    && git -C /opt/hermes apply --unidiff-zero --check /opt/review-agent-bootstrap/hermes/account-usage.patch \
    && git -C /opt/hermes apply --unidiff-zero /opt/review-agent-bootstrap/hermes/account-usage.patch
# The image holds one copy of the package, installed. The commands and the
# profile installer import it from the Hermes environment, and the installer
# copies it from there into the Hermes home as the plugin. The graph indexer
# imports it from its own environment. --no-deps keeps both on the pins above.
# Compose files, the Helm chart and the documentation call the commands in
# /usr/local/bin. The webhook agent cannot reach them because file, terminal,
# and code execution are disabled.
RUN --mount=type=bind,from=review_agent_uv,source=/dist,target=/dist \
    uv pip install --no-config --no-cache --python /opt/hermes/.venv/bin/python \
        --no-deps /dist/*.whl \
    && uv pip install --no-config --no-cache --python /opt/review-agent-code-graph/bin/python \
        --no-deps /dist/*.whl \
    && ln -s /opt/hermes/.venv/bin/review-agent-* /usr/local/bin/ \
    && chmod 0755 /opt/review-agent-bootstrap/install.sh \
    /opt/review-agent-bootstrap/install.py

# Hermes runs s6-overlay as PID 1, which must start as root to initialize /run
# and then drops privileges to the unprivileged hermes user (uid 10000) on its
# own. Do NOT add `USER hermes` here: a non-root PID 1 leaves s6 unable to chown
# /run, and the container crash-loops at preinit (exit code 100). The gateway
# still runs unprivileged via that s6-managed privilege drop.
