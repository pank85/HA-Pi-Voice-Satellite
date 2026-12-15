"""Compile the Voice PE firmware inside the container and keep its artifacts.

The builder runs a single ESPHome compile at a time in the background. It owns
the process lifecycle (including process-group termination on cancel), a ring
buffer of recent log lines, and the live event queues the web UI and the
``ha-pi-firmware`` CLI stream from.

Nothing here talks to the satellite: compiling only produces
``firmware.ota.bin``, which is then flashed by :mod:`firmware_ota`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from .config import read_env_values

LOGGER = logging.getLogger(__name__)

DEFAULT_SRC_DIR = Path("/app/firmware-src")
DEFAULT_WORK_DIR = Path("/data/firmware/work")
DEFAULT_OUT_DIR = Path("/data/firmware/out")
DEFAULT_YAML_OVERRIDE = Path("/data/firmware/home-assistant-voice.yaml")
DEFAULT_ESPHOME_DATA_DIR = Path("/data/firmware/.esphome")
DEFAULT_XDG_CACHE_HOME = Path("/data/esphome-cache")
DEFAULT_YAML_NAME = "home-assistant-voice.yaml"
DEFAULT_NICE = 10
MAX_LOG_LINES = 400
MAX_SUBSCRIBER_BACKLOG = 500
CANCEL_GRACE_SECONDS = 10.0
_SECRET_PLACEHOLDER = "***"
_VERSION_RE = re.compile(r"ESPHome version\s+([0-9][^\s,)]*)")


class FirmwareBuildError(RuntimeError):
    """A build could not be prepared or its artifact could not be located."""


class BuildState(str, Enum):
    """Lifecycle state of the single background build."""

    IDLE = "idle"
    BUILDING = "building"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class BuildPaths:
    """Resolved filesystem locations used by one build."""

    source_yaml: Path
    yaml: Path
    secrets: Path
    esphome_data_dir: Path
    xdg_cache_home: Path


@dataclass(frozen=True)
class BuildMetadata:
    """Metadata written next to the compiled OTA image."""

    built_at: str
    sha256: str
    size_bytes: int
    source_yaml: str
    esphome_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "built_at": self.built_at,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "source_yaml": self.source_yaml,
            "esphome_version": self.esphome_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BuildMetadata:
        return cls(
            built_at=str(data["built_at"]),
            sha256=str(data["sha256"]),
            size_bytes=int(data["size_bytes"]),
            source_yaml=str(data["source_yaml"]),
            esphome_version=str(data["esphome_version"]),
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_metadata(path: Path) -> BuildMetadata | None:
    """Read a metadata.json file, returning None when it is absent or invalid."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    try:
        return BuildMetadata.from_dict(data)
    except (KeyError, TypeError, ValueError):
        return None


def resolve_psk(explicit: str | None = None, env_file: Path | None = None) -> str:
    """Find the satellite Noise PSK, preferring the UI-managed secrets file.

    The web UI writes SATELLITE_NOISE_PSK to the env file, while the process
    environment is only refreshed when the container restarts. Reading the
    env file first means a PSK saved in the UI is used by the next build
    without recreating the container.
    """
    if explicit is not None:
        return explicit.strip()
    if env_file is not None:
        try:
            value = read_env_values(env_file).get("SATELLITE_NOISE_PSK", "").strip()
        except OSError:
            value = ""
        if value:
            return value
    return os.environ.get("SATELLITE_NOISE_PSK", "").strip()


class FirmwareBuilder:
    """Single-flight background ESPHome build with live log fan-out."""

    def __init__(
        self,
        *,
        src_dir: str | Path = DEFAULT_SRC_DIR,
        work_dir: str | Path = DEFAULT_WORK_DIR,
        out_dir: str | Path = DEFAULT_OUT_DIR,
        yaml_override: str | Path | None = DEFAULT_YAML_OVERRIDE,
        esphome_bin: str | None = None,
        esphome_data_dir: str | Path | None = None,
        xdg_cache_home: str | Path | None = None,
        psk: str | None = None,
        env_file: str | Path | None = None,
        nice: int = DEFAULT_NICE,
        max_log_lines: int = MAX_LOG_LINES,
        cancel_grace: float = CANCEL_GRACE_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.src_dir = Path(src_dir)
        self.work_dir = Path(work_dir)
        self.out_dir = Path(out_dir)
        self.yaml_override = Path(yaml_override) if yaml_override is not None else None
        self.esphome_bin = esphome_bin or os.environ.get("ESPHOME_BIN") or "esphome"
        self.esphome_data_dir = Path(
            esphome_data_dir
            or os.environ.get("ESPHOME_DATA_DIR", DEFAULT_ESPHOME_DATA_DIR)
        )
        self.xdg_cache_home = Path(
            xdg_cache_home or os.environ.get("XDG_CACHE_HOME", DEFAULT_XDG_CACHE_HOME)
        )
        self._psk = psk
        self.env_file = Path(env_file) if env_file is not None else None
        self.nice = nice
        self.cancel_grace = cancel_grace
        self._clock = clock or (lambda: datetime.now(UTC))

        self._logs: deque[str] = deque(maxlen=max_log_lines)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._task: asyncio.Task[None] | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._cancel_requested = False
        self._state = BuildState.IDLE
        self._error: str | None = None
        self._started_at: str | None = None
        self._finished_at: str | None = None
        self._esphome_version: str | None = None
        self._secrets: list[str] = []

    # -- public state -----------------------------------------------------

    @property
    def state(self) -> BuildState:
        return self._state

    @property
    def is_building(self) -> bool:
        return self._state is BuildState.BUILDING

    @property
    def artifact_path(self) -> Path:
        return self.out_dir / "firmware.ota.bin"

    @property
    def metadata_path(self) -> Path:
        return self.out_dir / "metadata.json"

    def logs(self) -> list[str]:
        return list(self._logs)

    def metadata(self) -> BuildMetadata | None:
        return read_metadata(self.metadata_path)

    # -- preparation ------------------------------------------------------

    def prepare(self) -> BuildPaths:
        """Stage the YAML and a 0600 secrets file for one compile.

        The secrets file is written next to the staged YAML because ESPHome
        resolves ``!secret`` relative to the configuration file. Its only
        content is the satellite Noise PSK, and the value is registered for
        log redaction before the compiler starts.
        """
        override = self.yaml_override
        source = override if override is not None and override.is_file() else self.src_dir / DEFAULT_YAML_NAME
        if not source.is_file():
            raise FirmwareBuildError(f"Firmware YAML not found: {source}")
        psk = resolve_psk(self._psk, self.env_file)
        if not psk:
            raise FirmwareBuildError(
                "SATELLITE_NOISE_PSK is not configured; set it in the environment or the UI secrets file."
            )
        self.work_dir.mkdir(parents=True, exist_ok=True)
        yaml_path = self.work_dir / DEFAULT_YAML_NAME
        shutil.copyfile(source, yaml_path)

        secrets_path = self.work_dir / "secrets.yaml"
        descriptor = os.open(
            secrets_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(f"api_encryption_key: {json.dumps(psk)}\n")
        os.chmod(secrets_path, 0o600)

        self._secrets = [psk]
        self.esphome_data_dir.mkdir(parents=True, exist_ok=True)
        self.xdg_cache_home.mkdir(parents=True, exist_ok=True)
        return BuildPaths(
            source_yaml=source,
            yaml=yaml_path,
            secrets=secrets_path,
            esphome_data_dir=self.esphome_data_dir,
            xdg_cache_home=self.xdg_cache_home,
        )

    # -- lifecycle --------------------------------------------------------

    async def start(self) -> bool:
        """Start a build unless one is already running. True when started."""
        if self._task is not None and not self._task.done():
            return False
        self._logs.clear()
        self._cancel_requested = False
        self._error = None
        self._finished_at = None
        self._started_at = self._clock().isoformat(timespec="seconds")
        self._esphome_version = None
        self._state = BuildState.BUILDING
        self._publish_status()
        self._task = asyncio.create_task(self._run())
        self._task.add_done_callback(_consume_task_result)
        return True

    async def cancel(self) -> bool:
        """Terminate the active build's process group. True when signalled."""
        if self._state is not BuildState.BUILDING:
            return False
        self._cancel_requested = True
        process = self._process
        if process is None or process.returncode is not None:
            # The compile has not spawned yet; _run observes the flag.
            return True
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except ProcessLookupError:
            return False
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), timeout=self.cancel_grace)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        return True

    async def wait(self) -> BuildState:
        """Wait for the active build (if any) and return the final state."""
        task = self._task
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        return self._state

    # -- events -----------------------------------------------------------

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MAX_SUBSCRIBER_BACKLOG)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        queue = self.subscribe()
        try:
            while True:
                yield await queue.get()
        finally:
            self.unsubscribe(queue)

    def status(self) -> dict[str, Any]:
        metadata = self.metadata()
        return {
            "state": self._state.value,
            "error": self._error,
            "started_at": self._started_at,
            "finished_at": self._finished_at,
            "logs": list(self._logs),
            "artifact": metadata.to_dict() if metadata is not None else None,
        }

    # -- internals --------------------------------------------------------

    def _publish(self, event: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

    def _publish_status(self) -> None:
        self._publish(
            {
                "event": "status",
                "state": self._state.value,
                "error": self._error,
                "artifact": (
                    self.metadata().to_dict() if self.metadata() is not None else None
                ),
            }
        )

    def _record(self, line: str) -> None:
        line = self._redact(line)
        self._logs.append(line)
        match = _VERSION_RE.search(line)
        if match:
            self._esphome_version = match.group(1)
        self._publish({"event": "log", "line": line})

    def _redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret:
                text = text.replace(secret, _SECRET_PLACEHOLDER)
        return text

    def _finish(self, state: BuildState, error: str | None = None) -> None:
        self._state = state
        self._error = error
        self._finished_at = self._clock().isoformat(timespec="seconds")
        self._publish_status()

    async def _run(self) -> None:
        self._process = None
        try:
            paths = self.prepare()
        except Exception as exc:  # noqa: BLE001 - reported in the UI instead of crashing
            message = str(exc) or exc.__class__.__name__
            self._record(f"ERROR: {message}")
            self._finish(BuildState.FAILED, message)
            return
        if self._cancel_requested:
            self._finish(BuildState.CANCELLED, "Build cancelled.")
            return
        try:
            returncode = await self._compile(paths)
        except Exception as exc:  # noqa: BLE001
            message = f"Could not run ESPHome: {exc}"
            self._record(f"ERROR: {message}")
            self._finish(BuildState.FAILED, message)
            return
        finally:
            self._process = None

        if self._cancel_requested:
            self._finish(BuildState.CANCELLED, "Build cancelled.")
            return
        if returncode != 0:
            self._finish(BuildState.FAILED, f"ESPHome exited with status {returncode}.")
            return
        artifact = self._find_artifact(paths.esphome_data_dir)
        if artifact is None:
            self._finish(
                BuildState.FAILED,
                "Compilation finished but firmware.ota.bin was not found.",
            )
            return
        try:
            self._save_artifact(artifact, paths)
        except OSError as exc:
            self._finish(BuildState.FAILED, f"Could not save the built firmware: {exc}")
            return
        self._finish(BuildState.SUCCEEDED)

    async def _compile(self, paths: BuildPaths) -> int:
        command = [
            "nice",
            "-n",
            str(self.nice),
            self.esphome_bin,
            "compile",
            str(paths.yaml),
        ]
        env = dict(os.environ)
        env["ESPHOME_DATA_DIR"] = str(paths.esphome_data_dir)
        env["XDG_CACHE_HOME"] = str(paths.xdg_cache_home)
        self._record(f"$ {' '.join(command)}")
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(self.work_dir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        self._process = process
        if self._cancel_requested:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        assert process.stdout is not None
        async for raw in process.stdout:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            self._record(line)
        return await process.wait()

    def _find_artifact(self, data_dir: Path) -> Path | None:
        if not data_dir.is_dir():
            return None
        candidates = [path for path in data_dir.rglob("firmware.ota.bin") if path.is_file()]
        if not candidates:
            return None
        return max(candidates, key=lambda path: path.stat().st_mtime)

    def _save_artifact(self, artifact: Path, paths: BuildPaths) -> BuildMetadata:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.out_dir / f".{self.artifact_path.name}.{os.getpid()}.tmp"
        try:
            shutil.copyfile(artifact, temporary)
            os.chmod(temporary, 0o644)
            os.replace(temporary, self.artifact_path)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        metadata = BuildMetadata(
            built_at=self._clock().isoformat(timespec="seconds"),
            sha256=_sha256(self.artifact_path),
            size_bytes=self.artifact_path.stat().st_size,
            source_yaml=str(paths.source_yaml),
            esphome_version=self._esphome_version or "unknown",
        )
        metadata_tmp = self.metadata_path.with_name(self.metadata_path.name + ".tmp")
        try:
            metadata_tmp.write_text(
                json.dumps(metadata.to_dict(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(metadata_tmp, self.metadata_path)
        except Exception:
            metadata_tmp.unlink(missing_ok=True)
            raise
        return metadata


def _consume_task_result(task: asyncio.Task[None]) -> None:
    """Retrieve a background task's exception so asyncio does not warn."""
    if task.cancelled():
        return
    exception = task.exception()
    if exception is not None:
        LOGGER.error("Firmware build task failed", exc_info=exception)
