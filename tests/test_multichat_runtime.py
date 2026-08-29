from __future__ import annotations

import json
import queue
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server" / "os_control_mcp.py"
CONFIRM = "I understand this command changes the system"


class McpProcess:
    def __init__(self) -> None:
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER)],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.messages: queue.Queue[dict] = queue.Queue()
        self.pending: dict[int, dict] = {}
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.next_id = 1

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            if line.strip():
                self.messages.put(json.loads(line))

    def call(self, method: str, params: dict | None = None) -> int:
        request_id = self.next_id
        self.next_id += 1
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        }) + "\n")
        self.process.stdin.flush()
        return request_id

    def tool(self, name: str, arguments: dict | None = None) -> int:
        return self.call("tools/call", {"name": name, "arguments": arguments or {}})

    def response(self, request_id: int, timeout: float = 6.0) -> dict:
        deadline = time.monotonic() + timeout
        if request_id in self.pending:
            return self.pending.pop(request_id)
        while time.monotonic() < deadline:
            try:
                message = self.messages.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if message.get("id") == request_id:
                return message
            if "id" in message:
                self.pending[int(message["id"])] = message
        raise AssertionError(f"timeout waiting for JSON-RPC response {request_id}")

    def result(self, request_id: int, timeout: float = 6.0) -> dict:
        response = self.response(request_id, timeout)
        result = response.get("result", {})
        if result.get("isError"):
            raise AssertionError(result.get("structuredContent", result))
        return result.get("structuredContent", {})

    def close(self) -> None:
        if self.process.stdin:
            self.process.stdin.close()
        self.process.wait(timeout=5)
        if self.process.stdout:
            self.process.stdout.close()
        if self.process.stderr:
            self.process.stderr.close()


class MultiChatRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        if sys.platform == "win32":
            self.skipTest("runtime QA is executed in the POSIX WSL deploy environment")
        self.mcp = McpProcess()
        initialized = self.mcp.call("initialize", {"protocolVersion": "2024-11-05"})
        self.assertEqual(
            self.mcp.response(initialized)["result"]["serverInfo"]["version"],
            "0.4.0",
        )

    def tearDown(self) -> None:
        self.mcp.close()


    def test_system_diagnostics_and_tool_annotations(self) -> None:
        tools = self.mcp.response(self.mcp.call("tools/list"))["result"]
        by_name = {item["name"]: item for item in tools["tools"]}
        for name in ("os_system_info", "os_process_list", "os_process_signal"):
            self.assertIn(name, by_name)
            self.assertIn("annotations", by_name[name])
        self.assertTrue(by_name["os_system_info"]["annotations"]["readOnlyHint"])
        self.assertTrue(by_name["os_process_signal"]["annotations"]["destructiveHint"])

        info = self.mcp.result(self.mcp.tool("os_system_info"))
        self.assertEqual(info["server_version"], "0.4.0")
        self.assertIn("shells", info)

        processes = self.mcp.result(self.mcp.tool("os_process_list", {"limit": 5}))
        self.assertLessEqual(len(processes["processes"]), 5)
        self.assertTrue(all("name" in item and "pid" in item for item in processes["processes"]))

    def test_sensitive_input_and_process_actions_need_confirmation(self) -> None:
        created = self.mcp.result(self.mcp.tool("os_create_session", {
            "name": "validation", "shell": "bash", "client_id": "validation",
        }))
        session_id = created["session_id"]
        blocked = self.mcp.tool("os_send_input", {
            "session_id": session_id,
            "client_id": "validation",
            "text": "sudo true",
        })
        result = self.mcp.response(blocked)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("Comando sensível bloqueado", result["structuredContent"]["error"])

        signal_call = self.mcp.tool("os_process_signal", {"pid": 1})
        signal_result = self.mcp.response(signal_call)["result"]
        self.assertTrue(signal_result["isError"])
        self.assertIn("Encerramento de processo bloqueado", signal_result["structuredContent"]["error"])

        self.mcp.result(self.mcp.tool("os_close_session", {
            "session_id": session_id, "client_id": "validation", "confirm": CONFIRM,
        }))

    def test_two_chat_scopes_and_concurrent_long_read(self) -> None:
        tools = self.mcp.call("tools/list")
        tool_names = {
            item["name"]
            for item in self.mcp.response(tools)["result"]["tools"]
        }
        self.assertIn("os_list_sessions", tool_names)

        first_id = self.mcp.result(self.mcp.tool("os_create_session", {
            "name": "chat-a", "shell": "bash", "client_id": "chat-a",
        }))
        second_id = self.mcp.result(self.mcp.tool("os_create_session", {
            "name": "chat-b", "shell": "bash", "client_id": "chat-b",
        }))
        self.assertNotEqual(first_id["session_id"], second_id["session_id"])
        self.assertEqual(first_id["client_id"], "chat-a")
        self.assertEqual(second_id["client_id"], "chat-b")

        only_a = self.mcp.result(self.mcp.tool("os_list_sessions", {"client_id": "chat-a"}))
        self.assertEqual([item["client_id"] for item in only_a["sessions"]], ["chat-a"])

        sent = self.mcp.tool("os_send_input", {
            "session_id": first_id["session_id"],
            "client_id": "chat-a",
            "text": "printf 'CHAT_A_OK\\n'",
        })
        self.mcp.result(sent)
        output = self.mcp.result(self.mcp.tool("os_read_output", {
            "session_id": first_id["session_id"],
            "client_id": "chat-a",
            "wait_ms": 1000,
        }))
        self.assertIn("CHAT_A_OK", output["output"])

        status_a = self.mcp.result(self.mcp.tool("os_session_status", {
            "session_id": first_id["session_id"], "client_id": "chat-a",
        }))
        waiting_read = self.mcp.tool("os_read_output", {
            "session_id": first_id["session_id"],
            "client_id": "chat-a",
            "since_seq": status_a["output_seq"],
            "wait_ms": 3000,
        })
        started = time.monotonic()
        status_b = self.mcp.tool("os_session_status", {
            "session_id": second_id["session_id"], "client_id": "chat-b",
        })
        self.mcp.result(status_b, timeout=1.5)
        self.assertLess(time.monotonic() - started, 1.5)
        self.mcp.result(waiting_read, timeout=4)

        goal = self.mcp.result(self.mcp.tool("os_goal_start", {
            "objective": "validar isolamento", "acceptance_criteria": ["sessao A existe"],
            "session_id": first_id["session_id"], "client_id": "chat-a",
        }))
        self.assertEqual(goal["client_id"], "chat-a")
        only_b_goals = self.mcp.result(self.mcp.tool("os_goal_list", {"client_id": "chat-b"}))
        self.assertEqual(only_b_goals["goals"], [])

        self.mcp.result(self.mcp.tool("os_close_session", {
            "session_id": first_id["session_id"], "client_id": "chat-a", "confirm": CONFIRM,
        }))
        self.mcp.result(self.mcp.tool("os_close_session", {
            "session_id": second_id["session_id"], "client_id": "chat-b", "confirm": CONFIRM,
        }))


if __name__ == "__main__":
    unittest.main()
