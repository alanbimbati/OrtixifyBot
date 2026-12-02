FROM python:3.11-slim

WORKDIR /app

# Install system deps: ffmpeg, ca-certificates, curl + unzip (needed for Deno)
RUN apt-get update \
  && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip \
  && rm -rf /var/lib/apt/lists/*

# Install Deno (required by yt-dlp as JavaScript runtime for YouTube signature challenges)
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh

COPY requirements.txt /app/requirements.txt
# Changed every week by scripts/deploy.sh --fresh: the pip layer is rebuilt and picks up the latest yt-dlp,
# which is what fixes most breakages when YouTube or another site changes.
ARG DEPS_REFRESH=0
RUN echo "deps refresh $DEPS_REFRESH" && pip install --no-cache-dir -U -r /app/requirements.txt

COPY . /app

ENV PYTHONUNBUFFERED=1

CMD ["python", "main.py"]

