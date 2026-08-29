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
SERVER_VERSION = "0.4.0"
DEFAULT_BUFFER_CHUNKS = 2048
MAX_BUFFER_CHUNKS = 8192
MAX_BUFFER_BYTES = 16 * 1024 * 1024
DEFAULT_WAIT_MS = 250
MAX_WAIT_MS = 5000
DEFAULT_READ_BYTES = 200000
MAX_READ_BYTES = 1000000
MAX_INPUT_CHARS = 64 * 1024
MAX_SESSIONS = 32
DEFAULT_GOAL_MAX_STEPS = 100
DEFAULT_GOAL_TIMEOUT_SECONDS = 7200
MAX_GOAL_MAX_STEPS = 1000
MAX_GOAL_TIMEOUT_SECONDS = 86400
GOAL_STATUSES = ("running", "waiting_approval", "blocked", "completed", "failed", "cancelled")
DEFAULT_CLIENT_ID = "default"
_STDOUT_LOCK = threading.Lock()
_REQUEST_THREADS: set[threading.Thread] = set()
_REQUEST_THREADS_LOCK = threading.Lock()


def log(message: str) -> None:
    print(f"[os-control] {message}", file=sys.stderr, flush=True)


def send_json(value: dict[str, Any]) -> None:
    # MCP stdio uses one JSON-RPC message per line.
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _STDOUT_LOCK:
        sys.stdout.write(payload)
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
        r"\b(sudo|su)\b",
        r"\b(dd|mkfs|fdisk|parted|mount|umount)\b",
        r"\b(kill|pkill|killall|taskkill)\b",
        r"\b(systemctl|service)\s+(stop|disable|mask|restart|kill)\b",
        r"\b(shutdown|reboot|poweroff|halt)\b",
        r"\b(curl|wget)\b[^\n]*\|\s*(ba)?sh\b",
        r"\b(python|python3|node|perl|ruby)\s+(-c|--eval)\b",
        r"\b(git\s+clean|docker\s+system\s+prune)\b",
        r"\b(del|erase|rmdir)\b[^\n]*/s",
        r"\b(format|diskpart)\b",
        r"\b(stop-computer|restart-computer|remove-item)\b",
        r"\b(reg\s+(add|delete)|set-netfirewallrule|netsh\s+advfirewall)\b",
        r"\b(chmod|chown)\s+(-[^\n]*)?777\b",
        r"(^|[;&|])\s*(>|>>|2>|2>>|tee)\s*/(?:etc|boot|dev|sys|proc)\b",
    )
    lowered = command.lower()
    return any(re.search(pattern, lowered) for pattern in patterns)


def system_info() -> dict[str, Any]:
    shells = {
        shell_id: shutil.which(command) is not None or Path(command).exists()
        for shell_id, command in {
            "bash": "bash",
            "sh": "sh",
            "zsh": "zsh",
            "cmd": "cmd.exe",
            "powershell": "powershell.exe",
            "pwsh": "pwsh",
            "wsl-bash": "wsl.exe",
        }.items()
    }
    return {
        "server_version": SERVER_VERSION,
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "hostname": platform.node(),
        "cwd": str(Path.cwd()),
        "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "shells": shells,
        "session_count": len(MANAGER.sessions) if "MANAGER" in globals() else 0,
        "session_limit": MAX_SESSIONS,
    }


def process_list(limit: int) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 200))
    if os.name == "nt":
        completed = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        rows: list[dict[str, Any]] = []
        for line in completed.stdout.splitlines()[:limit]:
            fields = [item.strip().strip('"') for item in line.split(",")]
            if len(fields) >= 2:
                rows.append({"name": fields[0], "pid": fields[1], "memory": fields[4] if len(fields) > 4 else ""})
        return rows
    completed = subprocess.run(
        ["ps", "-eo", "pid=,ppid=,stat=,comm=", "--sort=pid"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    rows = []
    for line in completed.stdout.splitlines()[:limit]:
        fields = line.split(None, 3)
        if len(fields) == 4:
            rows.append({"pid": int(fields[0]), "ppid": int(fields[1]), "state": fields[2], "name": fields[3]})
    return rows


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
            if hasattr(self.process, "flush"):
                self.process.flush()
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


class Goal:
    """Persistent execution state for an autonomous multi-step task.

    The MCP stores and validates the goal state; the model/client remains the
    decision-maker that chooses the next terminal action.
    """

    def __init__(
        self,
        objective: str,
        acceptance_criteria: list[str],
        autonomy: str,
        session_id: str | None,
        client_id: str,
        max_steps: int,
        timeout_seconds: int,
    ) -> None:
        self.id = f"goal_{uuid.uuid4().hex[:16]}"
        self.objective = objective
        self.acceptance_criteria = acceptance_criteria
        self.autonomy = autonomy
        self.session_id = session_id
        self.client_id = client_id
        self.max_steps = max_steps
        self.timeout_seconds = timeout_seconds
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.status = "running"
        self.current_step = 0
        self.completed_criteria: list[int] = []
        self.last_action = ""
        self.last_result = ""
        self.next_action = ""
        self.evidence: list[str] = []
        self.history: deque[dict[str, Any]] = deque(maxlen=100)
        self.lock = threading.RLock()

    def _deadline(self) -> float:
        return self.created_at + self.timeout_seconds

    def _check_limits(self) -> None:
        if self.status != "running":
            raise ValueError(f"Objetivo {self.id} não está ativo: {self.status}")
        if time.time() >= self._deadline():
            self.status = "blocked"
            self.last_result = "Limite de tempo do objetivo atingido"
            raise ValueError(f"Objetivo {self.id} bloqueado por timeout")
        if self.current_step >= self.max_steps:
            self.status = "blocked"
            self.last_result = "Limite de passos do objetivo atingido"
            raise ValueError(f"Objetivo {self.id} bloqueado por limite de passos")

    def consume_action(self, action: str) -> None:
        with self.lock:
            self._check_limits()
            self.current_step += 1
            self.last_action = action
            self.updated_at = time.time()

    def update(
        self,
        status: str | None,
        action: str | None,
        result: str | None,
        next_action: str | None,
        evidence: list[str] | None,
        completed_criteria: list[int] | None,
    ) -> None:
        with self.lock:
            if status is not None and status not in GOAL_STATUSES:
                raise ValueError(f"Status inválido: {status}")
            if status == "completed":
                criteria = set(completed_criteria or self.completed_criteria)
                required = set(range(len(self.acceptance_criteria)))
                if not required.issubset(criteria):
                    raise ValueError("Não é possível concluir sem comprovar todos os critérios")
            if completed_criteria is not None:
                invalid = [item for item in completed_criteria if item < 0 or item >= len(self.acceptance_criteria)]
                if invalid:
                    raise ValueError(f"Critérios inválidos: {invalid}")
                self.completed_criteria = sorted(set(completed_criteria))
            if status is not None:
                self.status = status
            if action is not None:
                self.last_action = action
            if result is not None:
                self.last_result = result
            if next_action is not None:
                self.next_action = next_action
            if evidence:
                self.evidence.extend(evidence)
                self.evidence = self.evidence[-100:]
            self.updated_at = time.time()
            self.history.append({
                "at": self.updated_at,
                "status": self.status,
                "step": self.current_step,
                "action": self.last_action,
                "result": self.last_result,
            })

    def cancel(self) -> None:
        with self.lock:
            if self.status in ("completed", "failed", "cancelled"):
                return
            self.status = "cancelled"
            self.last_result = "Cancelado pelo usuário"
            self.updated_at = time.time()

    def status_payload(self) -> dict[str, Any]:
        with self.lock:
            return {
                "goal_id": self.id,
                "objective": self.objective,
                "acceptance_criteria": self.acceptance_criteria,
                "completed_criteria": self.completed_criteria,
                "autonomy": self.autonomy,
                "session_id": self.session_id,
                "client_id": self.client_id,
                "status": self.status,
                "current_step": self.current_step,
                "max_steps": self.max_steps,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "deadline_at": self._deadline(),
                "last_action": self.last_action,
                "last_result": self.last_result,
                "next_action": self.next_action,
                "evidence": self.evidence[-20:],
                "history": list(self.history)[-20:],
            }


class GoalManager:
    def __init__(self) -> None:
        self.goals: dict[str, Goal] = {}
        self.lock = threading.RLock()

    def start(
        self,
        objective: str,
        acceptance_criteria: list[str],
        autonomy: str,
        session_id: str | None,
        client_id: str,
        max_steps: int,
        timeout_seconds: int,
    ) -> Goal:
        if not objective.strip():
            raise ValueError("objective não pode ser vazio")
        if not acceptance_criteria:
            raise ValueError("Informe pelo menos um acceptance_criteria")
        if len(acceptance_criteria) > 50:
            raise ValueError("acceptance_criteria aceita no máximo 50 itens")
        if autonomy not in ("autonomous", "supervised"):
            raise ValueError(f"Autonomia inválida: {autonomy}")
        if not 1 <= max_steps <= MAX_GOAL_MAX_STEPS:
            raise ValueError(f"max_steps deve estar entre 1 e {MAX_GOAL_MAX_STEPS}")
        if not 60 <= timeout_seconds <= MAX_GOAL_TIMEOUT_SECONDS:
            raise ValueError(f"timeout_seconds deve estar entre 60 e {MAX_GOAL_TIMEOUT_SECONDS}")
        goal = Goal(objective, acceptance_criteria, autonomy, session_id, client_id, max_steps, timeout_seconds)
        with self.lock:
            self.goals[goal.id] = goal
        return goal

    def get(self, goal_id: str, client_id: str | None = None) -> Goal:
        with self.lock:
            if goal_id not in self.goals:
                raise ValueError(f"Objetivo não encontrado: {goal_id}")
            goal = self.goals[goal_id]
            if client_id and goal.client_id != client_id:
                raise ValueError(f"Objetivo {goal_id} não pertence ao client_id informado")
            return goal

    def list(self, client_id: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            return [
                goal.status_payload()
                for goal in self.goals.values()
                if not client_id or goal.client_id == client_id
            ]


GOALS = GoalManager()


class Session:
    def __init__(self, name: str, shell: str, cwd: str | None, cols: int, rows: int, client_id: str) -> None:
        self.id = f"sess_{uuid.uuid4().hex[:16]}"
        self.name = name
        self.shell = shell
        self.client_id = client_id
        self.cwd = cwd or str(Path.cwd())
        self.created_at = time.time()
        self.backend: Backend = PosixPtyBackend() if os.name != "nt" else WindowsConPtyBackend()
        self.buffer: deque[OutputChunk] = deque()
        self.buffer_bytes = 0
        self.seq = 0
        self.lock = threading.RLock()
        self.io_lock = threading.RLock()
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
                    text = data.decode("utf-8", "replace")
                    chunk = OutputChunk(self.seq, time.time(), text)
                    self.buffer.append(chunk)
                    self.buffer_bytes += len(text.encode("utf-8"))
                    while self.buffer and (
                        self.buffer_bytes > MAX_BUFFER_BYTES or len(self.buffer) > MAX_BUFFER_CHUNKS
                    ):
                        removed = self.buffer.popleft()
                        self.buffer_bytes -= len(removed.data.encode("utf-8"))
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
            "client_id": self.client_id,
            "cwd": self.cwd,
            "pid": self.backend.pid,
            "alive": self.alive(),
            "exit_code": self.backend.poll(),
            "output_seq": self.seq,
        }

    def read_output(self, since_seq: int, since_offset: int, wait_ms: int, max_bytes: int) -> dict[str, Any]:
        wait_ms = max(0, min(wait_ms, MAX_WAIT_MS))
        max_bytes = max(256, min(max_bytes, MAX_READ_BYTES))
        since_offset = max(0, since_offset)
        deadline = time.monotonic() + wait_ms / 1000
        with self.changed:
            while self.seq <= since_seq and since_offset == 0 and self.alive() and time.monotonic() < deadline:
                self.changed.wait(timeout=max(0.01, deadline - time.monotonic()))
            chunks = [
                chunk for chunk in self.buffer
                if chunk.seq > since_seq or (chunk.seq == since_seq and since_offset > 0)
            ]
            dropped_before_seq = self.buffer[0].seq if self.buffer else None
            lost = bool(self.buffer and since_seq < self.buffer[0].seq - 1)
            parts: list[str] = []
            remaining = max_bytes
            next_seq = since_seq
            next_offset = since_offset
            consumed_chunks = 0
            has_more = False

            for index, chunk in enumerate(chunks):
                offset = since_offset if chunk.seq == since_seq else 0
                encoded = chunk.data.encode("utf-8")
                if offset >= len(encoded):
                    next_seq = chunk.seq
                    next_offset = 0
                    continue
                fragment = encoded[offset:]
                if len(fragment) <= remaining:
                    parts.append(fragment.decode("utf-8", "replace"))
                    remaining -= len(fragment)
                    next_seq = chunk.seq
                    next_offset = 0
                    consumed_chunks += 1
                    continue

                # Return a prefix and a cursor inside this chunk so large
                # output can be paged without dropping the middle of a command.
                prefix = fragment[:remaining].decode("utf-8", "ignore")
                consumed = len(prefix.encode("utf-8"))
                if consumed:
                    parts.append(prefix)
                    next_seq = chunk.seq
                    next_offset = offset + consumed
                    consumed_chunks += 1
                has_more = True
                break

            if chunks and next_seq < chunks[-1].seq:
                has_more = True
            output = "".join(parts)
            truncated = lost or has_more
            return {
                "session_id": self.id,
                "output": output,
                "chunks": consumed_chunks,
                "next_seq": next_seq,
                "next_offset": next_offset,
                "available_until_seq": self.seq,
                "oldest_seq": self.buffer[0].seq if self.buffer else self.seq,
                "dropped_before_seq": dropped_before_seq if lost else None,
                "has_more": has_more,
                "output_bytes": len(output.encode("utf-8")),
                "truncated": truncated,
                "alive": self.alive(),
                "exit_code": self.backend.poll(),
            }

    def send(self, text: str, press_enter: bool) -> None:
        # ConPTY receives Enter as a carriage return. Sending CRLF can leave
        # PSReadLine/CMD with an echoed but unsubmitted line on some Windows
        # builds. Pipe fallback still uses the conventional CRLF sequence.
        if os.name == "nt" and isinstance(self.backend, WindowsConPtyBackend) and self.backend.process is not None:
            suffix = "\r"
        else:
            suffix = "\r\n" if os.name == "nt" else "\n"
        payload = text + (suffix if press_enter else "")
        with self.io_lock:
            self.backend.write(payload.encode("utf-8"))

    def close(self) -> None:
        with self.io_lock:
            self.backend.close()
        with self.changed:
            self.closed = True
            self.changed.notify_all()


class SessionManager:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.lock = threading.RLock()

    def create(self, name: str, shell: str, cwd: str | None, cols: int, rows: int, client_id: str) -> Session:
        with self.lock:
            if len(self.sessions) >= MAX_SESSIONS:
                raise ValueError(f"Limite de {MAX_SESSIONS} sessões ativas atingido")
        if cwd:
            resolved_cwd = Path(cwd).expanduser()
            if not resolved_cwd.is_dir():
                raise ValueError(f"Diretório de trabalho não encontrado: {cwd}")
            cwd = str(resolved_cwd.resolve())
        session = Session(name, shell, cwd, cols, rows, client_id)
        session.start()
        with self.lock:
            self.sessions[session.id] = session
        return session

    def get(self, session_id: str, client_id: str | None = None) -> Session:
        with self.lock:
            if session_id not in self.sessions:
                raise ValueError(f"Sessão não encontrada: {session_id}")
            session = self.sessions[session_id]
            if client_id and session.client_id != client_id:
                raise ValueError(f"Sessão {session_id} não pertence ao client_id informado")
            return session

    def delete(self, session_id: str, client_id: str | None = None) -> dict[str, Any]:
        session = self.get(session_id, client_id)
        session.close()
        with self.lock:
            self.sessions.pop(session_id, None)
        return {"ok": True, "session_id": session_id}

    def list(self, client_id: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            return [
                session.status()
                for session in self.sessions.values()
                if not client_id or session.client_id == client_id
            ]

    def ids(self) -> list[str]:
        with self.lock:
            return list(self.sessions)


MANAGER = SessionManager()


TOOLS = [
    {
        "name": "os_list_sessions",
        "description": "Lista sessões persistentes de Bash, CMD, PowerShell ou WSL. Use client_id para filtrar o contexto de um chat.",
        "inputSchema": {
            "type": "object",
            "properties": {"client_id": {"type": "string", "minLength": 1}},
            "additionalProperties": False,
        },
    },
    {
        "name": "os_goal_start",
        "description": "Inicia um objetivo de trabalho persistente. No modo autonomous, continue executando, lendo, verificando e corrigindo até concluir os critérios ou atingir um limite.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "objective": {"type": "string", "minLength": 1},
                "acceptance_criteria": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 50},
                "autonomy": {"type": "string", "enum": ["autonomous", "supervised"], "default": "autonomous"},
                "session_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
                "max_steps": {"type": "integer", "minimum": 1, "maximum": MAX_GOAL_MAX_STEPS, "default": DEFAULT_GOAL_MAX_STEPS},
                "timeout_seconds": {"type": "integer", "minimum": 60, "maximum": MAX_GOAL_TIMEOUT_SECONDS, "default": DEFAULT_GOAL_TIMEOUT_SECONDS},
            },
            "required": ["objective", "acceptance_criteria"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_goal_list",
        "description": "Lista objetivos ativos e concluídos deste servidor MCP. Use client_id para filtrar o contexto de um chat.",
        "inputSchema": {
            "type": "object",
            "properties": {"client_id": {"type": "string", "minLength": 1}},
            "additionalProperties": False,
        },
    },
    {
        "name": "os_goal_status",
        "description": "Retorna o estado, progresso, evidências, limites e próxima ação de um objetivo.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
            },
            "required": ["goal_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_goal_update",
        "description": "Registra o resultado de uma etapa. Só marque completed quando todos os critérios tiverem evidência.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
                "status": {"type": "string", "enum": list(GOAL_STATUSES)},
                "action": {"type": "string"},
                "result": {"type": "string"},
                "next_action": {"type": "string"},
                "evidence": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                "completed_criteria": {"type": "array", "items": {"type": "integer", "minimum": 0}, "maxItems": 50},
            },
            "required": ["goal_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_goal_cancel",
        "description": "Cancela um objetivo autônomo em execução.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
            },
            "required": ["goal_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_create_session",
        "description": "Cria um terminal persistente. O processo continua vivo entre chamadas.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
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
        "description": "Envia texto imediatamente para o terminal selecionado, como digitação real. Use goal_id durante um objetivo autonomous para continuar sem pedir confirmação a cada comando.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
                "text": {"type": "string"},
                "press_enter": {"type": "boolean", "default": True},
                "goal_id": {"type": "string", "description": "Objetivo ativo que autoriza a ação autônoma."},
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
                "client_id": {"type": "string", "minLength": 1},
                "since_seq": {"type": "integer", "minimum": 0, "default": 0},
                "since_offset": {"type": "integer", "minimum": 0, "default": 0},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_MS, "default": DEFAULT_WAIT_MS},
                "max_bytes": {"type": "integer", "minimum": 256, "maximum": MAX_READ_BYTES, "default": DEFAULT_READ_BYTES},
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
            "properties": {
                "session_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_interrupt",
        "description": "Envia Ctrl-C para interromper o processo em primeiro plano.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
            },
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
                "client_id": {"type": "string", "minLength": 1},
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
                "client_id": {"type": "string", "minLength": 1},
                "confirm": {"type": "string", "enum": [CONFIRM]},
            },
            "required": ["session_id", "confirm"],
            "additionalProperties": False,
        },
    },
    {
        "name": "os_system_info",
        "description": "Retorna informações não sensíveis do sistema, shells disponíveis e limites do servidor.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "os_process_list",
        "description": "Lista processos locais sem argumentos de linha de comando, evitando expor segredos acidentalmente.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "os_process_signal",
        "description": "Encerra ou interrompe um processo local. Sempre exige confirmação explícita.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "minimum": 2},
                "signal": {"type": "string", "enum": ["interrupt", "terminate", "kill"], "default": "terminate"},
                "confirm": {"type": "string", "enum": [CONFIRM]},
            },
            "required": ["pid", "confirm"],
            "additionalProperties": False,
        },
    },
]


READ_ONLY_TOOLS = {
    "os_list_sessions",
    "os_goal_list",
    "os_goal_status",
    "os_read_output",
    "os_session_status",
    "os_system_info",
    "os_process_list",
}
DESTRUCTIVE_TOOLS = {"os_send_input", "os_interrupt", "os_close_session", "os_process_signal"}
IDEMPOTENT_TOOLS = {"os_read_output", "os_session_status", "os_system_info", "os_process_list", "os_resize_session"}

for _tool in TOOLS:
    _name = _tool["name"]
    _tool["annotations"] = {
        "readOnlyHint": _name in READ_ONLY_TOOLS,
        "destructiveHint": _name in DESTRUCTIVE_TOOLS,
        "idempotentHint": _name in IDEMPOTENT_TOOLS,
        "openWorldHint": _name in DESTRUCTIVE_TOOLS,
    }


def _scope_client_id(args: dict[str, Any], context_client_id: str | None) -> str | None:
    """Resolve an optional chat scope from tool arguments or MCP request metadata."""
    value = args.get("client_id") or context_client_id
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _effective_client_id(args: dict[str, Any], context_client_id: str | None) -> str:
    return _scope_client_id(args, context_client_id) or DEFAULT_CLIENT_ID


def call_tool(
    name: str,
    args: dict[str, Any],
    context_client_id: str | None = None,
) -> dict[str, Any]:
    scope_client_id = _scope_client_id(args, context_client_id)
    if name == "os_list_sessions":
        return {"sessions": MANAGER.list(scope_client_id)}
    if name == "os_system_info":
        return system_info()
    if name == "os_process_list":
        return {"processes": process_list(int(args.get("limit", 50)))}
    if name == "os_process_signal":
        if args.get("confirm") != CONFIRM:
            raise ValueError(f"Encerramento de processo bloqueado. Para confirmar, use confirm exatamente: {CONFIRM}")
        pid = int(args["pid"])
        if pid <= 1 or pid == os.getpid():
            raise ValueError("PID protegido")
        if os.name == "nt":
            force = "/F" if args.get("signal", "terminate") == "kill" else ""
            command = ["taskkill", "/PID", str(pid), "/T"]
            if force:
                command.append(force)
            completed = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
            if completed.returncode:
                raise RuntimeError(completed.stderr.strip() or completed.stdout.strip() or "taskkill falhou")
        else:
            signal_name = str(args.get("signal", "terminate"))
            signal_map = {"interrupt": signal.SIGINT, "terminate": signal.SIGTERM, "kill": signal.SIGKILL}
            os.kill(pid, signal_map[signal_name])
        return {"ok": True, "pid": pid, "signal": args.get("signal", "terminate")}
    if name == "os_goal_start":
        session_id = args.get("session_id")
        if session_id:
            MANAGER.get(session_id, scope_client_id)
        goal = GOALS.start(
            objective=str(args["objective"]),
            acceptance_criteria=[str(item) for item in args["acceptance_criteria"]],
            autonomy=str(args.get("autonomy", "autonomous")),
            session_id=session_id,
            client_id=_effective_client_id(args, context_client_id),
            max_steps=int(args.get("max_steps", DEFAULT_GOAL_MAX_STEPS)),
            timeout_seconds=int(args.get("timeout_seconds", DEFAULT_GOAL_TIMEOUT_SECONDS)),
        )
        return goal.status_payload()
    if name == "os_goal_list":
        return {"goals": GOALS.list(scope_client_id)}
    if name == "os_goal_status":
        return GOALS.get(str(args["goal_id"]), scope_client_id).status_payload()
    if name == "os_goal_update":
        goal = GOALS.get(str(args["goal_id"]), scope_client_id)
        goal.update(
            status=args.get("status"),
            action=args.get("action"),
            result=args.get("result"),
            next_action=args.get("next_action"),
            evidence=[str(item) for item in args.get("evidence", [])],
            completed_criteria=[int(item) for item in args["completed_criteria"]] if "completed_criteria" in args else None,
        )
        return goal.status_payload()
    if name == "os_goal_cancel":
        goal = GOALS.get(str(args["goal_id"]), scope_client_id)
        goal.cancel()
        return goal.status_payload()
    if name == "os_create_session":
        session = MANAGER.create(
            name=args["name"],
            shell=args["shell"],
            cwd=args.get("cwd"),
            cols=int(args.get("cols", 120)),
            rows=int(args.get("rows", 32)),
            client_id=_effective_client_id(args, context_client_id),
        )
        return session.status()
    if name == "os_send_input":
        session = MANAGER.get(args["session_id"], scope_client_id)
        text = str(args["text"])
        if not text:
            raise ValueError("text não pode ser vazio")
        if len(text) > MAX_INPUT_CHARS:
            raise ValueError(f"text excede o limite de {MAX_INPUT_CHARS} caracteres")
        if "\x00" in text:
            raise ValueError("text não pode conter NUL")
        goal = GOALS.get(str(args["goal_id"]), scope_client_id) if args.get("goal_id") else None
        if goal:
            if goal.session_id and goal.session_id != session.id:
                raise ValueError("A sessão não pertence ao objetivo informado")
            goal.consume_action(f"os_send_input:{session.id}")
        autonomous = goal is not None and goal.autonomy == "autonomous"
        if dangerous_command(text) and args.get("confirm") != CONFIRM and not autonomous:
            raise ValueError(f"Comando sensível bloqueado. Para confirmar, use confirm exatamente: {CONFIRM}")
        session.send(text, bool(args.get("press_enter", True)))
        return {
            "ok": True,
            "session_id": session.id,
            "goal_id": goal.id if goal else None,
            "sent_chars": len(text),
            "output_seq": session.seq,
            "autonomous": autonomous,
        }
    if name == "os_read_output":
        return MANAGER.get(args["session_id"], scope_client_id).read_output(
            since_seq=int(args.get("since_seq", 0)),
            since_offset=int(args.get("since_offset", 0)),
            wait_ms=int(args.get("wait_ms", DEFAULT_WAIT_MS)),
            max_bytes=int(args.get("max_bytes", DEFAULT_READ_BYTES)),
        )
    if name == "os_session_status":
        return MANAGER.get(args["session_id"], scope_client_id).status()
    if name == "os_interrupt":
        session = MANAGER.get(args["session_id"], scope_client_id)
        with session.io_lock:
            session.backend.interrupt()
        return {"ok": True, "session_id": session.id}
    if name == "os_resize_session":
        session = MANAGER.get(args["session_id"], scope_client_id)
        with session.io_lock:
            session.backend.resize(int(args["cols"]), int(args["rows"]))
        return {"ok": True, "session_id": session.id, "cols": int(args["cols"]), "rows": int(args["rows"])}
    if name == "os_close_session":
        if args.get("confirm") != CONFIRM:
            raise ValueError(f"Encerramento bloqueado. Para confirmar, use confirm exatamente: {CONFIRM}")
        return MANAGER.delete(args["session_id"], scope_client_id)
    raise ValueError(f"Ferramenta desconhecida: {name}")


def _request_client_id(params: dict[str, Any]) -> str | None:
    """Read an optional stable chat scope from MCP request metadata."""
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    for key in ("os_control_client_id", "client_id", "chat_id", "conversation_id"):
        value = meta.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def _handle_request(request: dict[str, Any]) -> None:
    """Handle one JSON-RPC request without blocking other chat requests."""
    try:
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params", {})
        if not isinstance(params, dict):
            params = {}
        context_client_id = _request_client_id(params)
        if method == "initialize":
            send_json({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "os-control-mcp", "version": SERVER_VERSION},
                },
            })
        elif method == "tools/list":
            send_json({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            try:
                result = call_tool(
                    params.get("name", ""),
                    params.get("arguments", {}),
                    context_client_id,
                )
                send_json({"jsonrpc": "2.0", "id": request_id, "result": {
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                    "structuredContent": result,
                }})
            except Exception as exc:
                send_json({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps({"error": str(exc)}, ensure_ascii=False)}],
                        "structuredContent": {"error": str(exc)},
                    },
                })
        elif method in ("notifications/initialized", "notifications/cancelled"):
            return
        elif request_id is not None:
            send_json({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Método não suportado: {method}"}})
    finally:
        with _REQUEST_THREADS_LOCK:
            _REQUEST_THREADS.discard(threading.current_thread())


def _dispatch_request(request: dict[str, Any]) -> None:
    """Start a request worker; long-polling output reads no longer block other chats."""
    worker = threading.Thread(
        target=_handle_request,
        args=(request,),
        name=f"os-control-rpc-{request.get('id', 'notification')}",
        daemon=True,
    )
    with _REQUEST_THREADS_LOCK:
        _REQUEST_THREADS.add(worker)
    worker.start()


def main() -> None:
    while True:
        try:
            request = read_json()
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            send_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"JSON inválido: {exc}"}})
            continue
        if request is None:
            for session_id in MANAGER.ids():
                try:
                    MANAGER.delete(session_id)
                except Exception:
                    pass
            with _REQUEST_THREADS_LOCK:
                workers = list(_REQUEST_THREADS)
            for worker in workers:
                worker.join(timeout=2)
            return
        _dispatch_request(request)


if __name__ == "__main__":
    main()
