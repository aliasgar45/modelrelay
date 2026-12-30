# Two images from one file:
#   docker build .                       the gateway (small)
#   docker build --target with-cache .   adds the semantic cache (large: PyTorch)

FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

# Installed before the code is copied, so changing code doesn't reinstall them.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# If someone breaks into the app, they shouldn't be root.
RUN useradd --uid 10001 --no-create-home app && mkdir data && chown app data

EXPOSE 8000
# On SIGTERM uvicorn stops accepting requests and finishes the ones in progress.
# `exec` form (the brackets) matters: a shell in between would swallow the signal.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "35"]
HEALTHCHECK --interval=15s --timeout=3s --start-period=60s --start-interval=1s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=2)"]

FROM base AS with-cache
COPY requirements-cache.txt .
# The CPU build of PyTorch: the default one for Linux adds gigabytes for GPUs.
RUN pip install --no-cache-dir -r requirements-cache.txt \
    --extra-index-url https://download.pytorch.org/whl/cpu
# The model is downloaded on first start and kept in the data volume.
ENV HF_HOME=/srv/data/models
COPY app app
USER app

# Last, so it is the default.
FROM base AS gateway
COPY app app
USER app
