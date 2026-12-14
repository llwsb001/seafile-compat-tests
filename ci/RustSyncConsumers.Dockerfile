# 所有下载在宿主机预取并按锁定的索引校验。构建与实测容器均不接外网。
FROM seafile-rs-seahub:62ab79b-6b13248
COPY deb/ /var/cache/apt/archives/
RUN DEBIAN_FRONTEND=noninteractive apt-get --no-download --no-install-recommends -y install \
    intltool libwebsockets-dev python3-websocket
COPY seafile/ /opt/desktop-src/
RUN cd /opt/desktop-src && ./autogen.sh && \
    ./configure --prefix=/opt/desktop --enable-ws --disable-static && \
    grep -Fx '#define COMPILE_LINUX_WS 1' config.h && \
    make -j4 && make install && \
    readelf -d /opt/desktop/bin/seaf-daemon | grep 'NEEDED.*libwebsockets.so' && \
    cd /opt/c-src && sha256sum -c /opt/c/SHA256SUMS
COPY notification-server /opt/consumer/notification-server
ARG CLIENT
ARG HUB_IMAGE
ARG GO_VERSION
ARG NOTIFY_SHA
LABEL org.seafile.test.desktop=${CLIENT} org.seafile.test.hub-image=${HUB_IMAGE} \
    org.seafile.test.go=${GO_VERSION} org.seafile.test.notify=${NOTIFY_SHA}
