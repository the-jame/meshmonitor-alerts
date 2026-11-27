FROM python:3.12-alpine

# tzdata for local-time formatting.
RUN apk add --no-cache tzdata

WORKDIR /app
COPY weather_alert.py /app/weather_alert.py

ENV STATE_FILE=/data/state.json
RUN mkdir -p /data

ENTRYPOINT ["python3", "-u", "/app/weather_alert.py"]
