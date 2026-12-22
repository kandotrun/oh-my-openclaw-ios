import importlib.util
import io
from pathlib import Path
import struct
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("gateway_fixture", Path(__file__).with_name("gateway-fixture.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class FixtureConcurrencyTests(unittest.TestCase):
    def client(self):
        client = fixture.Client.__new__(fixture.Client)
        client.lock = threading.RLock()
        client.seq = 0
        client.admitted = True
        client.stopped = set()
        client.finished = set()
        client.server = SimpleNamespace(messages={"session": []})
        return client

    def test_bad_title_does_not_create_a_session(self):
        client = self.client()
        client.server.sessions = {}
        frames = []
        client.send = frames.append
        for title in (None, 5, [], {}):
            with self.subTest(title=title):
                client.dispatch({"type": "req", "id": "bad", "method": "sessions.create",
                                 "params": {"titleSource": title}})
                self.assertEqual(frames.pop()["error"]["code"], "INVALID_REQUEST")
                self.assertEqual(client.server.sessions, {})
        client.dispatch({"type": "req", "id": "new", "method": "sessions.create"})
        self.assertEqual(frames.pop()["payload"]["session"]["displayName"], "New chat")
        self.assertEqual(len(client.server.sessions), 1)

    def test_chat_send_rejects_invalid_params_before_acknowledging(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        frames = []
        client.send = frames.append
        invalid_cases = [
            {"idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": "missing", "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": None, "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": [], "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": {}, "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": "session", "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": "", "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": 5, "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": [], "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": "run-1"},
            {"sessionKey": "session", "idempotencyKey": "run-1", "message": None},
            {"sessionKey": "session", "idempotencyKey": "run-1", "message": 5},
            {"sessionKey": "session", "idempotencyKey": "run-1", "message": []},
        ]
        with patch.object(fixture.threading, "Thread") as thread_cls:
            for params in invalid_cases:
                with self.subTest(params=params):
                    frames.clear()
                    client.dispatch({"type": "req", "id": "bad-send", "method": "chat.send", "params": params})
                    self.assertEqual(len(frames), 1)
                    self.assertFalse(frames[0]["ok"])
                    self.assertEqual(frames[0]["error"]["code"], "INVALID_REQUEST")
                    self.assertEqual(client.server.messages, {"session": []})
                    thread_cls.assert_not_called()

            frames.clear()
            client.dispatch({"type": "req", "id": "good-send", "method": "chat.send",
                             "params": {"sessionKey": "session", "idempotencyKey": "run-1", "message": "hello"}})
            self.assertEqual(len(frames), 1)
            self.assertTrue(frames[0]["ok"])
            self.assertEqual(frames[0]["payload"], {"runId": "run-1", "status": "started"})
            self.assertEqual(len(client.server.messages["session"]), 1)
            self.assertEqual(client.server.messages["session"][0]["content"][0]["text"], "hello")
            thread_cls.assert_called_once()
            thread_cls.return_value.start.assert_called_once()

    def test_chat_send_does_not_persist_message_when_ack_fails(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}

        def broken_send(_frame):
            raise OSError("socket closed")

        client.send = broken_send
        with patch.object(fixture.threading, "Thread") as thread_cls:
            with self.assertRaises(OSError):
                client.dispatch({"type": "req", "id": "send-err", "method": "chat.send",
                                 "params": {"sessionKey": "session", "idempotencyKey": "run-err", "message": "hello"}})
            self.assertEqual(client.server.messages, {"session": []})
            thread_cls.assert_not_called()

    def test_malformed_params_allow_a_followup_request(self):
        client = self.client()
        frames = []
        client.send = frames.append
        for params in (None, [], "invalid", False):
            with self.subTest(params=params):
                frames.clear()
                client.dispatch({"type": "req", "id": "bad", "method": "chat.history", "params": params})
                self.assertEqual(frames[-1]["id"], "bad")
                self.assertEqual(frames[-1]["error"]["code"], "INVALID_REQUEST")
        client.dispatch({"type": "req", "id": "next", "method": "health"})
        self.assertEqual(frames[-1]["id"], "next")
        self.assertTrue(frames[-1]["ok"])

    def test_history_pages_reach_older_records_once_in_timeline_order(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        client.server.messages["session"] = [{"id": i} for i in range(5)]
        frames = []
        client.send = frames.append
        for offset, expected in [(0, [3, 4]), (2, [1, 2]), (4, [0]), (5, [])]:
            client.dispatch({"type": "req", "id": "page", "method": "chat.history",
                             "params": {"sessionKey": "session", "offset": offset, "limit": 2}})
            page = frames.pop()["payload"]
            self.assertEqual([row["id"] for row in page["messages"]], expected)
            self.assertEqual(page["hasMore"], offset < 4)
            self.assertEqual(page["nextOffset"], offset + len(expected))
            self.assertEqual(page["sessionId"], "current")
        self.assertEqual(len(client.server.messages["session"]), 5)

    def test_history_rejects_invalid_page_sizes_and_offsets(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        frames = []
        client.send = frames.append
        for invalid in [{"limit": 0}, {"offset": -1}, {"limit": True}, {"offset": "1"}]:
            client.dispatch({"type": "req", "id": "bad", "method": "chat.history",
                             "params": {"sessionKey": "session", **invalid}})
            self.assertEqual(frames.pop()["error"]["code"], "INVALID_REQUEST")

    def test_session_patch_keeps_identity_and_applies_the_label(self):
        client = self.client()
        row = {"sessionId": "current", "label": "before"}
        client.server.sessions = {"session": row}
        frames = []
        client.send = frames.append
        client.dispatch({"type": "req", "id": "edit", "method": "sessions.patch",
                         "params": {"key": "session", "label": "after", "sessionId": "other"}})

        self.assertEqual(row, {"sessionId": "current", "label": "after"})
        self.assertEqual(frames[0]["payload"]["entry"], row)

    def test_unknown_session_returns_invalid_request_without_crashing(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        frames = []
        client.send = frames.append

        client.dispatch({"type": "req", "id": "missing-patch", "method": "sessions.patch",
                         "params": {"key": "missing", "label": "renamed"}})
        patch_res = frames.pop()
        self.assertFalse(patch_res["ok"])
        self.assertEqual(patch_res["error"]["code"], "INVALID_REQUEST")

        client.dispatch({"type": "req", "id": "missing-history", "method": "chat.history",
                         "params": {"sessionKey": "missing"}})
        history_res = frames.pop()
        self.assertFalse(history_res["ok"])
        self.assertEqual(history_res["error"]["code"], "INVALID_REQUEST")

    def test_unhashable_or_non_string_session_keys_return_invalid_request(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current", "label": "before"}}
        frames = []
        client.send = frames.append
        for bad_key in (None, 5, [], {}):
            with self.subTest(bad_key=bad_key):
                client.dispatch({"type": "req", "id": "bad-patch", "method": "sessions.patch",
                                 "params": {"key": bad_key, "label": "after"}})
                patch_res = frames.pop()
                self.assertFalse(patch_res["ok"])
                self.assertEqual(patch_res["error"]["code"], "INVALID_REQUEST")
                self.assertEqual(client.server.sessions["session"]["label"], "before")

                client.dispatch({"type": "req", "id": "bad-history", "method": "chat.history",
                                 "params": {"sessionKey": bad_key}})
                history_res = frames.pop()
                self.assertFalse(history_res["ok"])
                self.assertEqual(history_res["error"]["code"], "INVALID_REQUEST")

    def test_chat_abort_rejects_invalid_params_without_mutating_state(self):
        client = self.client()
        frames = []
        client.send = frames.append
        invalid_cases = [
            {},
            {"sessionKey": "session"},
            {"runId": "", "sessionKey": "session"},
            {"runId": None, "sessionKey": "session"},
            {"runId": 5, "sessionKey": "session"},
            {"runId": [], "sessionKey": "session"},
            {"runId": {}, "sessionKey": "session"},
            {"runId": "run-1"},
            {"runId": "run-1", "sessionKey": ""},
            {"runId": "run-1", "sessionKey": None},
            {"runId": "run-1", "sessionKey": 5},
            {"runId": "run-1", "sessionKey": []},
        ]
        for params in invalid_cases:
            with self.subTest(params=params):
                frames.clear()
                client.dispatch({"type": "req", "id": "bad-abort", "method": "chat.abort", "params": params})
                self.assertEqual(len(frames), 1)
                self.assertFalse(frames[0]["ok"])
                self.assertEqual(frames[0]["error"]["code"], "INVALID_REQUEST")
                self.assertEqual(client.stopped, set())

    def test_retried_abort_emits_only_one_terminal_event(self):
        client = self.client()
        frames = []
        client.send = frames.append
        for request in ("first", "retry"):
            client.dispatch({"type": "req", "id": request, "method": "chat.abort",
                             "params": {"sessionKey": "session", "runId": "run"}})

        events = [frame["payload"]["state"] for frame in frames if frame["type"] == "event"]
        replies = [(frame["id"], frame["payload"]["aborted"]) for frame in frames if frame["type"] == "res"]
        self.assertEqual(events, ["aborted"])
        self.assertEqual(replies, [("first", True), ("retry", False)])

    def test_abort_during_last_pause_has_no_later_final_or_history(self):
        client = self.client()
        frames = []
        client.send = frames.append
        pauses = 0

        def paused(_):
            nonlocal pauses
            pauses += 1
            if pauses == 4:
                client.dispatch({"type": "req", "id": "stop", "method": "chat.abort", "params": {"runId": "run", "sessionKey": "session"}})

        with patch.object(fixture.time, "sleep", side_effect=paused):
            client.respond({"idempotencyKey": "run", "sessionKey": "session"})
        states = [frame["payload"].get("state") for frame in frames if frame.get("event") == "chat"]
        self.assertIn("aborted", states)
        self.assertNotIn("final", states)
        self.assertEqual(client.server.messages["session"], [])

    def test_sequence_assignment_and_delivery_share_the_same_lock(self):
        client = self.client()
        first_ready = threading.Event()
        second_delivered = threading.Event()
        frames = []

        def send(frame):
            if frame["seq"] == 1:
                first_ready.set()
                second_delivered.wait(timeout=0.2)
            frames.append(frame)
            if frame["seq"] == 2:
                second_delivered.set()

        client.send = send
        first = threading.Thread(target=client.emit, args=("first", {}))
        second = threading.Thread(target=client.emit, args=("second", {}))
        first.start()
        self.assertTrue(first_ready.wait(timeout=2))
        second.start()
        first.join(timeout=2)
        second.join(timeout=2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual([frame["seq"] for frame in frames], [1, 2])

    def _raw_client(self, raw):
        client = self.client()
        client.rfile = io.BytesIO(raw)
        client.wfile = io.BytesIO()
        return client

    def test_receive_handles_pong_and_many_pings_without_recursing(self):
        # 1200 pings would exceed Python's default recursion limit if handled recursively.
        raw = b"\x8a\x02hi" + (b"\x89\x00" * 1200) + b"\x81\x0e{\"type\":\"req\"}"
        client = self._raw_client(raw)
        frame = client.receive()
        self.assertEqual(frame, {"type": "req"})
        # Each ping should produce one 2-byte empty pong frame (0x8a 0x00).
        self.assertEqual(client.wfile.getvalue(), b"\x8a\x00" * 1200)

    def test_receive_rejects_short_reads_invalid_json_and_oversized_control_frames(self):
        for raw in (
            b"\x81",
            b"\x81\x7e\x01",
            b"\x81\x7f\x00\x00\x00",
            b"\x81\x82\xaa\xbb",
            b"\x81\x05ab",
        ):
            with self.subTest(truncated=raw):
                with self.assertRaises(EOFError):
                    self._raw_client(raw).receive()

        oversized_ping = bytes([0x89, 126]) + struct.pack("!H", 126) + (b"x" * 126)
        for raw in (
            b"\x81\x03abc",
            b"\x81\x02[]",
            b"\x81\x02\xff\xfe",
            b"\x83\x02{}",
            oversized_ping,
        ):
            with self.subTest(malformed=raw[:8]):
                with self.assertRaises(ConnectionError):
                    self._raw_client(raw).receive()

    def test_handshake_rejects_missing_key_or_malformed_header_with_400(self):
        for raw in (
            b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
            b"GET / HTTP/1.1\r\nMalformedHeaderLine\r\n\r\n",
        ):
            with self.subTest(raw=raw):
                client = self._raw_client(raw)
                client.handle()
                self.assertTrue(client.wfile.getvalue().startswith(b"HTTP/1.1 400 Bad Request\r\n"))

        empty_client = self._raw_client(b"")
        empty_client.handle()
        self.assertEqual(empty_client.wfile.getvalue(), b"")


if __name__ == "__main__":
    unittest.main()
