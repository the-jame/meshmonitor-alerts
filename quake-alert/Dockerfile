FROM python:3.12-alpine

# tzdata so the local-time conversion in quake_alert.py works (America/Los_Angeles).
RUN apk add --no-cache tzdata

WORKDIR /app
COPY quake_alert.py /app/quake_alert.py
COPY shortlinks.py /app/shortlinks.py

# State (dedupe cache) lives on a volume at /data.
ENV STATE_FILE=/data/state.json
RUN mkdir -p /data

ENTRYPOINT ["python3", "-u", "/app/quake_alert.py"]
