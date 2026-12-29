"""Authenticated localhost-only JSON-lines IPC bridge between MCP server and Floating Bar.

Security:
- Strictly binds to 127.0.0.1 (never exposed to network)
- Requires a per-session random shared secret token on handshake
"""

from __future__ import annotations

import json
import queue
import secrets
import socket
import threading
from typing import Any, Callable


class LocalIPCServer:
    """Threaded localhost JSON-lines server hosted inside the MCP server process."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.host = host
        self.requested_port = port
        self.token = secrets.token_hex(16)
        self._on_event = on_event

        self._sock: socket.socket | None = None
        self._port: int = 0
        self._running = False
        self._accept_thread: threading.Thread | None = None

        self._clients_lock = threading.Lock()
        self._clients: list[socket.socket] = []
        self._prompt_queue: queue.Queue[str] = queue.Queue()
        self._event_log: list[dict[str, Any]] = []
        self._waiting_agents: int = 0
        self._disconnect_sentinel = "__GLIDEX_DISCONNECT__"

    @property
    def has_waiting_agent(self) -> bool:
        with self._clients_lock:
            return self._waiting_agents > 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def connected_clients(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    def start(self) -> int:
        if self._running:
            return self._port
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((self.host, self.requested_port))
        self._sock.listen(4)
        self._sock.settimeout(0.5)
        self._port = int(self._sock.getsockname()[1])
        self._running = True
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()
        return self._port

    def stop(self) -> None:
        self._running = False
        with self._clients_lock:
            for c in list(self._clients):
                try:
                    c.close()
                except Exception:
                    pass
            self._clients.clear()
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while self._running:
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(conn,), daemon=True)
            t.start()

    def _handle_client(self, conn: socket.socket) -> None:
        conn.settimeout(1.0)
        authenticated = False
        buf = b""
        try:
            while self._running:
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8"))
                    except json.JSONDecodeError:
                        continue

                    if not authenticated:
                        if msg.get("type") == "auth" and msg.get("token") == self.token:
                            authenticated = True
                            with self._clients_lock:
                                self._clients.append(conn)
                            self._send_raw(conn, {"type": "auth_ok"})
                        else:
                            self._send_raw(conn, {"type": "auth_failed"})
                            return
                        continue

                    self._dispatch_event(msg)
        finally:
            with self._clients_lock:
                if conn in self._clients:
                    self._clients.remove(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _dispatch_event(self, msg: dict[str, Any]) -> None:
        self._event_log.append(msg)
        mtype = msg.get("type")
        if mtype == "user_prompt":
            text = (msg.get("text") or "").strip()
            enqueued = False
            if text:
                # Atomic ownership check: enqueue ONLY when an MCP agent is actively waiting,
                # preventing duplicate execution between DirectOnScreenAgent and wait_for_bar_prompt!
                with self._clients_lock:
                    agent_waiting = self._waiting_agents > 0
                msg["_enqueued_for_agent"] = agent_waiting
                enqueued = agent_waiting
            # Dispatch _on_event BEFORE waking the waiting agent so mode/state from user_prompt
            # (e.g. TEACH mode) is synced synchronously with zero race condition.
            if self._on_event is not None:
                try:
                    self._on_event(msg)
                except Exception:
                    pass
            if enqueued:
                self._prompt_queue.put(text)
            return
        elif mtype in ("kill_switch", "bar_closed"):
            # Wake up any waiting MCP agent immediately so it knows the session disconnected
            self._prompt_queue.put(self._disconnect_sentinel)
        if self._on_event is not None:
            try:
                self._on_event(msg)
            except Exception:
                pass

    def _send_raw(self, conn: socket.socket, payload: dict[str, Any]) -> None:
        raw = (json.dumps(payload) + "\n").encode("utf-8")
        conn.sendall(raw)

    def broadcast(self, payload: dict[str, Any]) -> int:
        """Send a JSON event to all authenticated Floating Bar clients."""
        raw = (json.dumps(payload) + "\n").encode("utf-8")
        sent = 0
        dead: list[socket.socket] = []
        with self._clients_lock:
            for conn in list(self._clients):
                try:
                    conn.sendall(raw)
                    sent += 1
                except Exception:
                    dead.append(conn)
            for conn in dead:
                if conn in self._clients:
                    self._clients.remove(conn)
        return sent

    def set_agent_waiting(self, delta: int) -> None:
        """Increment (+1) or decrement (-1) the count of async MCP agents listening for orb prompts."""
        with self._clients_lock:
            self._waiting_agents = max(0, self._waiting_agents + delta)

    def wait_for_prompt(self, timeout: float = 120.0) -> str | None:
        """Block until the user submits a prompt from the Floating Bar or disconnects."""
        with self._clients_lock:
            self._waiting_agents += 1
        try:
            return self._prompt_queue.get(timeout=timeout)
        except queue.Empty:
            return None
        finally:
            with self._clients_lock:
                self._waiting_agents = max(0, self._waiting_agents - 1)

    def is_disconnect_signal(self, value: str | None) -> bool:
        return value == self._disconnect_sentinel

    def pop_prompt_nowait(self) -> str | None:
        try:
            return self._prompt_queue.get_nowait()
        except queue.Empty:
            return None


class LocalIPCClient:
    """Lightweight localhost JSON-lines client used by the Floating Bar UI process."""

    def __init__(
        self,
        host: str,
        port: int,
        token: str,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        on_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self._on_message = on_message
        self._on_disconnect = on_disconnect
        self._sock: socket.socket | None = None
        self._running = False
        self._lock = threading.Lock()
        self._recv_thread: threading.Thread | None = None
        self.authenticated = False

    def connect(self, timeout: float = 3.0) -> bool:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout)
            sock.settimeout(2.0)
            auth_payload = (json.dumps({"type": "auth", "token": self.token}) + "\n").encode("utf-8")
            sock.sendall(auth_payload)
            resp_raw = b""
            while b"\n" not in resp_raw:
                chunk = sock.recv(1024)
                if not chunk:
                    sock.close()
                    return False
                resp_raw += chunk
            first_line, remainder = resp_raw.split(b"\n", 1)
            resp = json.loads(first_line.decode("utf-8"))
            if resp.get("type") != "auth_ok":
                sock.close()
                return False

            self._sock = sock
            self._sock.settimeout(0.5)
            self.authenticated = True
            self._running = True
            self._recv_thread = threading.Thread(
                target=self._recv_loop, args=(remainder,), daemon=True
            )
            self._recv_thread.start()
            return True
        except Exception:
            return False

    def send(self, payload: dict[str, Any]) -> bool:
        with self._lock:
            if not self._sock or not self.authenticated:
                return False
            try:
                self._sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                return True
            except Exception:
                return False

    def close(self) -> None:
        self._running = False
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None

    def _recv_loop(self, initial_buf: bytes = b"") -> None:
        buf = initial_buf
        while self._running and self._sock is not None:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except json.JSONDecodeError:
                    continue
                if self._on_message is not None:
                    try:
                        self._on_message(msg)
                    except Exception:
                        pass
            try:
                chunk = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk

        # If the server disconnected unexpectedly (forced stop / MCP restart / end_session),
        # notify the Floating Bar so it closes cleanly instead of lingering as an orphan!
        was_running = self._running
        self._running = False
        if was_running and self._on_disconnect is not None:
            try:
                self._on_disconnect()
            except Exception:
                pass
