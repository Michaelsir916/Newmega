FROM python:3.12-slim-trixie

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# megatools >= 1.11 (Debian 13) and ffmpeg. build-essential is only needed to compile tgcrypto.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg megatools ca-certificates build-essential

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y build-essential \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

COPY *.py ./
CMD ["python", "main.py"]
