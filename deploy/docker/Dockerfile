# Note: This Dockerfile derives from the official Paperless-ngx image (GPL-3.0).
# Images built from it are intended for personal/internal use; if you redistribute
# a combined image containing Paperless-ngx, you must comply with Paperless-ngx's GPL-3.0 license.
ARG PAPERLESS_TAG=3.6
FROM ghcr.io/paperless-ngx/paperless-ngx:${PAPERLESS_TAG}

COPY . /tmp/paperless-ngx-mineru-cloud-plugin
RUN pip install --no-deps --no-cache-dir /tmp/paperless-ngx-mineru-cloud-plugin \
    && rm -rf /tmp/paperless-ngx-mineru-cloud-plugin
