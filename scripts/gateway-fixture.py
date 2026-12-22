#!/usr/bin/env python3
"""Synthetic loopback Gateway contract fixture, never a real OpenClaw server.

Only standard library modules are used. The fixture checks client framing and
challenge fields; cryptographic proof verification lives in the Swift tests.
No credentials or request content are logged.
"""
import argparse
import base64
import hashlib
import json
import socketserver
import struct
import threading
import time
import uuid


class Client(socketserver.StreamRequestHandler):
    def handle(self):
        headers = {}
        try:
            request_line = self.rfile.readline()
            if not request_line:
                return
            while True:
                line = self.rfile.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                decoded = line.decode("latin-1")
                if ":" not in decoded:
                    self.wfile.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    self.wfile.flush()
                    return
                key, value = decoded.split(":", 1)
                headers[key.strip().lower()] = value.strip()
            ws_key = headers.get("sec-websocket-key", "")
            if not ws_key:
                self.wfile.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                self.wfile.flush()
                return
            digest = hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
            accept = base64.b64encode(digest).decode()
            self.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + "\r\n\r\n").encode())
            self.wfile.flush()
        except (EOFError, ConnectionError, BrokenPipeError, OSError):
            return
        self.lock = threading.RLock()
        self.seq = 0
        self.timestamp = int(time.time() * 1000)
        self.admitted = False
        self.stopped = set()
        self.finished = set()
        try:
            self.emit("connect.challenge", {"nonce": "fixture-challenge", "ts": self.timestamp}, sequence=False)
            while True:
                frame = self.receive()
                if frame is None:
                    return
                self.dispatch(frame)
        except (EOFError, ConnectionError, BrokenPipeError, OSError):
            return

    def read_exact(self, size):
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = self.rfile.read(remaining)
            if not chunk:
                raise EOFError
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def receive(self):
        while True:
            header = self.read_exact(2)
            opcode, length = header[0] & 15, header[1] & 127
            if length == 126:
                length = struct.unpack("!H", self.read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self.read_exact(8))[0]
            if length > 26_214_400 or (opcode >= 8 and length > 125):
                raise ConnectionError
            masked = header[1] & 128
            mask = self.read_exact(4) if masked else b""
            payload = self.read_exact(length)
            if masked:
                payload = bytes(value ^ mask[i % 4] for i, value in enumerate(payload))
            if opcode == 8:
                return None
            if opcode == 9:
                self.send_bytes(payload, opcode=10)
                continue
            if opcode == 10:
                continue
            if opcode not in (1, 2):
                raise ConnectionError
            try:
                frame = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ConnectionError from error
            if not isinstance(frame, dict):
                raise ConnectionError
            return frame

    def send_bytes(self, payload, opcode=1):
        with self.lock:
            length = len(payload)
            header = bytes([128 | opcode, length]) if length < 126 else bytes([128 | opcode, 126]) + struct.pack("!H", length) if length < 65536 else bytes([128 | opcode, 127]) + struct.pack("!Q", length)
            self.wfile.write(header + payload)
            self.wfile.flush()

    def send(self, value):
        self.send_bytes(json.dumps(value, ensure_ascii=False).encode())

    def emit(self, name, payload, sequence=True):
        with self.lock:
            frame = {"type": "event", "event": name, "payload": payload}
            if sequence:
                self.seq += 1
                frame["seq"] = self.seq
            self.send(frame)

    def result(self, frame, payload):
        self.send({"type": "res", "id": frame["id"], "ok": True, "payload": payload})

    def dispatch(self, frame):
        assert frame["type"] == "req"
        method, params = frame["method"], frame.get("params", {})
        if not isinstance(params, dict):
            self.send({"type": "res", "id": frame["id"], "ok": False,
                       "error": {"code": "INVALID_REQUEST", "message": "Expected an object for params"}})
            return
        if method == "connect":
            assert params["minProtocol"] <= 4 <= params["maxProtocol"]
            assert params["client"]["id"] == "gateway-client"
            assert params["client"]["mode"] == "ui" and params["role"] == "operator"
            assert params["device"]["nonce"] == "fixture-challenge"
            assert params["device"]["signedAt"] == self.timestamp
            assert len(params["device"]["id"]) == 64
            self.admitted = True
            self.result(frame, {"type": "hello-ok", "protocol": 4,
                "server": {"version": "fixture-only", "connId": "fixture"},
                "features": {"methods": ["health", "chat.send", "chat.history", "chat.abort", "sessions.list", "sessions.subscribe", "sessions.messages.subscribe", "sessions.create", "sessions.patch", "models.list"], "events": ["chat", "agent", "sessions.changed"]},
                "auth": {"deviceToken": "synthetic-fixture-device-token", "role": "operator", "scopes": params["scopes"]},
                "snapshot": {"sessionDefaults": {"defaultAgentId": "fixture", "mainKey": "main", "mainSessionKey": "agent:fixture:main"}},
                "policy": {"maxPayload": 26_214_400, "maxBufferedBytes": 52_428_800, "tickIntervalMs": 15000, "attachments": {"maxBytes": 19_464_192, "maxImageBytes": 6_291_456}}})
            return
        assert self.admitted
        if method == "health":
            self.result(frame, {"ok": True, "fixture": True})
        elif method == "fixture.close":
            self.send_bytes(b"", opcode=8)
            self.connection.shutdown(2)
        elif method == "models.list":
            self.result(frame, {"models": [{"id": "fixture-model", "provider": "fixture", "name": "Fixture model", "manualSelectionAllowed": True, "thinkingLevels": [{"id": "low", "label": "Low"}, {"id": "high", "label": "High"}]}]})
        elif method in ("sessions.list", "sessions.subscribe"):
            rows = list(self.server.sessions.values())
            payload = {"sessions": rows, "defaults": {"model": "fixture/fixture-model"}}
            self.result(frame, {"subscribed": True, "list": payload} if method.endswith("subscribe") else payload)
        elif method == "sessions.messages.subscribe":
            self.result(frame, {"subscribed": True})
        elif method == "sessions.create":
            title = params.get("titleSource", "New chat")
            if not isinstance(title, str):
                self.send({"type": "res", "id": frame["id"], "ok": False,
                           "error": {"code": "INVALID_REQUEST", "message": "Expected a string for titleSource"}})
                return
            key = "agent:fixture:dashboard:" + str(uuid.uuid4())
            row = {"key": key, "agentId": "fixture", "sessionId": str(uuid.uuid4()), "displayName": title[:30]}
            self.server.sessions[key] = row
            self.result(frame, {"ok": True, **row, "session": row})
        elif method == "sessions.patch":
            key = params.get("key")
            if not isinstance(key, str) or key not in self.server.sessions:
                self.send({"type": "res", "id": frame["id"], "ok": False, "error": {"code": "INVALID_REQUEST", "message": "Unknown session key"}})
                return
            row = self.server.sessions[key]
            row.update({field: value for field, value in params.items() if field in ("model", "thinkingLevel", "label")})
            self.result(frame, {"ok": True, "key": key, "entry": row, "resolved": row})
        elif method == "chat.history":
            selector_error = None
            if "offset" in params and "messageId" in params:
                selector_error = "offset and messageId cannot be used together"
            elif "sessionId" in params and "messageId" not in params:
                selector_error = "sessionId requires messageId"
            if selector_error:
                self.send({"type": "res", "id": frame["id"], "ok": False, "error": {"code": "INVALID_REQUEST", "message": selector_error}})
                return
            key = params.get("sessionKey")
            if not isinstance(key, str) or key not in self.server.sessions:
                self.send({"type": "res", "id": frame["id"], "ok": False, "error": {"code": "INVALID_REQUEST", "message": "Unknown session key"}})
                return
            session = self.server.sessions[key]
            messages = self.server.messages.get(key, [])
            paging = {}
            if "messageId" not in params:
                offset = params.get("offset", 0)
                limit = params.get("limit", max(len(messages), 1))
                if type(offset) is not int or offset < 0 or type(limit) is not int or limit < 1:
                    self.send({"type": "res", "id": frame["id"], "ok": False,
                               "error": {"code": "INVALID_REQUEST", "message": "Expected a nonnegative offset and a positive limit"}})
                    return
                # Count back from the newest record, keeping each page in timeline order.
                end = max(0, len(messages) - offset)
                start = max(0, end - limit)
                messages = messages[start:end]
                paging = {"hasMore": start > 0, "nextOffset": offset + len(messages)}
            self.result(frame, {"sessionKey": key, "sessionId": session["sessionId"], "messages": messages,
                                "sessionInfo": {**session, "hasActiveRun": False, "activeRunIds": []}, **paging})
        elif method == "chat.send":
            key = params.get("sessionKey")
            run_id = params.get("idempotencyKey")
            message = params.get("message")
            if not isinstance(key, str) or key not in self.server.sessions:
                self.send({"type": "res", "id": frame["id"], "ok": False,
                           "error": {"code": "INVALID_REQUEST", "message": "Unknown session key"}})
                return
            if not isinstance(run_id, str) or not run_id or not isinstance(message, str):
                self.send({"type": "res", "id": frame["id"], "ok": False,
                           "error": {"code": "INVALID_REQUEST", "message": "Expected non-empty string idempotencyKey and string message"}})
                return
            self.result(frame, {"runId": run_id, "status": "started"})
            with self.lock:
                self.server.messages.setdefault(key, []).append({"role": "user", "content": [{"type": "text", "text": message}], "__openclaw": {"id": run_id}})
            threading.Thread(target=self.respond, args=({"idempotencyKey": run_id, "sessionKey": key},), daemon=True).start()
        elif method == "chat.abort":
            run_id = params.get("runId")
            session_key = params.get("sessionKey")
            if not isinstance(run_id, str) or not run_id or not isinstance(session_key, str) or not session_key:
                self.send({"type": "res", "id": frame["id"], "ok": False,
                           "error": {"code": "INVALID_REQUEST", "message": "Expected non-empty string runId and sessionKey"}})
                return
            with self.lock:
                if run_id in self.finished or run_id in self.stopped:
                    self.result(frame, {"ok": True, "aborted": False})
                else:
                    self.stopped.add(run_id)
                    self.emit("chat", {"runId": run_id, "sessionKey": session_key, "state": "aborted"})
                    self.result(frame, {"ok": True, "aborted": True})
        else:
            self.send({"type": "res", "id": frame["id"], "ok": False, "error": {"code": "INVALID_REQUEST", "message": "Unsupported fixture method"}})

    def respond(self, params):
        run, key = params["idempotencyKey"], params["sessionKey"]
        try:
            with self.lock:
                if run in self.stopped:
                    return
                self.emit("agent", {"runId": run, "sessionKey": key, "stream": "tool", "data": {"name": "web_search", "phase": "start"}})
            time.sleep(0.15)
            for index, chunk in enumerate(["This is ", "a synthetic ", "WebSocket response."]):
                with self.lock:
                    if run in self.stopped:
                        return
                    self.emit("chat", {"runId": run, "sessionKey": key, "seq": index + 1, "state": "delta", "deltaText": chunk})
                time.sleep(0.08)
            message = {"role": "assistant", "content": [{"type": "text", "text": "This is a synthetic WebSocket response."}], "__openclaw": {"id": run + "-answer"}}
            with self.lock:
                if run in self.stopped:
                    return
                self.server.messages[key].append(message)
                self.finished.add(run)
                self.emit("chat", {"runId": run, "sessionKey": key, "state": "final", "message": message})
        except (ConnectionError, BrokenPipeError, OSError):
            pass


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=0)
    options = parser.parse_args()
    with Server(("127.0.0.1", options.port), Client) as server:
        server.sessions = {"agent:fixture:main": {"key": "agent:fixture:main", "agentId": "fixture", "sessionId": "fixture-main", "displayName": "Main"}}
        server.messages = {}
        print(server.server_address[1], flush=True)
        server.serve_forever()
