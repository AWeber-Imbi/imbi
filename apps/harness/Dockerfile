# The runner pod image (ADR 0022). Build from the repository root:
#   docker build -f apps/harness/Dockerfile --target runtime .
# The isolation target adds the P5a test suite and stub.
ARG PYTHON_VERSION=3.14

FROM python:${PYTHON_VERSION}-slim AS builder

# pip 26.2.2 and uv 0.13.5 drop the eMudhra root from their bundled CA
# stores (key compromise, 2026-10-19); uv downloads every dependency.
RUN pip install --no-cache-dir --upgrade 'pip>=26.2.2' 'uv>=0.13.5'
WORKDIR /src
# uv needs every workspace member to read the lock file.
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY libraries/ libraries/
COPY apps/ apps/
COPY plugins/ plugins/
ENV UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app UV_PYTHON_DOWNLOADS=never
RUN uv sync --frozen --no-dev --no-editable --package imbi-harness
# Extra packages for the callable actions of swarm definitions (ADR
# 0029). Each line has a pinned version and a hash; see the file.
RUN if grep -qv '^\s*\(#\|$\)' apps/harness/swarm-packages.txt; then \
      uv pip install --python /app/bin/python --require-hashes --no-deps \
        -r apps/harness/swarm-packages.txt; \
    fi

# crane: the docker extract action of swarm definitions reads image
# files without a docker daemon.
FROM python:${PYTHON_VERSION}-slim AS crane
ARG TARGETARCH
ARG CRANE_VERSION=v0.20.6
ADD https://github.com/google/go-containerregistry/releases/download/${CRANE_VERSION}/go-containerregistry_Linux_x86_64.tar.gz /tmp/crane-amd64.tar.gz
ADD https://github.com/google/go-containerregistry/releases/download/${CRANE_VERSION}/go-containerregistry_Linux_arm64.tar.gz /tmp/crane-arm64.tar.gz
RUN echo 'c1d593d01551f2c9a3df5ca0a0be4385a839bd9b86d4a76e18d7b17d16559127  /tmp/crane-amd64.tar.gz' | sha256sum -c - \
 && echo 'fc0515857bc38e4ddd2d37a5ab03fb5959449c7b2d4ad759bcc1174ac0cad91b  /tmp/crane-arm64.tar.gz' | sha256sum -c - \
 && tar -xzf /tmp/crane-${TARGETARCH}.tar.gz -C /usr/local/bin crane

FROM python:${PYTHON_VERSION}-slim AS runtime

# git clones the workspace; gh is the model's GitHub client (H19).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates gh git tini \
 && rm -rf /var/lib/apt/lists/*

# The base image's pip ships in the image (and the model can run it), and
# uv runs the plugin MCP servers that start with `uv run`: use versions
# whose CA bundles do not trust the eMudhra root.
RUN pip install --no-cache-dir --upgrade 'pip>=26.2.2' 'uv>=0.13.5'

# git and gh use the Debian store. Debian 13 still trusts the two eMudhra
# roots that Mozilla removed after the 2026-10-19 key compromise, so
# deselect them, as certifi and uv do. A no-op once Debian ships the
# removal; the check fails the build if either root is still trusted.
RUN sed -i -E 's#^(mozilla/emSign_(Root_CA_-_C1|ECC_Root_CA_-_C3)\.crt)$#!\1#' \
      /etc/ca-certificates.conf \
 && update-ca-certificates --fresh \
 && ! ls /etc/ssl/certs | grep -E 'emSign_(Root_CA_-_C1|ECC_Root_CA_-_C3)'

# Only runner and executor are in harness-ipc, the group of the
# executor socket.
RUN groupadd -g 10010 harness-ipc \
 && groupadd -g 10001 runner \
 && useradd -u 10001 -g runner -G harness-ipc -M -d /nonexistent -s /usr/sbin/nologin runner \
 && groupadd -g 10002 executor \
 && useradd -u 10002 -g executor -G harness-ipc -M -d /nonexistent -s /usr/sbin/nologin executor \
 && groupadd -g 10003 agent \
 && useradd -u 10003 -g agent -M -d /work -s /bin/sh agent

COPY --from=builder /app /app
COPY --from=crane /usr/local/bin/crane /usr/local/bin/crane
COPY --chmod=0755 apps/harness/agent-cli /usr/local/bin/agent-cli
COPY --chmod=0755 apps/harness/git-credential-fd /usr/local/libexec/git-credential-fd
COPY --chmod=0755 apps/harness/git-credential-env /usr/local/libexec/git-credential-env
# agent must not read the CLI binary: then execve makes the CLI not
# dumpable, so the model's Bash (also agent) cannot open the CLI's stdio
# pipes through /proc/<pid>/fd, read its memory, or ptrace it (#1460).
RUN mkdir -p /usr/local/libexec /work /run/creds /run/executor /run/plugins \
 && ln -s "$(/app/bin/python -c 'import claude_agent_sdk, pathlib; print(pathlib.Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")')" /usr/local/libexec/claude \
 && chmod 0711 "$(readlink -f /usr/local/libexec/claude)" \
 && chown agent:agent /work \
 && find / -xdev -perm /6000 -type f -exec chmod a-s {} +

ENV PATH="/app/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["tini", "--", "imbi-harness"]

FROM runtime AS isolation
COPY apps/harness/isolation/ /opt/isolation/
