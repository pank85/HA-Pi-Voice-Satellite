# faster-whisper as a drop-in Wyoming STT

Goal: replace `rhasspy/wyoming-whisper` with faster-whisper while keeping the
same Wyoming interface and port, so the satellite service needs no config change.

## Key facts
- There is NO `rhasspy/wyoming-faster-whisper` image on Docker Hub (pull denied).
- The server ships on PyPI as `wyoming-faster-whisper`; entrypoint
  `python3 -m wyoming_faster_whisper`.
- Required args: `--uri`, `--data-dir`. Useful: `--model`, `--language`,
  `--compute-type`, `--stt-library faster-whisper`.
- The model downloads from Hugging Face on first start (e.g.
  `Systran/faster-whisper-small`); keep `/data` on a persistent volume, then it
  loads once and stays in RAM while the container runs.

## Recipe
1. Back up the compose file first.
2. `deploy/faster-whisper/Dockerfile`:

   ```dockerfile
   FROM python:3.12-slim
   RUN pip install --no-cache-dir "wyoming-faster-whisper==3.9.1"
   EXPOSE 10300
   ENTRYPOINT ["python3", "-m", "wyoming_faster_whisper"]
   ```

3. `docker build -t local/wyoming-faster-whisper deploy/faster-whisper`
4. Replace only the `whisper` service in compose, keeping name and port:

   ```yaml
   whisper:
     image: local/wyoming-faster-whisper:latest
     container_name: whisper
     restart: unless-stopped
     command: ["--uri", "tcp://0.0.0.0:10300", "--data-dir", "/data",
               "--download-dir", "/data", "--model", "small",
               "--language", "el", "--compute-type", "int8",
               "--stt-library", "faster-whisper"]
     ports:
       - "10300:10300"
     volumes:
       - whisper-data:/data
   ```

5. `docker compose up -d whisper`, then confirm the log ends with `Ready`.

## Pitfalls
- Use a separate data volume from the old whisper so HF downloads are clean.
- Keep the port identical (`10300`) or every client (`STT_URI`) must change.
- Greek needs `--language el`; without it code-switching hurts accuracy.
- `small` is the CPU sweet spot; `medium` is ~3x slower on 4 cores without a GPU
  and does not reliably fix short Greek commands.
