# Fuelwise: refuelling planner, navigator and running costs for LubeLogger
FROM python:3.12-slim

# poppler-utils: reading PDF invoices; tzdata: local times for planning and reports
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home --home-dir /home/fuelwise fuelwise \
    && install -d -o fuelwise -g fuelwise /data /config

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY fuelwise ./fuelwise
COPY config.example.toml ./

ENV FUELWISE_DB_PATH=/data/fuelwise.db \
    FUELWISE_CONFIG=/config/config.toml \
    PYTHONUNBUFFERED=1
USER fuelwise
VOLUME ["/data"]
EXPOSE 5080
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5080/api/health', timeout=4)" || exit 1
CMD ["uvicorn", "fuelwise.app:app", "--host", "0.0.0.0", "--port", "5080", "--proxy-headers", "--forwarded-allow-ips=*"]
