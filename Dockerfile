FROM python:3.11-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir faster-whisper

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
COPY detect_chapters.py /usr/local/bin/detect_chapters.py
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/detect_chapters.py

WORKDIR /data
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
