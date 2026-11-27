FROM python:3.12-alpine

# tzdata for local-time formatting.
RUN apk add --no-cache tzdata

WORKDIR /app
COPY fire_alert.py /app/fire_alert.py
COPY shortlinks.py /app/shortlinks.py

ENV STATE_FILE=/data/state.json
RUN mkdir -p /data

ENTRYPOINT ["python3", "-u", "/app/fire_alert.py"]
