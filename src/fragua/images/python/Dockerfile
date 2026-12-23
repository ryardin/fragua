FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.13@sha256:80f8a540be36b8fb1251fea043e42ce01539c45232e5d7b032d79f9b0dcb3efc
COPY --from=uv /uv /usr/local/bin/uv
COPY poetry.txt coverage.txt /opt/
COPY sitecustomize.py coverage_report.py /opt/fragua-coverage/
RUN uv venv /opt/poetry \
    && uv pip install --no-cache --python /opt/poetry --require-hashes --only-binary :all: -r /opt/poetry.txt \
    && ln -s /opt/poetry/bin/poetry /usr/local/bin/poetry \
    && uv pip install --no-cache --python /usr/local/bin/python3 --target /opt/coverage \
       --require-hashes --only-binary :all: -r /opt/coverage.txt
ENV CI=true \
    PATH=/deps/venv/bin:$PATH \
    VIRTUAL_ENV=/deps/venv \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring \
    POETRY_CACHE_DIR=/deps/cache/poetry \
    POETRY_INSTALLER_ONLY_BINARY=:all: \
    POETRY_NO_INTERACTION=1 \
    POETRY_VIRTUALENVS_CREATE=false \
    UV_CACHE_DIR=/deps/cache/uv \
    UV_NO_SYNC=1 \
    UV_OFFLINE=1 \
    UV_PROJECT_ENVIRONMENT=/deps/venv \
    UV_PYTHON=3.13 \
    UV_PYTHON_DOWNLOADS=never
