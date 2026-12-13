# Dashboard UI: Python stdlib only, no pip installs, no build step.
# Build context is the repo root (see docker-compose.yml) because the
# server imports simulator/device_simulator.py and reads samples/.
FROM python:3.12-slim

WORKDIR /app
COPY simulator/ simulator/
COPY samples/ samples/
COPY ui/ ui/

ENV UI_PORT=3000 \
    MLLP_HOST=mirth \
    MLLP_PORT=6661 \
    FHIR_BASE_URL=http://fhir:8080/fhir

EXPOSE 3000
CMD ["python3", "ui/server.py"]
