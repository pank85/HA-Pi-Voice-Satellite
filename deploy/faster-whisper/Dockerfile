FROM python:3.12-slim

RUN pip install --no-cache-dir "wyoming-faster-whisper==3.9.1"

EXPOSE 10300

ENTRYPOINT ["python3", "-m", "wyoming_faster_whisper"]
