ARG BUILD_FROM=alpine:3.21
FROM ${BUILD_FROM}

ARG BUILD_ARCH
ARG GO2RTC_VERSION=1.9.15

RUN apk add --no-cache python3 curl ca-certificates ffmpeg \
    && case "$BUILD_ARCH" in \
         amd64)   GARCH=amd64 ;; \
         aarch64) GARCH=arm64 ;; \
         *) echo "Unsupported architecture: $BUILD_ARCH" && exit 1 ;; \
       esac \
    && curl -fsSL -o /usr/local/bin/go2rtc \
       "https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/go2rtc_linux_${GARCH}" \
    && chmod +x /usr/local/bin/go2rtc \
    && go2rtc --version

COPY generate_config.py /generate_config.py
COPY playback.py /playback.py
COPY run.sh /run.sh
RUN chmod +x /run.sh

LABEL \
    org.opencontainers.image.title="CKK eSeeCloud Camera Bridge" \
    org.opencontainers.image.description="Local live streams from a CKK / eSeeCloud NVR into Home Assistant, powered by go2rtc" \
    org.opencontainers.image.source="https://github.com/Mack437/ha-ckk-eseecloud" \
    org.opencontainers.image.licenses="MIT"

CMD ["/run.sh"]
