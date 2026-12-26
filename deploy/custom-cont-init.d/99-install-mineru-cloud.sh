#!/usr/bin/env bash
# Mount into /custom-cont-init.d/ on stock Paperless-ngx 3.x Docker images
# to install paperless-ngx-mineru-cloud-plugin automatically at container startup.
set -euo pipefail

WHEEL_DIR="${PAPERLESS_MINERU_CLOUD_WHEEL_DIR:-/opt/plugins}"
PIP_SPEC="${PAPERLESS_MINERU_CLOUD_PIP_SPEC:-}"

if [ -n "${PIP_SPEC}" ]; then
  echo "[mineru-cloud] Installing from PIP_SPEC: ${PIP_SPEC}"
  pip install --no-deps --no-cache-dir "${PIP_SPEC}"
elif compgen -G "${WHEEL_DIR}/paperless_ngx_mineru_cloud_plugin-*.whl" > /dev/null; then
  WHEEL="$(ls -1t "${WHEEL_DIR}"/paperless_ngx_mineru_cloud_plugin-*.whl | head -n 1)"
  echo "[mineru-cloud] Installing local wheel: ${WHEEL}"
  pip install --no-deps --no-cache-dir --force-reinstall "${WHEEL}"
else
  echo "[mineru-cloud] WARNING: No wheel found in ${WHEEL_DIR} and PAPERLESS_MINERU_CLOUD_PIP_SPEC is unset."
fi
