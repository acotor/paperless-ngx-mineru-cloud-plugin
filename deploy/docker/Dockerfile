ARG PAPERLESS_TAG=3.6
FROM ghcr.io/paperless-ngx/paperless-ngx:${PAPERLESS_TAG}

COPY . /tmp/paperless-ngx-mineru-cloud-plugin
RUN pip install --no-deps --no-cache-dir /tmp/paperless-ngx-mineru-cloud-plugin \
    && rm -rf /tmp/paperless-ngx-mineru-cloud-plugin
