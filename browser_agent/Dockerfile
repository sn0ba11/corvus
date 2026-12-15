# Browser extensions bundled into the managed Sock Browser. Every input is pinned:
# prebuilt release zips by SHA-256, source builds by commit SHA plus lockfile install.
# The same versions, commits and checksums are recorded in upstreams.lock.json.
FROM node:24-bookworm-slim@sha256:115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8 AS ext-base
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git unzip \
    && rm -rf /var/lib/apt/lists/*

FROM ext-base AS ext-prebuilt
ARG SEARCH_BY_IMAGE_URL=https://github.com/dessant/search-by-image/releases/download/v8.5.4/search_by_image-8.5.4-chrome.zip
ARG SEARCH_BY_IMAGE_SHA256=33789e34abf0687be9cb6a1106769d2a92046ed669d0139b46cd0ba157080807
ARG ARCHIVEWEB_URL=https://github.com/webrecorder/archiveweb.page/releases/download/v0.17.3/ArchiveWeb.page-0.17.3-extension.zip
ARG ARCHIVEWEB_SHA256=a2c186d4a38011100fde2a4b3918126d9cef5853c4fc5d75ba64e46418e9cb09
ARG BUSTER_URL=https://github.com/dessant/buster/releases/download/v3.4.2/buster_captcha_solver_for_humans-3.4.2-chrome.zip
ARG BUSTER_SHA256=f58936352539db7af5b3236bec166229b6e399eb7a000329c023d7db067a104a
RUN set -eu; \
    fetch() { \
        curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --retry 3 --output "/tmp/$1.zip" "$2"; \
        echo "$3  /tmp/$1.zip" | sha256sum --check --strict -; \
        mkdir -p "/out/$1"; \
        unzip -q "/tmp/$1.zip" -d "/out/$1"; \
        test -f "/out/$1/manifest.json"; \
    }; \
    fetch search_by_image "$SEARCH_BY_IMAGE_URL" "$SEARCH_BY_IMAGE_SHA256"; \
    fetch archiveweb_page "$ARCHIVEWEB_URL" "$ARCHIVEWEB_SHA256"; \
    fetch buster "$BUSTER_URL" "$BUSTER_SHA256"

FROM ext-base AS ext-source
ARG INVID_COMMIT=c5cf7db50ab3825e02cdf7c639c0b468d6c9b5cf
ARG SINGLEFILE_COMMIT=728eb23cec6ce2e7bfeaeaa71f55db53d841b0ba
ARG MITAKA_COMMIT=31a7e5f9a2cb786eaaa2666ccddb0a7c92a485be
ENV CI=true \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0
RUN corepack enable \
    && corepack prepare pnpm@10.33.0 --activate
RUN set -eu; \
    checkout() { \
        git init --quiet "/src/$1"; \
        git -C "/src/$1" fetch --quiet --depth 1 "https://github.com/$2.git" "$3"; \
        git -C "/src/$1" checkout --quiet --detach FETCH_HEAD; \
        test "$(git -C "/src/$1" rev-parse HEAD)" = "$3"; \
    }; \
    checkout invid AFP-Medialab/verification-plugin "$INVID_COMMIT"; \
    checkout singlefile gildas-lormeau/SingleFile-MV3 "$SINGLEFILE_COMMIT"; \
    checkout mitaka ninoseki/mitaka "$MITAKA_COMMIT"
# InVID-WeVerify (MIT): pnpm lockfile install, Chrome MV3 production build.
RUN cd /src/invid \
    && pnpm install --frozen-lockfile \
    && pnpm build:chrome:production \
    && mkdir -p /out/invid_weverify \
    && cp -R build/chrome-mv3/. /out/invid_weverify/ \
    && test -f /out/invid_weverify/manifest.json
# Mitaka (MIT): npm lockfile install, WXT Chrome MV3 build (the type-check half of `npm run build` is skipped).
RUN cd /src/mitaka \
    && npm ci \
    && npm run build-only \
    && mkdir -p /out/mitaka \
    && cp -R .output/chrome-mv3/. /out/mitaka/ \
    && test -f /out/mitaka/manifest.json
# SingleFile (AGPL-3.0), Manifest V3 repository: npm lockfile install, rollup build.
# The upstream packaging step injects an optional Woleet API key; it is not used here, so the
# placeholder string stays in the bundle and the timestamping feature is inert.
RUN cd /src/singlefile \
    && npm ci \
    && ./build.sh \
    && mkdir -p /out/singlefile \
    && cp -R manifest.json lib _locales src /out/singlefile/ \
    && test -f /out/singlefile/manifest.json

FROM mcr.microsoft.com/playwright/python:v1.61.0-noble@sha256:a9731514f24121d1dcd25d58d0a38146646d290a5998fd80d3e533e7b5e21c69

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends openbox novnc python3-venv websockify x11vnc xdotool xvfb \
    && apt-get purge -y gstreamer1.0-plugins-bad libgstreamer-plugins-bad1.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Refresh the Python packages preinstalled in the Playwright base image.
# Install a Python-local packaging wheel without replacing Ubuntu's copy.
RUN python -m pip install --break-system-packages --no-cache-dir --ignore-installed --no-deps packaging==26.4 \
    && python -m pip install --break-system-packages --no-cache-dir filelock==4.2.1 virtualenv==21.14.13 tzdata==2026.6 \
    && python -m pip check \
    && python -m venv /opt/browser-venv \
    && /opt/browser-venv/bin/pip install --no-cache-dir \
       pynacl==1.6.2 fastapi==0.139.2 starlette==1.3.1 playwright==1.61.0 patchright==1.61.2 invisible-playwright==0.6.1 pydantic==2.13.4 uvicorn==0.35.0 filelock==4.2.1 virtualenv==21.14.13 \
    && /opt/browser-venv/bin/pip check \
    && groupadd --gid 10001 browser \
    && useradd --uid 10001 --gid 10001 --create-home --home-dir /home/browser browser \
    && HOME=/home/browser /opt/browser-venv/bin/patchright install chromium \
    && HOME=/home/browser /opt/browser-venv/bin/python -m invisible_playwright fetch \
    && mkdir -p /profile /evidence \
    && chown -R 10001:10001 /profile /evidence /home/browser

# Extensions are unpacked read-only; the browser loads them with --load-extension.
COPY --from=ext-prebuilt --chown=root:root /out /opt/corvus-extensions
COPY --from=ext-source --chown=root:root /out /opt/corvus-extensions
RUN chmod -R a=rX,u+w /opt/corvus-extensions

WORKDIR /opt/osint-browser
COPY --chown=10001:10001 browser_agent /opt/osint-browser/browser_agent
# Git for Windows may supply CRLF files when an older checkout predates
# .gitattributes. Normalise the entrypoint in the image as a second guard.
RUN sed -i 's/\r$//' /opt/osint-browser/browser_agent/start.sh \
    && chmod 0555 /opt/osint-browser/browser_agent/start.sh

ENV HOME=/home/browser \
    PATH=/opt/browser-venv/bin:$PATH \
    XDG_CONFIG_HOME=/profile/xdg-config \
    XDG_CACHE_HOME=/profile/xdg-cache \
    INVISIBLE_PLAYWRIGHT_CACHE_DIR=/home/browser/.cache/invisible-playwright \
    PYTHONUNBUFFERED=1 \
    BROWSER_PROFILE_DIR=/profile \
    BROWSER_EVIDENCE_DIR=/evidence
USER 10001:10001
EXPOSE 8080 6080
HEALTHCHECK --interval=15s --timeout=5s --start-period=45s --retries=5 \
  CMD python -c "import os,urllib.request; r=urllib.request.Request('http://127.0.0.1:8080/healthz',headers={'Authorization':'Bearer '+os.environ['BROWSER_AGENT_TOKEN']}); urllib.request.urlopen(r,timeout=3).read()"
ENTRYPOINT ["/opt/osint-browser/browser_agent/start.sh"]
