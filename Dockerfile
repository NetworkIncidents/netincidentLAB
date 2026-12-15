# Network Incidents Lab: web UI + API + containerlab in one image.
# It drives the HOST's Docker daemon through the mounted socket (see docker-compose.yml).

FROM docker:27-cli AS dockercli

FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash curl ca-certificates iproute2 tcpdump util-linux procps \
 && rm -rf /var/lib/apt/lists/*

# Docker CLI only (no daemon) — used for `docker exec` consoles, `docker ps` status
# and building our node images (images/) on first use; buildx does the building.
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx

# containerlab. Pin a version with:  --build-arg CLAB_VERSION=0.xx.y
ARG CLAB_VERSION=""
RUN if [ -n "$CLAB_VERSION" ]; then \
      bash -c "$(curl -sL https://get.containerlab.dev)" -- -v "$CLAB_VERSION"; \
    else \
      bash -c "$(curl -sL https://get.containerlab.dev)"; \
    fi \
 && containerlab version

WORKDIR /opt/netincidentlab
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY web ./web
COPY images ./images
COPY labs ./labs-builtin
COPY tests ./tests
COPY tools/incident /usr/local/bin/incident

# HOST is left unset: entrypoint.sh picks loopback under host networking and
# 0.0.0.0 on Docker's own network (where the published port decides who can reach it).
ENV PORT=8080 LABS_DIR=/var/lib/netincidentlab/labs
ARG VERSION=dev
RUN echo "$VERSION" > /opt/netincidentlab/VERSION
LABEL org.opencontainers.image.title="Network Incidents Lab" \
      org.opencontainers.image.description="Real network labs in your browser: animated packets and break-and-fix incidents, on containerlab" \
      org.opencontainers.image.source="https://github.com/NetworkIncidents/netincidentLAB" \
      org.opencontainers.image.version="$VERSION" \
      org.opencontainers.image.licenses="MIT"
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
ENTRYPOINT ["/entrypoint.sh"]
