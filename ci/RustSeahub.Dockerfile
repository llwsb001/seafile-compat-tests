# 基础镜像是从上游锁定提交构建的双库原版。保留服务和原客户端原有路径。
FROM seafile-rs-c:6b13248
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
    libldap2-dev libsasl2-dev libmemcached-dev libcairo2 libxmlsec1-openssl \
    redis-server tzdata xmlsec1 pkg-config
COPY requirements.lock /opt/consumer/requirements.lock
RUN export UV_PYTHON_INSTALL_DIR=/opt/consumer/python UV_PYTHON_DOWNLOADS=automatic && \
    uv python install 3.12.12 && \
    uv venv --managed-python --python 3.12.12 /opt/consumer/venv && \
    uv pip sync --python /opt/consumer/venv/bin/python /opt/consumer/requirements.lock
COPY seahub/ /opt/consumer/seahub/
RUN sha256sum -c /opt/c/SHA256SUMS && \
    uv run --no-project --offline --python /opt/consumer/venv/bin/python python -c \
    'import sys, django, seafile.rpcclient, pysearpc; assert sys.version_info[:3] == (3, 12, 12); assert seafile.rpcclient.__file__ == "/opt/c-src/python/seafile/rpcclient.py"'
ARG HUB_REVISION
ARG BASE_ID
ARG REQUIREMENTS
LABEL org.seafile.test.seahub=${HUB_REVISION} org.seafile.test.base=${BASE_ID} org.seafile.test.requirements=${REQUIREMENTS}
