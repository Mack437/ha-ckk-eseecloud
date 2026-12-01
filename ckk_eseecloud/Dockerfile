ARG BUILD_FROM
FROM $BUILD_FROM

ARG BUILD_ARCH
ARG GO2RTC_VERSION=1.9.15

RUN apk add --no-cache python3 curl ca-certificates \
    && case "$BUILD_ARCH" in \
         amd64)   GARCH=amd64 ;; \
         aarch64) GARCH=arm64 ;; \
         armv7)   GARCH=arm ;; \
         *) echo "Unsupported architecture: $BUILD_ARCH" && exit 1 ;; \
       esac \
    && curl -fsSL -o /usr/local/bin/go2rtc \
       "https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC_VERSION}/go2rtc_linux_${GARCH}" \
    && chmod +x /usr/local/bin/go2rtc \
    && go2rtc --version

COPY generate_config.py /generate_config.py
COPY run.sh /run.sh
RUN chmod +x /run.sh

CMD ["/run.sh"]
