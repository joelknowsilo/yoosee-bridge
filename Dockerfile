FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY yoosee_cloud ./yoosee_cloud
COPY bridge.py .
COPY static ./static

ENV PYTHONUNBUFFERED=1 HLS_ROOT=/tmp/hls SNAP_ROOT=/tmp/snap PORT=8080
EXPOSE 8080
CMD ["python", "bridge.py"]
