"""
Core bridge between Django and the Node.js plugin runtime.

Architecture
────────────
The bridge spawns ``node @escalated-dev/plugin-runtime`` as a long-lived
child process.  Communication is bidirectional JSON-RPC 2.0 over stdio
(newline-delimited JSON).  The plugin runtime loads all installed SDK
plugins, handles their lifecycle, and routes hook dispatches from the host.

The process is spawned LAZILY on the first hook dispatch, not at boot time.
This avoids slowing down requests that never touch plugins (health checks,
etc.).

Heartbeat & restart
───────────────────
The process is monitored via poll().  On crash or timeout the process is
killed and restarted with exponential backoff (up to 5 minutes).

Queue depth
───────────
Action hook messages are queued internally up to 1 000 entries.  Beyond
that new action hooks are dropped with a warning.  Filter hooks return the
unmodified value instead of being dropped.
"""

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager

from django.http import Http404

logger = logging.getLogger("escalated.bridge")

DEFAULT_RUNTIME_COMMAND = "node node_modules/@escalated-dev/plugin-runtime/build/bin/escalated-plugins.js"

PROTOCOL_VERSION = "1.0"
HOST_NAME = "django"

TIMEOUT_ACTION = 30
TIMEOUT_FILTER = 5
TIMEOUT_ENDPOINT = 30
TIMEOUT_WEBHOOK = 60
TIMEOUT_HANDSHAKE = 15
TIMEOUT_MANIFEST = 15

MAX_BACKOFF_SECS = 300  # 5 minutes
MAX_QUEUE_DEPTH = 1000


def active_names(names) -> list[str]:
    """
    The SDK plugins among *names* that were not deactivated, in the given order.

    Their state is in the plugins table under the slug of their name. A plugin
    without a row is active: the admin plugin list does not show SDK plugins,
    so installing the package is what turns them on. None is active when the
    table cannot be read.
    """
    from escalated.plugin_models import EscalatedPlugin
    from escalated.plugin_ui_service import PluginUIService

    slugs = {name: PluginUIService.slug(name) for name in names}
    if not slugs:
        return []
    try:
        inactive = set(
            EscalatedPlugin.objects.inactive().filter(slug__in=slugs.values()).values_list("slug", flat=True)
        )
    except Exception as exc:
        logger.debug("Escalated PluginBridge: could not read which plugins are active: %s", exc)
        return []
    return [name for name, slug in slugs.items() if slug not in inactive]


class PluginBridge:
    """
    Manages the lifecycle of the Node.js plugin runtime subprocess and
    provides high-level methods for dispatching hooks and calling plugin
    endpoints.
    """

    def __init__(self):
        from escalated.bridge.context_handler import ContextHandler
        from escalated.bridge.route_registrar import RouteRegistrar

        self._process: subprocess.Popen | None = None
        self._rpc = None  # JsonRpcClient, set after spawn

        # Held around each whole call to the runtime, with the ctx calls it
        # answers: the threads of a worker share the pipe, the current plugin
        # and the acting user. Reentrant, as a ctx.emit nests a call.
        self._lock = threading.RLock()

        # What the runtime said it supports in the handshake
        self._sends_host_call_ids: bool = False
        self._supports_http_contract: bool = False

        self._context_handler = ContextHandler()
        self._context_handler.serving = []
        self._context_handler.set_bridge(self)

        self._route_registrar = RouteRegistrar(self)

        self._manifests: dict[str, dict] = {}
        self._booted: bool = False
        self._routes_registered: bool = False

        # Crash-restart state
        self._restart_attempts: int = 0
        self._last_restart_at: float = 0.0

        # Pending action count (enforces queue depth limit)
        self._pending_action_count: int = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def boot(self) -> None:
        """
        Boot the bridge: spawn the runtime, perform the handshake, retrieve
        plugin manifests, and register URL patterns.

        Called from EscalatedConfig.ready().  Safe to call when Node.js is
        not installed — any exception is caught and logged (SDK plugins will
        simply be unavailable).
        """
        with self._lock:
            self._boot()

    def _boot(self) -> None:
        if self._booted:
            return

        if not self._is_runtime_available():
            logger.info("Escalated PluginBridge: Node.js runtime not available — SDK plugins disabled")
            return

        try:
            self._ensure_running()
            self._fetch_manifests()
            self._register_routes()
            self._booted = True
        except Exception as exc:
            logger.warning("Escalated PluginBridge: boot failed — SDK plugins disabled: %s", exc)
            self._teardown()

    def dispatch_action(self, hook: str, event: dict) -> None:
        """
        Dispatch a fire-and-forget action hook to SDK plugins.

        Blocks until the runtime acknowledges the action (or until the 30 s
        timeout).  Errors are caught and logged — action hooks are
        best-effort.
        """
        if self._pending_action_count >= MAX_QUEUE_DEPTH:
            logger.warning("Escalated PluginBridge: action queue full — dropping action '%s'", hook)
            return

        self._pending_action_count += 1
        try:
            with self._serving("__host__"):
                if not self._ensure_alive():
                    return

                # The runtime loads every installed plugin and runs the ones named here.
                active = active_names(self._manifests)
                if not active:
                    return

                self._context_handler.serving = active
                try:
                    self._call("action", {"hook": hook, "event": event, "plugins": active}, TIMEOUT_ACTION)
                except Exception as exc:
                    logger.warning("Escalated PluginBridge: action '%s' failed: %s", hook, exc)
                    self._handle_crash()
        finally:
            self._pending_action_count -= 1

    def apply_filter(self, hook: str, value: object) -> object:
        """
        Apply a filter hook through SDK plugins.

        Returns the filtered value, or the original value on timeout/error.
        """
        with self._serving("__host__"):
            if not self._ensure_alive():
                return value

            active = active_names(self._manifests)
            if not active:
                return value

            self._context_handler.serving = active
            try:
                result = self._call("filter", {"hook": hook, "value": value, "plugins": active}, TIMEOUT_FILTER)
                return result if result is not None else value
            except Exception as exc:
                logger.warning(
                    "Escalated PluginBridge: filter '%s' failed — returning unmodified value: %s",
                    hook,
                    exc,
                )
                self._handle_crash()
                return value

    def run_cron(self, plugin: str, schedule: str) -> bool:
        """
        Run one cron schedule of an SDK plugin (``cron {plugin, schedule}``),
        as no user, within the action timeout. A failure is logged, never
        raised. Returns whether the runtime took the call.
        """
        with self._serving(plugin, acting_user=None):
            if not self._ensure_alive():
                return False

            try:
                self._call("cron", {"plugin": plugin, "schedule": schedule}, TIMEOUT_ACTION)
                return True
            except Exception as exc:
                logger.warning("Escalated PluginBridge: %s cron '%s' failed: %s", plugin, schedule, exc)
                self._handle_crash()
                return False

    def run_due_cron(self, now) -> int:
        """
        Send ``cron`` for every schedule (manifest ``cronSchedules``) of every
        active SDK plugin the runtime loaded that is due in the minute of *now*
        (UTC), one after another. An unreadable schedule is logged and
        skipped; a failing one never stops the others. Returns how many ran.
        """
        from escalated.plugin_cron import due

        if not self._ensure_alive():
            return 0

        ran = 0
        for name in active_names(self._manifests):
            manifest = self._manifests[name]
            schedules = manifest.get("cronSchedules") if isinstance(manifest, dict) else None
            for schedule in schedules if isinstance(schedules, list) else []:
                if not isinstance(schedule, str):
                    continue
                try:
                    is_due = due(schedule, now)
                except ValueError as exc:
                    logger.warning("Escalated PluginBridge: %s cron '%s' skipped: %s", name, schedule, exc)
                    continue
                if is_due:
                    self.run_cron(name, schedule)
                    ran += 1
        return ran

    def badge(self, plugin: str, component: str, user=None):
        """
        Ask an SDK plugin for a widget's badge (``badge {plugin, component}``)
        as *user*, the viewer, within the filter timeout. A number or a
        string; ``None`` when the runtime fails or answers anything else.
        """
        with self._serving(plugin, acting_user=user):
            if not self._ensure_alive():
                return None

            try:
                answer = self._call("badge", {"plugin": plugin, "component": component}, TIMEOUT_FILTER)
            except Exception as exc:
                logger.warning("Escalated PluginBridge: %s badge %s failed: %s", plugin, component, exc)
                self._handle_crash()
                return None

        if isinstance(answer, bool) or not isinstance(answer, (int, float, str)):
            return None
        return answer

    def call_endpoint(
        self,
        plugin: str,
        method: str,
        path: str,
        request: dict | None = None,
    ) -> object:
        """
        Call a plugin's data endpoint (used by API route handlers and page
        props).

        Raises RuntimeError if the runtime is not available, Http404 if the
        plugin was deactivated.
        """
        request = request or {}
        with self._serving(plugin):
            self._require_callable(plugin, request)
            return self._call(
                "endpoint",
                {
                    "plugin": plugin,
                    "method": method,
                    "path": path,
                    "body": request.get("body"),
                    "headers": request.get("headers") or {},
                    **self._transport(request),
                },
                TIMEOUT_ENDPOINT,
            )

    def call_webhook(
        self,
        plugin: str,
        method: str,
        path: str,
        body: dict,
        headers: dict,
        transport: dict | None = None,
    ) -> object:
        """
        Call a plugin's webhook handler (used by webhook route handlers).

        Raises RuntimeError if the runtime is not available, Http404 if the
        plugin was deactivated.
        """
        transport = transport or {}
        with self._serving(plugin):
            self._require_callable(plugin, transport)
            return self._call(
                "webhook",
                {
                    "plugin": plugin,
                    "method": method,
                    "path": path,
                    "body": body,
                    "headers": headers,
                    **self._transport(transport),
                },
                TIMEOUT_WEBHOOK,
            )

    @contextmanager
    def _serving(self, plugin: str, **acting_user):
        """
        Hold the runtime for one call served for *plugin* (and ``acting_user``
        when given), and put back what was being served before.
        """
        handler = self._context_handler
        with self._lock:
            before = handler.current_plugin, handler._acting_user, handler.serving
            handler.set_current_plugin(plugin)
            # Hooks go to several plugins and name them once they are known.
            handler.serving = [] if plugin == "__host__" else [plugin]
            if "acting_user" in acting_user:
                handler.set_acting_user(acting_user["acting_user"])
            try:
                yield
            finally:
                handler.set_current_plugin(before[0])
                handler.set_acting_user(before[1])
                handler.serving = before[2]

    def _call(self, method: str, params: dict, timeout: int) -> object:
        from escalated.bridge.json_rpc_client import JsonRpcTimeout, JsonRpcWriteTimeout

        try:
            return self._rpc.call(method, params, timeout, self._context_handler.handle)
        except JsonRpcWriteTimeout:
            self._teardown()
            raise
        except JsonRpcTimeout:
            # The plugin may still be at work. A runtime that does not say
            # which call its ctx calls belong to could make them in the next
            # call's place, so it is started afresh.
            if not self._sends_host_call_ids:
                self._teardown()
            raise

    def _require_callable(self, plugin: str, request: dict) -> None:
        if not self._ensure_alive():
            raise RuntimeError("Plugin runtime is not available")
        # A deactivated plugin's pages, endpoints and webhooks do not exist.
        if not active_names([plugin]):
            raise Http404("Plugin is not active.")
        if "httpContract" in request and not self._supports_http_contract:
            raise RuntimeError("Upgrade the plugin runtime to support HTTP contract version 1.")

    @staticmethod
    def _transport(request: dict) -> dict:
        """The parts of a request every endpoint and webhook call carries."""
        extra = {key: request[key] for key in ("httpContract", "rawBodyBase64", "clientIp") if key in request}
        return {"params": request.get("params") or {}, "query": request.get("query") or {}, **extra}

    def get_manifests(self) -> dict[str, dict]:
        """Return plugin manifests keyed by plugin name (empty if not booted)."""
        return dict(self._manifests)

    def is_booted(self) -> bool:
        """Return whether the bridge has successfully booted."""
        return self._booted

    def get_plugin_urls(self) -> list:
        """
        Return a list of Django URL patterns registered from plugin manifests.

        Returns an empty list if the bridge has not booted or no manifests
        were received.
        """
        return self._route_registrar.get_url_patterns()

    # ------------------------------------------------------------------
    # Process lifecycle
    # ------------------------------------------------------------------

    def _is_runtime_available(self) -> bool:
        """Check that Node.js is available and SDK plugins are enabled."""

        # Honour the SDK_ENABLED config key if present
        escalated_settings = {}
        try:
            from django.conf import settings

            escalated_settings = getattr(settings, "ESCALATED", {})
        except Exception:
            pass

        if not escalated_settings.get("SDK_ENABLED", True):
            return False

        node_path = shutil.which("node")
        if node_path is None:
            return False

        try:
            result = subprocess.run(
                ["node", "--version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.returncode == 0 and result.stdout.strip().startswith("v")
        except Exception:
            return False

    def _spawn(self) -> None:
        """Spawn the Node.js plugin runtime subprocess."""
        from django.conf import settings

        escalated_settings = getattr(settings, "ESCALATED", {})

        command = escalated_settings.get("RUNTIME_COMMAND", DEFAULT_RUNTIME_COMMAND)

        cwd = escalated_settings.get(
            "RUNTIME_CWD",
            getattr(settings, "BASE_DIR", os.getcwd()),
        )

        try:
            self._process = subprocess.Popen(
                command,
                shell=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=str(cwd),
                text=True,  # text mode — we exchange UTF-8 JSON lines
                encoding="utf-8",
                errors="replace",
                bufsize=1,  # line-buffered
                start_new_session=True,  # POSIX: lets _teardown end its whole group
            )
        except OSError as exc:
            raise RuntimeError(f"Failed to spawn plugin runtime '{command}': {exc}") from exc

        from escalated.bridge.json_rpc_client import JsonRpcClient

        self._rpc = JsonRpcClient(
            self._process.stdin,
            self._process.stdout,
        )

        threading.Thread(
            target=self._log_stderr, args=(self._process.stderr,), name="escalated-plugin-stderr", daemon=True
        ).start()

        logger.info("Escalated PluginBridge: plugin runtime spawned (pid %d)", self._process.pid)

    @staticmethod
    def _log_stderr(stderr) -> None:
        """Read the runtime's stderr to its end: a full pipe would block the runtime."""
        try:
            for line in stderr:
                level = logging.DEBUG if line.startswith("escalated-plugin-runtime: ready") else logging.WARNING
                logger.log(level, "[plugin-runtime] %s", line.rstrip()[:2000])
        except (OSError, ValueError):
            pass

    def _handshake(self) -> None:
        """Perform the protocol handshake with the runtime."""
        result = self._rpc.call(
            "handshake",
            {
                "protocol_version": PROTOCOL_VERSION,
                "host": HOST_NAME,
                "host_version": self._host_version(),
            },
            TIMEOUT_HANDSHAKE,
            self._context_handler.handle,
        )

        if not (result or {}).get("compatible", False):
            runtime_ver = (result or {}).get("runtime_version", "unknown")
            protocol_ver = (result or {}).get("protocol_version", "unknown")
            raise RuntimeError(
                f"Plugin runtime protocol mismatch: runtime speaks v{protocol_ver} "
                f"(runtime v{runtime_ver}), host speaks v{PROTOCOL_VERSION}"
            )

        self._sends_host_call_ids = result.get("host_call_ids") is True
        self._context_handler.host_call_ids = self._sends_host_call_ids
        self._supports_http_contract = 1 in (result.get("http_contract_versions") or [])

        logger.info(
            "Escalated PluginBridge: handshake OK (runtime v%s, protocol v%s)",
            (result or {}).get("runtime_version", "unknown"),
            (result or {}).get("protocol_version", "unknown"),
        )

    def _fetch_manifests(self) -> None:
        """Fetch plugin manifests from the runtime and store them locally."""
        result = self._rpc.call(
            "manifest",
            {},
            TIMEOUT_MANIFEST,
            self._context_handler.handle,
        )

        # The runtime sends an object keyed by plugin name.
        manifests = result.values() if isinstance(result, dict) else result
        if isinstance(result, (dict, list)):
            for manifest in manifests:
                name = manifest.get("name") if isinstance(manifest, dict) else None
                if name:
                    self._manifests[name] = manifest

        logger.info(
            "Escalated PluginBridge: received manifests for plugins: %s",
            list(self._manifests.keys()),
        )

    def _register_routes(self) -> None:
        """Register Django URL patterns from the loaded manifests."""
        if self._routes_registered or not self._manifests:
            return
        self._route_registrar.register_all(self._manifests)
        self._routes_registered = True

    def _ensure_running(self) -> bool:
        """
        Ensure the runtime is running, spawning it lazily if needed.

        Returns False if the runtime could not be started.
        """
        if self._is_process_alive():
            return True

        # Exponential backoff on repeated restarts
        if self._restart_attempts > 0:
            backoff = min(
                int(2 ** (self._restart_attempts - 1)) * 5,
                MAX_BACKOFF_SECS,
            )
            elapsed = time.monotonic() - self._last_restart_at
            if elapsed < backoff:
                logger.debug(
                    "Escalated PluginBridge: waiting for backoff before restart (%.0f s remaining)",
                    backoff - elapsed,
                )
                return False

        try:
            self._teardown()
            self._spawn()
            self._handshake()
            self._fetch_manifests()
            self._register_routes()
            self._restart_attempts = 0
            self._booted = True
            return True
        except Exception as exc:
            self._restart_attempts += 1
            self._last_restart_at = time.monotonic()
            logger.error(
                "Escalated PluginBridge: failed to start plugin runtime (attempt %d): %s",
                self._restart_attempts,
                exc,
            )
            self._teardown()
            return False

    def _ensure_alive(self) -> bool:
        """Check process liveness, restarting if necessary."""
        with self._lock:
            return self._check_alive()

    def _check_alive(self) -> bool:
        if not self._is_runtime_available():
            return False
        if self._is_process_alive():
            return True
        return self._ensure_running()

    def _is_process_alive(self) -> bool:
        """Return True if the subprocess is still running."""
        if self._process is None:
            return False
        return self._process.poll() is None

    def _handle_crash(self) -> None:
        """Clean up after a crash so the next call triggers a restart."""
        if not self._is_process_alive():
            logger.warning("Escalated PluginBridge: plugin runtime process has crashed — will restart on next dispatch")
            self._teardown()

    def _teardown(self) -> None:
        """Terminate the subprocess and release all handles."""
        blocked = getattr(self._rpc, "write_blocked", False)
        if hasattr(self._rpc, "close"):
            self._rpc.close()
        if self._process is not None:
            try:
                if not blocked:
                    # The end of its input also ends a runtime a shell started.
                    self._process.stdin.close()
                # One that does not read never sees that end, and terminate()
                # may reach only the shell.
                elif os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(self._process.pid)], capture_output=True, timeout=10
                    )
                else:
                    os.killpg(self._process.pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                self._process.terminate()
                try:
                    self._process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait()
            except Exception:
                pass

        self._process = None
        self._rpc = None

    def _host_version(self) -> str:
        """Return the escalated-django package version."""
        try:
            from importlib.metadata import version

            return version("escalated-django")
        except Exception:
            pass
        # Fallback: read pyproject.toml from the package root
        try:
            pkg_root = os.path.join(os.path.dirname(__file__), "..", "..")
            pyproject = os.path.join(pkg_root, "pyproject.toml")
            if os.path.isfile(pyproject):
                import re

                with open(pyproject, encoding="utf-8") as fh:
                    content = fh.read()
                match = re.search(r'^version\s*=\s*"([^"]+)"', content, re.MULTILINE)
                if match:
                    return match.group(1)
        except Exception:
            pass
        return "0.0.0"

    # ------------------------------------------------------------------
    # Destructor
    # ------------------------------------------------------------------

    def __del__(self):
        self._teardown()


# ---------------------------------------------------------------------------
# Module-level singleton — created lazily so it does not execute at import
# time (avoids issues during Django setup / migration).
# ---------------------------------------------------------------------------

_bridge_instance: PluginBridge | None = None


def get_bridge() -> PluginBridge:
    """Return the module-level singleton PluginBridge instance."""
    global _bridge_instance
    if _bridge_instance is None:
        _bridge_instance = PluginBridge()
    return _bridge_instance
