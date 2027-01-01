# Where the commands of a task run: git, Python and Node, and nothing of mindo.
# Build it with: docker build -t mindo-sandbox deploy/sandbox
FROM node@sha256:57701ab7c5e907b8a28c043c4ae5dad66156fc2016bc05602f07d688cf2c0202 AS node

FROM python@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && useradd --uid 10001 --no-create-home --home-dir /work --shell /bin/bash mindo \
    && find / -xdev -perm /6000 -type f -exec chmod a-s {} + && mkdir /work && chown 10001:10001 /work
USER 10001:10001
WORKDIR /work
