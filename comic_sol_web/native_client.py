"""Subprocess client for the native ``comic-sol studio`` NDJSON gateway.

The client owns one ``comic-sol studio --root <data_root>`` child process per
Studio data root. Requests are line-delimited JSON frames of at most 2 MiB;
binary payloads (rasters, archives, PDFs) never cross the frame — they move
through the gateway-pinned ``staging/`` and ``project-exports/`` directories
using opaque flat filenames.

The Rust gateway serves frames sequentially, so all requests are serialized
through one lock. A dead child (EOF, broken pipe, crash) is restarted once per
call so transient process loss does not corrupt in-flight bookkeeping: callers
always observe either a complete response envelope or a raised error.
"""

from __future__ import annotations

import atexit
import json
import os
import queue
import secrets
import shutil
import subprocess
import sys
import threading
import weakref
from pathlib import Path
from typing import Mapping

MAX_FRAME_BYTES = 2 * 1024 * 1024
DEFAULT_REQUEST_TIMEOUT = 300.0
META_CACHE_ATTR = "_native_meta"

_LIVE_CLIENTS: weakref.WeakSet["NativeClient"] = weakref.WeakSet()
_LIVE_CLIENTS_LOCK = threading.Lock()


def _close_live_clients() -> None:
    """Close open gateway processes before interpreter finalization freezes daemon threads."""
    with _LIVE_CLIENTS_LOCK:
        clients = list(_LIVE_CLIENTS)
    for client in clients:
        try:
            client.close()
        except Exception:
            pass


atexit.register(_close_live_clients)


class NativeGatewayError(ValueError):
    """A ``comic-sol studio`` operation returned a structured error envelope."""

    def __init__(self, envelope: Mapping[str, object]) -> None:
        error = envelope.get("error")
        self.envelope = dict(envelope)
        self.error = dict(error) if isinstance(error, Mapping) else {}
        self.code = str(self.error.get("code") or "CS-GEN-001")
        self.category = str(self.error.get("category") or "unexpected")
        self.message = str(self.error.get("message") or "native gateway error")
        self.reason = self.error.get("reason")
        self.recovery = self.error.get("recovery")
        issues = self.error.get("issues")
        self.issues = tuple(issues) if isinstance(issues, list) else ()
        super().__init__(self.message)


class NativeUnavailableError(NativeGatewayError):
    """The gateway child exited, timed out, or closed its transport."""

    def __init__(self, message: str) -> None:
        super().__init__(
            {
                "error": {
                    "code": "CS-GEN-001",
                    "category": "unexpected",
                    "message": message,
                }
            }
        )


class HandoffResultError(NativeGatewayError):
    """Canonical handoff rejected a result raster or receipt (CS-HANDOFF-003)."""


class InputResourceLimitError(NativeGatewayError):
    """Input exceeded a canonical resource limit (CS-SEC-002)."""


class ProviderRasterError(ValueError):
    """Raster bytes failed canonical native validation or normalization."""


def _envelope_exception(envelope: Mapping[str, object]) -> NativeGatewayError:
    error = envelope.get("error")
    code = error.get("code") if isinstance(error, Mapping) else None
    if code == "CS-HANDOFF-003":
        return HandoffResultError(envelope)
    if code == "CS-SEC-002":
        return InputResourceLimitError(envelope)
    return NativeGatewayError(envelope)


class NativeClient:
    """One pinned ``comic-sol studio --root`` process with serialized NDJSON I/O."""

    def __init__(self, binary: Path, data_root: Path) -> None:
        self.binary = binary
        self.data_root = data_root
        self._lock = threading.Lock()
        self._next_id = 0
        self._process: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        with _LIVE_CLIENTS_LOCK:
            _LIVE_CLIENTS.add(self)

    @staticmethod
    def resolve_binary() -> Path:
        """Locate the native engine binary, failing closed when it is absent."""
        configured = os.environ.get("COMIC_SOL_BIN", "").strip()
        candidates = [Path(configured)] if configured else []
        found = shutil.which("comic-sol")
        if found:
            candidates.append(Path(found))
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate
        raise NativeGatewayError(
            {
                "error": {
                    "code": "CS-GEN-001",
                    "category": "unexpected",
                    "message": "native comic-sol binary is unavailable",
                }
            }
        )

    @staticmethod
    def probe(binary: Path) -> None:
        """Fail closed unless ``binary --version`` reports a Comic Sol build."""
        try:
            output = subprocess.run(
                [str(binary), "--version"],
                check=False,
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-GEN-001",
                        "category": "unexpected",
                        "message": "native comic-sol binary failed its version probe",
                    }
                }
            ) from error
        if output.returncode != 0 or not output.stdout.startswith(b"comic-sol "):
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-GEN-001",
                        "category": "unexpected",
                        "message": "native comic-sol binary failed its version probe",
                    }
                }
            )

    def _spawn(self) -> None:
        process = subprocess.Popen(
            [str(self.binary), "studio", "--root", str(self.data_root)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._process = process
        lines: queue.Queue[bytes | None] = queue.Queue()
        self._lines = lines
        stdout = process.stdout
        assert stdout is not None

        def pump() -> None:
            try:
                while True:
                    line = stdout.readline(MAX_FRAME_BYTES + 2)
                    if not line:
                        break
                    lines.put(line)
            except (OSError, ValueError):
                pass
            finally:
                lines.put(None)

        self._reader = threading.Thread(target=pump, daemon=True)
        self._reader.start()

    def _terminate(
        self,
        process: subprocess.Popen[bytes] | None,
        reader: threading.Thread | None = None,
    ) -> None:
        if process is None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=10)
        except subprocess.SubprocessError:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.SubprocessError:
                pass
        # During interpreter finalization, daemon reader threads may still hold
        # the BufferedReader lock on process.stdout; closing stdout there triggers
        # CPython's fatal _enter_buffered_busy abort.
        if sys.is_finalizing():
            return
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=2.0)
        if reader is None or not reader.is_alive():
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except (OSError, ValueError):
                pass

    def _restart(self) -> None:
        process, self._process = self._process, None
        reader, self._reader = self._reader, None
        self._terminate(process, reader)
        self._spawn()

    def call(
        self,
        op: str,
        params: Mapping[str, object] | None = None,
        *,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> object:
        """Execute one gateway operation and return its ``data`` payload."""
        self._next_id += 1
        request_id = self._next_id
        frame = json.dumps(
            {"id": request_id, "op": op, "params": dict(params or {})},
            separators=(",", ":"),
        ).encode("utf-8")
        if len(frame) > MAX_FRAME_BYTES:
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-SEC-002",
                        "category": "resource-limit",
                        "message": "the Studio JSON frame limit",
                    }
                }
            )
        with self._lock:
            if self._process is None:
                self._spawn()
            for attempt in (0, 1):
                try:
                    return self._round_trip(frame, request_id, timeout)
                except NativeUnavailableError:
                    if attempt == 1:
                        raise
                    self._restart()
            raise AssertionError("unreachable")

    def _round_trip(self, frame: bytes, request_id: int, timeout: float) -> object:
        process = self._process
        stdin = process.stdin if process is not None else None
        if stdin is None:
            raise NativeUnavailableError("native gateway process is unavailable")
        try:
            stdin.write(frame + b"\n")
            stdin.flush()
        except (BrokenPipeError, OSError) as error:
            raise NativeUnavailableError("native gateway process is unavailable") from error
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty as error:
            raise NativeUnavailableError("native gateway request timed out") from error
        if line is None:
            raise NativeUnavailableError("native gateway process closed its output")
        if len(line) > MAX_FRAME_BYTES + 1:
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-SEC-002",
                        "category": "resource-limit",
                        "message": "the Studio JSON frame limit",
                    }
                }
            )
        try:
            envelope = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-GEN-001",
                        "category": "unexpected",
                        "message": "native gateway returned a malformed frame",
                    }
                }
            ) from error
        if not isinstance(envelope, dict) or "ok" not in envelope:
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-GEN-001",
                        "category": "unexpected",
                        "message": "native gateway returned a malformed envelope",
                    }
                }
            )
        if envelope.get("id") != request_id:
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-GEN-001",
                        "category": "unexpected",
                        "message": "native gateway response id mismatch",
                    }
                }
            )
        if envelope.get("ok") is True:
            return envelope.get("data")
        raise _envelope_exception(envelope)

    def meta(self) -> dict[str, object]:
        cached = getattr(self, META_CACHE_ATTR, None)
        if isinstance(cached, dict):
            return cached
        data = self.call("studio.meta")
        if not isinstance(data, dict):
            raise NativeGatewayError(
                {
                    "error": {
                        "code": "CS-GEN-001",
                        "category": "unexpected",
                        "message": "native gateway metadata is invalid",
                    }
                }
            )
        setattr(self, META_CACHE_ATTR, data)
        return data

    def staging_name(self) -> str:
        """Mint one opaque flat filename inside the pinned staging root."""
        return f"studio-{secrets.token_hex(16)}"

    def close(self) -> None:
        process, self._process = self._process, None
        reader, self._reader = self._reader, None
        self._terminate(process, reader)

    def __del__(self) -> None:
        # Best-effort cleanup for callers that drop the client without an
        # explicit close: never let a collected client orphan the engine.
        try:
            process = getattr(self, "_process", None)
            reader = getattr(self, "_reader", None)
            self._process = None
            self._reader = None
        except Exception:
            return
        if process is not None:
            try:
                self._terminate(process, reader)
            except Exception:
                pass

    def __enter__(self) -> "NativeClient":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class RasterProcessor:
    """Bounded raster decode/normalize through ``raster.validate``/``raster.normalize``.

    Provider adapters hold bytes in memory; the gateway only accepts pinned
    staging filenames, so each call stages the payload under a unique opaque
    name inside ``staging/`` and removes it afterwards.
    """

    _O_EXCL_NOFOLLOW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)

    def __init__(self, client: NativeClient, staging_root: Path) -> None:
        self._client = client
        self._staging_root = staging_root

    @property
    def data_root(self) -> Path:
        """The native gateway root this processor is bound to."""
        return self._client.data_root

    def _stage(self, content: bytes, suffix: str) -> tuple[str, Path]:
        self._staging_root.mkdir(parents=True, exist_ok=True)
        for _attempt in range(8):
            name = f"{self._client.staging_name()}{suffix}"
            path = self._staging_root / name
            try:
                descriptor = os.open(path, self._O_EXCL_NOFOLLOW, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(descriptor, "wb") as output:
                output.write(content)
            return name, path
        raise ProviderRasterError("could not stage raster payload")

    @staticmethod
    def _unstage(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    def inspect(self, content: bytes) -> dict[str, object]:
        """Return the native ``raster.validate`` payload for encoded bytes."""
        if not content:
            raise ProviderRasterError()
        name, path = self._stage(content, ".bin")
        try:
            data = self._client.call("raster.validate", {"staging_input": name})
        except NativeGatewayError as error:
            raise ProviderRasterError() from error
        finally:
            self._unstage(path)
        if not isinstance(data, dict) or data.get("valid") is not True:
            raise ProviderRasterError()
        return data

    def validate(self, content: bytes, supplied_media_type: str = "") -> tuple[bytes, str, dict]:
        """Validate encoded raster bytes; return ``(content, media_type, info)``."""
        data = self.inspect(content)
        media_type = str(data.get("format") or "").lower()
        canonical = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp"}.get(media_type)
        if canonical is None:
            raise ProviderRasterError()
        supplied = supplied_media_type.partition(";")[0].strip().lower()
        if supplied and supplied != canonical:
            raise ProviderRasterError()
        return content, canonical, data

    def normalize(
        self,
        content: bytes,
        width: int,
        height: int,
        *,
        mode: str = "crop",
    ) -> bytes:
        """Normalize raster bytes to an exact-size opaque RGB PNG."""
        name_in, path_in = self._stage(content, ".bin")
        name_out = f"{self._client.staging_name()}.png"
        path_out = self._staging_root / name_out
        try:
            self._client.call(
                "raster.normalize",
                {
                    "staging_input": name_in,
                    "staging_output": name_out,
                    "width": width,
                    "height": height,
                    "mode": mode,
                },
            )
            payload = path_out.read_bytes()
        except (NativeGatewayError, OSError) as error:
            raise ProviderRasterError() from error
        finally:
            self._unstage(path_in)
            self._unstage(path_out)
        if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ProviderRasterError()
        return payload
