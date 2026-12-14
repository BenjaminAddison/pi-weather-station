# DEV ONLY (D27): internal staging of the WeatherPi dashboard on sample data.
# Not part of the product: not in the SD card image, not in the app installer.
#
# Same Debian release and apt Python packages as the Pi (D10), so the staged dashboard runs
# on the Pi's versions of FastAPI, uvicorn and Jinja2. Built from the folder deploy.sh
# copies to the homelab (pi/weatherpi + tools/sample-dashboard.py + this folder).
FROM debian:trixie-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        python3 python3-fastapi python3-uvicorn python3-jinja2 python3-yaml tzdata \
 && rm -rf /var/lib/apt/lists/*

COPY pi/weatherpi /app/pi/weatherpi
COPY tools/sample-dashboard.py /app/tools/sample-dashboard.py

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /data
EXPOSE 8080
# umask 002: files in ./data stay group-writable, so `main` can reset them (stack rules).
CMD ["sh", "-c", "umask 002 && exec python3 /app/tools/sample-dashboard.py --host 0.0.0.0 --port 8080 --root /data"]
