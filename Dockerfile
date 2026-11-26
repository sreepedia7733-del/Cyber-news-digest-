# Playwright base image: Python + Chromium preinstalled. Keep the tag in sync with playwright==... in requirements.txt
FROM mcr.microsoft.com/playwright/python:v1.47.0-jammy

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-noto-core fonts-noto-ui-core fontconfig \
 && rm -rf /var/lib/apt/lists/* \
 && fc-cache -f

WORKDIR /app
COPY requirements.txt .
RUN python3 -m pip install --no-cache-dir -r requirements.txt

COPY . .
ENV PYTHONUNBUFFERED=1
# Cloud Run Job arguments (e.g. --dry-run) are appended to this command.
ENTRYPOINT ["python3", "-m", "src.main"]
