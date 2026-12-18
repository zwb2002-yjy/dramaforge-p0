FROM ghcr.io/berriai/litellm:v1.96.0@sha256:90d8de0ea6fbb3cad145d1019d00a0149ae400b1e18e2011a60f1988f143f672

USER root
RUN apk add --no-cache iptables \
    && ln -sf /usr/sbin/iptables-nft /usr/sbin/iptables \
    && ln -sf /usr/sbin/ip6tables-nft /usr/sbin/ip6tables
COPY network_guard.py bootstrap_keys.py start.py /opt/dramaforge/
ARG DRAMAFORGE_SOURCE_COMMIT=local
ARG DRAMAFORGE_VERSION=0.1.0
LABEL org.opencontainers.image.revision=$DRAMAFORGE_SOURCE_COMMIT \
      org.opencontainers.image.version=$DRAMAFORGE_VERSION
ENTRYPOINT ["python", "/opt/dramaforge/network_guard.py"]
CMD ["--config", "/app/config.yaml", "--port", "4000", "--num_workers", "1"]
