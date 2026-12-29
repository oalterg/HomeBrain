# The agent's web browser: camofox-browser (jo-inc, MIT) driving Camoufox, a
# Firefox fork that sites detect as an ordinary browser. Built on the box from
# the pins in config/versions.json (scripts/common.sh: ensure_camofox), so no
# third-party image runs here. It renders untrusted pages, so it runs in a
# container with no host mounts and a fresh profile on every start.
FROM node:22.23.5-trixie-slim

ARG CAMOFOX_REPO
ARG CAMOFOX_COMMIT
ARG CAMOUFOX_VERSION
ARG CAMOUFOX_RELEASE
ARG CAMOUFOX_URL
ARG CAMOUFOX_SHA256

# Firefox's runtime libraries, as upstream's Dockerfile lists them, without
# yt-dlp: HomeBrain turns the YouTube plugin off. The last line of packages
# shows the browser to a person (handover/index.js, src/browser_view.py).
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgtk-3-0 libdbus-glib-1-2 libxt6 libasound2 libx11-xcb1 libxcomposite1 \
        libxcursor1 libxdamage1 libxfixes3 libxi6 libxrandr2 libxrender1 libxss1 \
        libxtst6 libegl1 libgl1-mesa-dri libgbm1 xvfb \
        fonts-liberation fonts-noto-color-emoji fontconfig \
        ca-certificates curl unzip git util-linux \
        procps socat x11vnc xdotool \
    && rm -rf /var/lib/apt/lists/*

# The browser is read-only in /opt/camoufox. Its launcher keeps the fingerprint
# model and the font configuration it writes at every start in XDG_CACHE_HOME.
ENV CAMOUFOX_EXECUTABLE=/opt/camoufox/camoufox-bin
ENV XDG_CACHE_HOME=/opt/camoufox-cache

# Camoufox from its author's release, checked against the pinned digest.
# Upstream downloads it without a checksum. uBlock Origin is part of it: fewer
# ads means smaller snapshots for the agent.
RUN mkdir -p /opt/camoufox \
    && curl -fsSL -o /tmp/camoufox.zip "$CAMOUFOX_URL" \
    && echo "${CAMOUFOX_SHA256}  /tmp/camoufox.zip" | sha256sum -c - \
    && (unzip -q /tmp/camoufox.zip -d /opt/camoufox || true) \
    && rm /tmp/camoufox.zip \
    && printf '{"version":"%s","release":"%s"}\n' "$CAMOUFOX_VERSION" "$CAMOUFOX_RELEASE" > /opt/camoufox/version.json \
    && chmod -R a+rX,go-w /opt/camoufox \
    && test -x "$CAMOUFOX_EXECUTABLE" \
    && grep -qx "Version=${CAMOUFOX_VERSION}-${CAMOUFOX_RELEASE}" /opt/camoufox/application.ini \
    && test -n "$(ls -A /opt/camoufox/addons)"

# camofox-browser at the pinned commit, unmodified. CAMOFOX_SKIP_DOWNLOAD keeps
# its postinstall from fetching Camoufox a second time. better-sqlite3 is
# compiled here rather than fetched as a prebuilt binary.
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends build-essential python3 \
    && git init -q . \
    && git fetch -q --depth 1 "$CAMOFOX_REPO" "$CAMOFOX_COMMIT" \
    && git checkout -q FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "$CAMOFOX_COMMIT" \
    && rm -rf .git \
    && CAMOFOX_SKIP_DOWNLOAD=1 npm_config_build_from_source=true npm ci --omit=dev \
    && npm cache clean --force \
    && apt-get purge -y --auto-remove build-essential python3 \
    && rm -rf /var/lib/apt/lists/*

# The server answers /health even when it cannot start a browser, so a bundle it
# would refuse has to fail here.
RUN node --input-type=module -e \
        "import { prepareExternalCamoufoxExecutable as check } from './lib/camoufox-executable.js'; check(process.env.CAMOUFOX_EXECUTABLE);"

# The fingerprint model, which the launcher would otherwise download on first
# use. It checks the model's own pinned sha256.
RUN node --input-type=module -e \
        "import 'camoufox'; import { ensureModel } from 'fpgen-js'; await ensureModel();"

# No page zoom. A pinch on a phone would zoom out to 20 %, and the handover finds
# a page's window by coordinates that the zoom scales.
RUN printf 'defaultPref("zoom.minPercent", 100);\ndefaultPref("zoom.maxPercent", 100);\n' \
        >> /opt/camoufox/camoufox.cfg

# Plugins off: YouTube (yt-dlp), persistence (a profile on disk) and VNC, which
# leaves a port open. HomeBrain's own are `handover` and `upload`.
COPY camofox.config.json /app/camofox.config.json
COPY handover /app/plugins/handover
COPY upload /app/plugins/upload

ENV NODE_ENV=production
ENV CAMOFOX_PORT=9377
ENV HOME=/home/camofox
RUN useradd -u 10001 -m -d /home/camofox -s /usr/sbin/nologin camofox \
    && chown -R camofox: /opt/camoufox-cache
USER camofox
EXPOSE 9377
# Upstream caps the heap at 128 MB, and a few heavy pages in a row crash that.
CMD ["node", "--max-old-space-size=512", "server.js"]
