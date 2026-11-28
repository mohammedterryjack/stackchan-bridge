# Cloudflare WARP as a small HTTP proxy for YouTube caption downloads ONLY (userspace WireGuard: wgcf registers once,
# wireproxy serves HTTP CONNECT). No NET_ADMIN, no kernel module, no root, nothing published on the host.
FROM alpine:3.22
ARG WGCF_VERSION=2.3.1
ARG WGCF_SHA256=4fb7a136aa470ece11d17949c7db07b040ec9c604742dc8680bcf1889f85d0c8
ARG WIREPROXY_VERSION=1.1.3
ARG WIREPROXY_SHA256=e88c1d090740373fc606c1bafd81d9a5eadc642cce5667616e20e9d7a444f51c
RUN apk add --no-cache ca-certificates curl \
 && curl -fsSL -o /usr/local/bin/wgcf https://github.com/ViRb3/wgcf/releases/download/v${WGCF_VERSION}/wgcf_${WGCF_VERSION}_linux_amd64 \
 && echo "${WGCF_SHA256}  /usr/local/bin/wgcf" | sha256sum -c - \
 && curl -fsSL -o /tmp/wp.tgz https://github.com/windtf/wireproxy/releases/download/v${WIREPROXY_VERSION}/wireproxy_linux_amd64.tar.gz \
 && echo "${WIREPROXY_SHA256}  /tmp/wp.tgz" | sha256sum -c - \
 && tar -xzf /tmp/wp.tgz -C /usr/local/bin wireproxy && rm /tmp/wp.tgz \
 && chmod 755 /usr/local/bin/wgcf /usr/local/bin/wireproxy \
 && adduser -D -u 1000 warp && mkdir /config /ctl && chown warp:warp /config /ctl
COPY entrypoint.sh /entrypoint.sh
USER warp
WORKDIR /config
HEALTHCHECK --interval=60s --timeout=15s --start-period=30s --retries=3 \
  CMD curl -fsS -m 12 -x http://127.0.0.1:8080 https://www.cloudflare.com/cdn-cgi/trace | grep -qE '^warp=(on|plus)$'
ENTRYPOINT ["/entrypoint.sh"]
