# Agent eval runner: the pinned OpenClaw, Python, and the fake house.
# The agent's exec tool runs in this container, never on the box.
# Build from a directory holding only scripts/, config/ and src/ (no secrets):
#   docker build -t homebrain-evals -f scripts/evals/Dockerfile \
#     --build-arg OPENCLAW_VERSION="$(jq -r .openclaw.version config/versions.json)" .
# How to run it: docs/plans/AGENT_EVALS.md section 7.
FROM node:24-bookworm-slim
ARG OPENCLAW_VERSION
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g "openclaw@${OPENCLAW_VERSION:?pass --build-arg OPENCLAW_VERSION}"
RUN useradd --create-home eval
COPY scripts /evals/scripts
COPY config /evals/config
# ha_watch.py, which the fake self server imports, needs src/activation.py.
COPY src /evals/src
USER eval
WORKDIR /data
ENV TZ=Europe/Berlin
ENTRYPOINT ["python3", "/evals/scripts/evals/evals.py"]
