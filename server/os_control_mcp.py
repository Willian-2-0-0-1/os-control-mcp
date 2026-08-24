#!/usr/bin/env python3
"""Low-latency interactive shell MCP server.

The server keeps real terminal sessions alive instead of spawning a new
process for every command.  It speaks MCP JSONL over stdio and supports
POSIX PTYs plus Windows ConPTY through the optional ``pywinpty`` package.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


CONFIRM = "I understand this command changes the system"
DEFAULT_BUFFER_CHUNKS = 2048
DEFAULT_WAIT_MS = 250
MAX_WAIT_MS = 5000


def log(message: str) -> None:
    print(f"[os-control] {message}", file=sys.stderr, flush=True)


def send_json(value: dict[str, Any]) -> None:
    # MCP stdio uses one JSON-RPC message per line.
    sys.stdout.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def read_json() -> dict[str, Any] | None:
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if line:
            return json.loads(line.decode("utf-8"))


def shell_command(shell_id: str) -> list[str]:
    wsl_distro = os.environ.get("OS_CONTROL_WSL_DISTRO", "kali-linux")
    commands = {
        "bash": ["bash", "--noprofile", "--norc", "-i"],
        "sh": ["sh", "-i"],
        "zsh": ["zsh", "-f", "-i"],
        "cmd": ["cmd.exe", "/Q"],
        "powershell": ["powershell.exe", "-NoLogo", "-NoProfile"],
        "pwsh": ["pwsh", "-NoLogo", "-NoProfile"],
        "wsl-bash": [
            "wsl.exe", "-d", wsl_distro, "--",
            "bash", "--noprofile", "--norc", "-i",
        ],
    }
    if shell_id not in commands:
        raise ValueError(f"Shell não suportado: {shell_id}")
    executable = commands[shell_id][0]
    if shutil.which(executable) is None and not Path(executable).exists():
        raise RuntimeError(f"Executável não encontrado: {executable}")
    return commands[shell_id]


def dangerous_command(command: str) -> bool:
    patterns = (
        r"\brm\s+-[^\n]*r",
        r"\b(del|erase|rmdir)\b[^\n]*/s",
        r"\b(format|diskpart|shutdown|reboot|poweroff)\b",
        r"\b(stop-computer|restart-computer|remove-item)\b",
        r"\b(reg\s+(add|delete)|set-netfirewallrule|netsh\s+advfirewall)\b",
        r"\b(chmod|chown)\s+(-[^\n]*)?777\b",
    )
    lowered = command.lower()
    return any(re.search(pattern, lowered) for pattern in patterns)


class Backend:
    """Process/terminal backend interface."""

    pid: int | None = None

    def start(self, argv: list[str], cwd: str | None) -> None:
        raise NotImplementedError

    def read(self) -> bytes:
        raise NotImplementedError

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def interrupt(self) -> None:
        self.write(b"\x03")

    def resize(self, cols: int, rows: int) -> None:
        return

    def poll(self) -> int | None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class PosixPtyBackend(Backend):
    def __init__(self) -> None:
        self.master_fd: int | None = None
        self.process: subprocess.Popen[bytes] | None = None

    def start(self, argv: list[str], cwd: str | None) -> None:
        import fcntl
        import os as posix_os
        import pty
        import struct
        import termios

        master, slave = pty.openpty()
        try:
            self.process = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=cwd,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            posix_os.close(slave)
        self.master_fd = master
        self.pid = self.process.pid
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
        os.set_blocking(master, False)

    def read(self) -> bytes:
        if self.master_fd is None:
            return b""
        try:
            return os.read(self.master_fd, 65536)
        except BlockingIOError:
            return b""
        except OSError:
            return b""

    def write(self, data: bytes) -> None:
        assert self.master_fd is not None
        os.write(self.master_fd, data)

    def interrupt(self) -> None:
        # Ctrl-C through the PTY behaves like a real terminal keystroke.
        self.write(b"\x03")

    def resize(self, cols: int, rows: int) -> None:
        import fcntl
        import struct
        import termios

        if self.master_fd is not None:
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def poll(self) -> int | None:
        return self.process.poll() if self.process else 1

    def close(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None


class WindowsConPtyBackend(Backend):
    def __init__(self) -> None:
        self.process: Any = None
        self.fallback: subprocess.Popen[bytes] | None = None

    def start(self, argv: list[str], cwd: str | None) -> None:
        try:
            from winpty import PtyProcess  # type: ignore
        except ImportError:
            self.fallback = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                bufsize=0,
            )
            self.pid = self.fallback.pid
            log("pywinpty ausente; usando pipes sem ConPTY")
            return

        command = subprocess.list2cmdline(argv)
        try:
            self.process = PtyProcess.spawn(command, cwd=cwd)
        except TypeError:
            self.process = PtyProcess.spawn(command)
        self.pid = getattr(self.process, "pid", None)
        self.resize(120, 32)

    def read(self) -> bytes:
        if self.process is not None:
            try:
                value = self.process.read()
                return value.encode("utf-8", "replace") if value else b""
            except (EOFError, OSError):
                return b""
        if self.fallback and self.fallback.stdout:
            try:
                return os.read(self.fallback.stdout.fileno(), 65536)
            except OSError:
                return b""
        return b""

    def write(self, data: bytes) -> None:
        text = data.decode("utf-8", "replace")
        if self.process is not None:
            self.process.write(text)
        elif self.fallback and self.fallback.stdin:
            self.fallback.stdin.write(data)
            self.fallback.stdin.flush()

    def interrupt(self) -> None:
        if self.process is not None and hasattr(self.process, "sendintr"):
            self.process.sendintr()
        else:
            self.write(b"\x03")

    def resize(self, cols: int, rows: int) -> None:
        if self.process is not None and hasattr(self.process, "setwinsize"):
            self.process.setwinsize(rows, cols)

    def poll(self) -> int | None:
        if self.process is not None:
            return None if self.process.isalive() else getattr(self.process, "exitstatus", 0)
        return self.fallback.poll() if self.fallback else 1

    def close(self) -> None:
        if self.process is not None:
            try:
                self.process.terminate()
            except (AttributeError, OSError):
                pass
        if self.fallback and self.fallback.poll() is None:
            self.fallback.terminate()


@dataclass
class OutputChunk:
    seq: int
    at: float
    data: str


class Session:
    def __init__(self, name: str, shell: str, cwd: str | None, cols: int, rows: int) -> None:
        self.id = f"sess_{uuid.uuid4().hex[:16]}"
        self.name = name
        self.shell = shell
        self.cwd = cwd or str(Path.cwd())
        self.created_at = time.time()
        self.backend: Backend = PosixPtyBackend() if os.name != "nt" else WindowsConPtyBackend()
        self.buffer: deque[OutputChunk] = deque(maxlen=DEFAULT_BUFFER_CHUNKS)
        self.seq = 0
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.closed = False
        self.cols = cols
        self.rows = rows
        self.reader: threading.Thread | None = None

    def start(self) -> None:
        self.backend.start(shell_command(self.shell), self.cwd)
        self.backend.resize(self.cols, self.rows)
        self.reader = threading.Thread(target=self._read_loop, name=f"os-control-{self.id}", daemon=True)
        self.reader.start()

    def _read_loop(self) -> None:
        while True:
            data = self.backend.read()
            if data:
                with self.changed:
                    self.seq += 1
                    self.buffer.append(OutputChunk(self.seq, time.time(), data.decode("utf-8", "replace")))
                    self.changed.notify_all()
                continue
            if self.backend.poll() is not None:
                with self.changed:
                    self.closed = True
                    self.changed.notify_all()
                return
            time.sleep(0.01)

    def alive(self) -> bool:
        return self.backend.poll() is None and not self.closed

    def status(self) -> dict[str, Any]:
        return {
            "session_id": self.id,
            "name": self.name,
            "shell": self.shell,
            "cwd": self.cwd,
            "pid": self.backend.pid,
            "alive": self.alive(),
            "exit_code": self.backend.poll(),
            "output_seq": self.seq,
        }

    def read_output(self, since_seq: int, wait_ms: int, max_bytes: int) -> dict[str, Any]:
        wait_ms = max(0, min(wait_ms, MAX_WAIT_MS))
        deadline = time.monotonic() + wait_ms / 1000
        with self.changed:
            while self.seq <= since_seq and self.alive() and time.monotonic() < deadline:
                self.changed.wait(timeout=max(0.01, deadline - time.monotonic()))
            chunks = [chunk for chunk in self.buffer if chunk.seq > since_seq]
            truncated = bool(chunks and since_seq < self.buffer[0].seq - 1)
            output = "".join(chunk.data for chunk in chunks)
            if len(output.encode("utf-8")) > max_bytes:
                encoded = output.encode("utf-8")[-max_bytes:]
                output = encoded.decode("utf-8", "replace")
                truncated = True
            return {
                "session_id": self.id,
                "output": output,
                "chunks": len(chunks),
                "next_seq": self.seq,
                "truncated": truncated,
                "alive": self.alive(),
                "exit_code": self.backend.poll(),
            }

    def send(self, text: str, press_enter: bool) -> None:
        suffix = "\r\n" if os.name == "nt" else "\n"
        payload = text + (suffix if press_enter else "")
        self.backend.write(payload.encode("utf-8"))

    def close(self) -> None:
        self.backend.close()
        with self.changed:
            self.closed = True
            self.changed.notify_all()


class SessionManager:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.lock = threading.RLock()

    def create(self, name: str, shell: str, cwd: str | None, cols: int, rows: int) -> Session:
        session = Session(name, shell, cwd, cols, rows)
        session.start()
        with self.lock:
            self.sessions[session.id] = session
        return session

    def get(self, session_id: str) -> Session:
        with self.lock:
            if session_id not in self.sessions:
                raise ValueError(f"Sessão não encontrada: {session_id}")
            return self.sessions[session_id]

    def delete(self, session_id: str) -> dict[str, Any]:
        session = self.get(session_id)
        session.close()
        with self.lock:
            self.sessions.pop(session_id, None)
        return {"ok": True, "session_id": session_id}

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            return [session.status() for session in self.sessions.values()]


MANAGER = SessionManager()


TOOLS = [
    {
        "name": "os_list_sessions",
        "description": "Lista sessões persistentes de Bash, CMD, PowerShell ou WSL.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "os_create_session",
        "description": "Cria um terminal persistente. O processo continua vivo entre chamadas.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "shell": {"type": "string", "enum": ["bash", "sh", "zsh", "cmd", "powershell", "pwsh", "wsl-bash"]},
                "cwd": {"type": "string"},
                "cols": {"type": "integer", "minimum": 40, "maximum": 300, "default": 120},
                "rows": {"type": "integer", "minimum": 10, "maximum": 100, "default": 32},
            },
            "required": ["name", "shell"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_send_input",
        "description": "Envia texto imediatamente para o terminal selecionado, como digitação real.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "text": {"type": "string"},
                "press_enter": {"type": "boolean", "default": True},
                "confirm": {"type": "string", "enum": [CONFIRM]},
            },
            "required": ["session_id", "text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_read_output",
        "description": "Lê saída incremental do terminal. Use since_seq para não reler dados antigos.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "since_seq": {"type": "integer", "minimum": 0, "default": 0},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_MS, "default": DEFAULT_WAIT_MS},
                "max_bytes": {"type": "integer", "minimum": 256, "maximum": 1000000, "default": 200000},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_session_status",
        "description": "Retorna PID, shell, diretório, estado e sequência de saída da sessão.",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_interrupt",
        "description": "Envia Ctrl-C para interromper o processo em primeiro plano.",
        "inputSchema": {
            "type": "object",
            "properties": {"session_id": {"type": "string"}},
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_resize_session",
        "description": "Altera o tamanho virtual do terminal para programas interativos.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "cols": {"type": "integer", "minimum": 40, "maximum": 300},
                "rows": {"type": "integer", "minimum": 10, "maximum": 100},
            },
            "required": ["session_id", "cols", "rows"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_close_session",
        "description": "Encerra uma sessão persistente. Exige confirmação explícita.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "confirm": {"type": "string", "enum": [CONFIRM]},
            },
            "required": ["session_id", "confirm"],
            "additionalProperties": False,
        },
    },
]


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "os_list_sessions":
        return {"sessions": MANAGER.list()}
    if name == "os_create_session":
        session = MANAGER.create(
            name=args["name"],
            shell=args["shell"],
            cwd=args.get("cwd"),
            cols=int(args.get("cols", 120)),
            rows=int(args.get("rows", 32)),
        )
        return session.status()
    if name == "os_send_input":
        session = MANAGER.get(args["session_id"])
        text = str(args["text"])
        if dangerous_command(text) and args.get("confirm") != CONFIRM:
            raise ValueError(f"Comando sensível bloqueado. Para confirmar, use confirm exatamente: {CONFIRM}")
        session.send(text, bool(args.get("press_enter", True)))
        return {"ok": True, "session_id": session.id, "sent_chars": len(text), "output_seq": session.seq}
    if name == "os_read_output":
        return MANAGER.get(args["session_id"]).read_output(
            since_seq=int(args.get("since_seq", 0)),
            wait_ms=int(args.get("wait_ms", DEFAULT_WAIT_MS)),
            max_bytes=int(args.get("max_bytes", 200000)),
        )
    if name == "os_session_status":
        return MANAGER.get(args["session_id"]).status()
    if name == "os_interrupt":
        session = MANAGER.get(args["session_id"])
        session.backend.interrupt()
        return {"ok": True, "session_id": session.id}
    if name == "os_resize_session":
        session = MANAGER.get(args["session_id"])
        session.backend.resize(int(args["cols"]), int(args["rows"]))
        return {"ok": True, "session_id": session.id, "cols": int(args["cols"]), "rows": int(args["rows"])}
    if name == "os_close_session":
        if args.get("confirm") != CONFIRM:
            raise ValueError(f"Encerramento bloqueado. Para confirmar, use confirm exatamente: {CONFIRM}")
        return MANAGER.delete(args["session_id"])
    raise ValueError(f"Ferramenta desconhecida: {name}")


def main() -> None:
    while True:
        request = read_json()
        if request is None:
            for session_id in list(MANAGER.sessions):
                try:
                    MANAGER.delete(session_id)
                except Exception:
                    pass
            return
        request_id = request.get("id")
        method = request.get("method")
        if method == "initialize":
            send_json({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": request.get("params", {}).get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "os-control-mcp", "version": "0.1.0"},
                },
            })
        elif method == "tools/list":
            send_json({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            try:
                params = request.get("params", {})
                result = call_tool(params.get("name", ""), params.get("arguments", {}))
                send_json({"jsonrpc": "2.0", "id": request_id, "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                    "structuredContent": result,
                }})
            except Exception as exc:
                send_json({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": str(exc)}})
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif request_id is not None:
            send_json({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Método não suportado: {method}"}})


if __name__ == "__main__":
    main()
