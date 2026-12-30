"""
Low-level JSON-RPC 2.0 client over stdio.

Writes newline-delimited JSON to the process stdin and reads responses
line-by-line from stdout.  Communication is bidirectional — the plugin
runtime can send ctx.* callback requests back to the host while we are
waiting for a response to our own request.
"""

import contextlib
import json
import logging
import queue
import threading
import time

logger = logging.getLogger("escalated.bridge")

# Maximum message size: 10 MB
MAX_MESSAGE_SIZE = 10 * 1024 * 1024

# Lines read from the runtime and not handled yet
MAX_WAITING_LINES = 1000

# How long the runtime may take to read an answer to one of its ctx calls
WRITE_TIMEOUT_SECONDS = 10


class JsonRpcError(RuntimeError):
    """Raised when the runtime returns a JSON-RPC error object."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


class JsonRpcTimeout(RuntimeError):
    """Raised when the runtime does not answer a call in time."""


class JsonRpcWriteTimeout(JsonRpcTimeout):
    """Raised when the runtime does not read what it is sent. It cannot be used again."""


class JsonRpcClient:
    """
    Synchronous JSON-RPC 2.0 client that communicates with the Node.js
    plugin runtime via subprocess stdin/stdout.

    The call() method blocks until the matching response arrives.  While
    waiting, any interleaved ctx.* requests sent by the runtime are
    dispatched to the provided ctx_handler callable.
    """

    def __init__(self, proc_stdin, proc_stdout):
        """
        Parameters
        ----------
        proc_stdin:
            Writable file-like object connected to the subprocess stdin.
        proc_stdout:
            Readable file-like object connected to the subprocess stdout.
        """
        self._stdin = proc_stdin
        self._stdout = proc_stdout
        self._next_id = 1
        # Calls being waited for, innermost last: a ctx.emit nests one in another.
        self._waiting: list[int] = []
        self._answers: dict[int, dict] = {}
        # A thread reads stdout, so a wait can time out on every platform and
        # lines that arrive together are all seen.
        self._lines: queue.Queue = queue.Queue(maxsize=MAX_WAITING_LINES)
        self._closed = False
        threading.Thread(target=self._read_stdout, name="escalated-plugin-stdout", daemon=True).start()
        # Another one writes stdin: a write blocks while the pipe is full.
        self._writes: queue.Queue = queue.Queue()
        self.write_blocked = False
        threading.Thread(target=self._write_stdin, name="escalated-plugin-stdin", daemon=True).start()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def call(self, method: str, params: dict, timeout_seconds: int, ctx_handler) -> object:
        """
        Send a JSON-RPC request and block until the matching response arrives.

        While waiting, any incoming ctx.* requests from the runtime are
        dispatched to ctx_handler.

        Parameters
        ----------
        method:
            JSON-RPC method name (e.g. "action", "filter", "handshake").
        params:
            Parameters dict to include in the request.
        timeout_seconds:
            How long to wait before raising RuntimeError.
        ctx_handler:
            Callable(method: str, params: dict) -> object.  Called for
            every incoming ctx.* request while we are waiting for our
            response.

        Returns
        -------
        The ``result`` field of the JSON-RPC response.

        Raises
        ------
        JsonRpcTimeout
            When no answer arrives in time.
        RuntimeError
            On connection loss or protocol error.
        JsonRpcError
            When the runtime returns a JSON-RPC error object.
        """
        msg_id = self._next_id
        self._next_id += 1

        message = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params,
                "id": msg_id,
            },
            ensure_ascii=False,
        )
        deadline = time.monotonic() + timeout_seconds
        self._waiting.append(msg_id)
        try:
            self._write_line(message, timeout_seconds)
            return self._wait_for_response(msg_id, deadline - time.monotonic(), ctx_handler)
        finally:
            self._waiting.remove(msg_id)
            self._answers.pop(msg_id, None)

    def close(self) -> None:
        """Stop reading from and writing to the runtime."""
        self._closed = True
        self._writes.put(None)

    def notify(self, method: str, params: dict) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        message = json.dumps(
            {"jsonrpc": "2.0", "method": method, "params": params},
            ensure_ascii=False,
        )
        self._write_line(message)

    def respond(self, msg_id: int, result: object) -> None:
        """Send a JSON-RPC success response back to the runtime."""
        message = json.dumps(
            {"jsonrpc": "2.0", "result": result, "id": msg_id},
            ensure_ascii=False,
        )
        self._write_line(message)

    def respond_error(self, msg_id: int, code: int, message: str) -> None:
        """Send a JSON-RPC error response back to the runtime."""
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "error": {"code": code, "message": message},
                "id": msg_id,
            },
            ensure_ascii=False,
        )
        self._write_line(payload)

    def read_line(self, timeout_seconds: float) -> str | None:
        """
        Read one newline-terminated line from the subprocess stdout.

        Returns None on timeout or EOF.  Raises RuntimeError if the line
        exceeds MAX_MESSAGE_SIZE.
        """
        try:
            line = self._lines.get(timeout=max(timeout_seconds, 0))
        except queue.Empty:
            return None

        if line is None:
            self._lines.put(None)  # the end stays the end for the next read
            return None

        if len(line) > MAX_MESSAGE_SIZE:
            raise RuntimeError("JSON-RPC message exceeds maximum size of 10 MB")

        return line.rstrip("\n\r")

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _read_stdout(self) -> None:
        """Queue the runtime's lines, then None once its output ends."""
        try:
            for line in iter(self._stdout.readline, ""):
                if not self._queue_line(line):
                    return
        except (OSError, ValueError):
            pass
        self._queue_line(None)

    def _queue_line(self, line: str | None) -> bool:
        while not self._closed:
            try:
                self._lines.put(line, timeout=1)
                return True
            except queue.Full:
                continue
        return False

    def _wait_for_response(self, expected_id: int, timeout_seconds: float, ctx_handler) -> object:
        """Block until we receive the response for expected_id."""
        deadline = time.monotonic() + timeout_seconds

        while True:
            # Answered while a call nested in this one was waiting.
            if expected_id in self._answers:
                return self._result(self._answers.pop(expected_id))

            remaining = deadline - time.monotonic()
            line = self.read_line(remaining) if remaining > 0 else None

            if line is None:
                if time.monotonic() >= deadline:
                    raise JsonRpcTimeout(f"JSON-RPC timeout waiting for response to request #{expected_id}")
                raise RuntimeError(f"JSON-RPC connection lost waiting for response to request #{expected_id}")

            if line == "":
                continue

            try:
                decoded = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("Escalated PluginBridge: received non-JSON line: %s", line[:200])
                continue

            if not isinstance(decoded, dict) or "jsonrpc" not in decoded:
                logger.warning(
                    "Escalated PluginBridge: received invalid JSON-RPC message: %s",
                    line[:200],
                )
                continue

            # Incoming request from the runtime (ctx.* callback)
            if "method" in decoded:
                self._handle_incoming_request(decoded, ctx_handler)
                continue

            # Response to one of our requests
            if "id" in decoded:
                msg_id = int(decoded["id"])

                if msg_id == expected_id:
                    return self._result(decoded)

                if msg_id in self._waiting:
                    self._answers[msg_id] = decoded
                    continue

                # The late answer of a call that timed out.
                logger.warning(
                    "Escalated PluginBridge: unexpected response id (expected %s, got %s)",
                    expected_id,
                    msg_id,
                )

    @staticmethod
    def _result(decoded: dict) -> object:
        if "error" in decoded:
            err = decoded["error"]
            raise JsonRpcError(
                err.get("message", "unknown error"),
                code=int(err.get("code", 0)),
            )
        return decoded.get("result")

    def _handle_incoming_request(self, message: dict, ctx_handler) -> None:
        """Dispatch a ctx.* request from the runtime and send the response."""
        msg_id = message.get("id")
        method = message.get("method", "")
        params = message.get("params") or {}

        # The runtime names the host call a ctx call serves. One of a call that
        # timed out must not run in the next call's place, as its user.
        serving = params.get("host_call_id")
        if serving is not None and serving not in self._waiting and method != "ctx.log":
            logger.warning("Escalated PluginBridge: refused '%s' of a call that has ended", method)
            if msg_id is not None:
                self.respond_error(int(msg_id), -32000, "The host call this belongs to has ended.")
            return

        try:
            result = ctx_handler(method, params)
            if msg_id is not None:
                self.respond(int(msg_id), result)
        except Exception as exc:
            logger.warning(
                "Escalated PluginBridge: ctx handler raised for method '%s': %s",
                method,
                exc,
            )
            if msg_id is not None:
                self.respond_error(int(msg_id), -32000, str(exc))

    def _write_line(self, data: str, timeout_seconds: float = WRITE_TIMEOUT_SECONDS) -> None:
        """Write a newline-terminated line to the subprocess stdin."""
        if self.write_blocked:
            raise JsonRpcWriteTimeout("The plugin runtime does not read its input")
        if self._closed:
            raise RuntimeError("The plugin runtime was stopped")

        outcome: queue.Queue = queue.Queue()
        self._writes.put((data + "\n", outcome))
        try:
            error = outcome.get(timeout=timeout_seconds)
        except queue.Empty:
            self.write_blocked = True
            raise JsonRpcWriteTimeout("The plugin runtime does not read its input") from None
        if error is not None:
            raise RuntimeError(f"Failed to write to plugin runtime stdin: {error}") from error

    def _write_stdin(self) -> None:
        """Write the lines in turn and tell each caller how it went."""
        for line, outcome in iter(self._writes.get, None):
            try:
                self._stdin.write(line)
                self._stdin.flush()
                outcome.put(None)
            except (OSError, ValueError) as exc:
                outcome.put(exc)
        # Closing waits for a write in progress, so it is done here.
        with contextlib.suppress(OSError, ValueError):
            self._stdin.close()
