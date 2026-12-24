ARG AZLINUX_BASE_VERSION=3.13-buildbase

FROM quay.io/cdis/amazonlinux-base:${AZLINUX_BASE_VERSION}

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /usr/local/bin/uv
# Use the image's Python, and put the environment's on the PATH.
ENV UV_PYTHON_DOWNLOADS=never \
    PATH="/gen3/.venv/bin:$PATH"

WORKDIR /gen3
COPY pyproject.toml uv.lock /gen3/
RUN uv sync --frozen --no-dev
COPY --chown=gen3:gen3 dicom_bundling /gen3/dicom_bundling

ENTRYPOINT [ "python", "-m", "dicom_bundling.main" ]
