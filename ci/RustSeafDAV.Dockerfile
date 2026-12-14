# 系统 Python 跑锁定的 SeafDAV。沿用已验证的双库 C、客户端和独立 Seahub 环境。
FROM seafile-rs-seahub:62ab79b-6b13248
COPY dav.lock /opt/consumer/dav.lock
RUN uv pip sync --python /usr/bin/python3 --target /opt/consumer/davdeps /opt/consumer/dav.lock && \
    mkdir /opt/consumer/dav-hubdeps && \
    for pkg in /opt/consumer/venv/lib/python3.12/site-packages/*; do \
        case "${pkg##*/}" in hiredis*) continue ;; esac; \
        ln -s "$pkg" /opt/consumer/dav-hubdeps/; \
    done
COPY seafdav/ /opt/consumer/seafdav/
COPY seafobj/ /opt/consumer/seafobj/
RUN sha256sum -c /opt/c/SHA256SUMS && \
    PYTHONPATH="/opt/consumer/seafdav:/opt/consumer/seafobj:/opt/consumer/davdeps:/opt/consumer/dav-hubdeps:$PYTHONPATH" \
    /usr/bin/python3 -c 'import gunicorn, sqlalchemy, pylibmc, wsgidav, seafile.rpcclient, pysearpc; assert wsgidav.__file__.startswith("/opt/consumer/seafdav/"); assert seafile.rpcclient.__file__ == "/opt/c-src/python/seafile/rpcclient.py"'
ARG HUB_IMAGE
ARG DAV_REVISION
ARG OBJ_REVISION
ARG DAV_LOCK
LABEL org.seafile.test.hub-image=${HUB_IMAGE} org.seafile.test.seafdav=${DAV_REVISION} \
      org.seafile.test.seafobj=${OBJ_REVISION} org.seafile.test.dav-lock=${DAV_LOCK}
