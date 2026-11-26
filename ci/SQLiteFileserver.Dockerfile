FROM golang:1.24.13-bookworm@sha256:1a6d4452c65dea36aac2e2d606b01b4a029ec90cc1ae53890540ce6173ea77ac AS go
FROM ghcr.io/astral-sh/uv:0.9.27@sha256:143b40f4ab56a780f43377604702107b5a35f83a4453daf1e4be691358718a6a AS uv
FROM ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb AS baseline

ARG DEBIAN_FRONTEND=noninteractive
ARG SQLITE_UBUNTU_SNAPSHOT=20261122T000000Z
COPY --from=go /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
RUN printf 'deb https://snapshot.ubuntu.com/ubuntu/%s/ %s main universe\n' \
      "$SQLITE_UBUNTU_SNAPSHOT" jammy "$SQLITE_UBUNTU_SNAPSHOT" jammy-updates \
      "$SQLITE_UBUNTU_SNAPSHOT" jammy-security > /etc/apt/sources.list \
    && printf 'Acquire::https::Timeout "30";\nAcquire::Retries "3";\n' > /etc/apt/apt.conf.d/99-ci-network \
    && apt-get -o Acquire::Check-Valid-Until=false update \
    && apt-get install -y --no-install-recommends \
      build-essential autoconf automake libtool libtool-bin pkg-config cmake git ca-certificates \
      valac libglib2.0-dev libevent-dev libjansson-dev libsqlite3-dev libssl-dev uuid-dev \
      zlib1g-dev libcurl4-openssl-dev libarchive-dev libargon2-dev libjwt-dev libonig-dev \
      gettext sqlite3 python3-dev

ENV SEAFILE_PREFIX=/opt/seafile \
    PATH=/opt/seafile/bin:/usr/local/go/bin:/usr/local/bin:/usr/bin:/bin \
    LD_LIBRARY_PATH=/opt/seafile/lib \
    PKG_CONFIG_PATH=/opt/seafile/lib/pkgconfig \
    CPPFLAGS=-I/opt/seafile/include \
    LDFLAGS="-L/opt/seafile/lib -Wl,-rpath,/opt/seafile/lib" \
    PYTHONPATH=/opt/seafile-src/libsearpc \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_NO_CACHE=1 UV_PYTHON_DOWNLOADS=never UV_PYTHON=/usr/bin/python3 \
    GOTOOLCHAIN=local
COPY sqlite-fileserver.lock checkout-pinned-source.sh build-sqlite-c.sh /opt/ci/
WORKDIR /opt/seafile-src
RUN bash /opt/ci/build-sqlite-c.sh

COPY --from=uv /uv /usr/local/bin/uv

FROM baseline AS candidate
COPY --from=go /usr/local/go /usr/local/go
ARG SQLITE_GO_REVISION
RUN bash -euc 'source /opt/ci/sqlite-fileserver.lock; \
      bash /opt/ci/checkout-pinned-source.sh "$SQLITE_SERVER_REPO" "$SQLITE_GO_REVISION" go-candidate; \
      cd go-candidate/fileserver; export CGO_ENABLED=0; mkdir /opt/go-target; \
      go build -mod=readonly -trimpath -buildvcs=false -o /opt/go-target/seaf-server ./cmd/seafserver; \
      go build -mod=readonly -trimpath -buildvcs=false -o /opt/go-target/fileserver .'

FROM candidate AS lifecycle
RUN cd /opt/seafile-src/go-candidate/fileserver \
    && CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o /opt/go-target/seaf-fsck ./cmd/seaffsck \
    && CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o /opt/go-target/seafserv-gc ./cmd/seafservgc \
    && CGO_ENABLED=0 go build -mod=readonly -trimpath -buildvcs=false -o /opt/go-target/seafile-controller ./cmd/seafilecontroller

FROM baseline AS release-acceptance
COPY sqlite-release-runtime.lock sqlite-release-dav-requirements.lock build-sqlite-release-runtime.sh /opt/ci/
COPY --from=release_fixtures /seahub-requirements.lock /opt/ci/
RUN bash /opt/ci/build-sqlite-release-runtime.sh
