FROM python:3.12-slim

RUN pip install --no-cache-dir "wyoming-faster-whisper==3.9.1"

EXPOSE 10300

COPY allowed_languages.py /app/allowed_languages.py
WORKDIR /app

ENTRYPOINT ["python3", "/app/allowed_languages.py"]
