import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from nightshift.cli import main
from nightshift.errors import NightShiftError
from nightshift.inference import lmstudio
from nightshift.inference.lmstudio import ChatResult, route_through_windows, stream_chat


class FakeServer(BaseHTTPRequestHandler):
    """An OpenAI-compatible endpoint that streams a fixed reply."""
    words = [f"word{index} " for index in range(20)]
    usage = True
    requests: list[dict] = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            return self.reply(200, {"data": [{"id": "fake/coder"}]})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(body)
        if body.get("model") != "fake/coder":
            return self.reply(400, {"error": {"message": "model not loaded"}})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        events = [{"choices": [{"delta": {"role": "assistant"}}]}]
        events += [{"choices": [{"delta": {"content": word}}]} for word in self.words]
        if self.usage:
            events.append({"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 40}})
        for event in events:
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def reply(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class LocalProbeTests(unittest.TestCase):
    def setUp(self):
        FakeServer.usage, FakeServer.requests = True, []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeServer)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        environment = patch.dict(os.environ, {"WSL_DISTRO_NAME": ""})
        environment.start()
        self.addCleanup(environment.stop)

    def test_streams_reply_and_uses_server_token_count(self):
        ticks = iter(range(100))
        seen = []
        result = stream_chat(self.url, "fake/coder", [{"role": "user", "content": "hi"}],
                             on_text=seen.append, clock=lambda: next(ticks))
        self.assertEqual(result.reply, "".join(FakeServer.words))
        self.assertEqual("".join(seen), result.reply)
        self.assertEqual((result.completion_tokens, result.prompt_tokens, result.counted_by), (40, 12, "server"))
        # First token at tick 1, last at tick 20: 39 tokens over 19 seconds.
        self.assertAlmostEqual(result.tokens_per_second, 39 / 19)
        request = FakeServer.requests[-1]
        self.assertTrue(request["stream"])
        self.assertEqual(request["stream_options"], {"include_usage": True})

    def test_counts_chunks_without_usage(self):
        FakeServer.usage = False
        result = stream_chat(self.url, "fake/coder", [{"role": "user", "content": "hi"}])
        self.assertEqual((result.completion_tokens, result.counted_by), (20, "chunks"))

    def test_short_replies_are_not_timed(self):
        result = ChatResult("m", "OK", "", 3, 2, "server", 0.5, 0.51, 0.6)
        self.assertIsNone(result.tokens_per_second)
        self.assertIsNone(result.as_dict()["tokens_per_second"])

    def test_http_error_carries_server_message(self):
        with self.assertRaisesRegex(NightShiftError, "HTTP 400. model not loaded"):
            stream_chat(self.url, "missing", [{"role": "user", "content": "hi"}])

    def test_probe_command_reports_json(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as home, contextlib.redirect_stdout(output):
            code = main(["--home", home, "local", "probe", "--url", self.url, "--runs", "2", "--json"])
        self.assertEqual(code, 0)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary["model"], "fake/coder")  # the server's only model
        self.assertEqual(len(summary["runs"]), 2)
        self.assertEqual(summary["runs"][0]["completion_tokens"], 40)
        self.assertIn("average_tokens_per_second", summary)
        self.assertEqual(summary["runs"][0]["counted_by"], "server")

    def test_chat_command_keeps_the_conversation(self):
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as home, contextlib.redirect_stdout(output), \
                patch("builtins.input", side_effect=["hello", "again", "/quit"]):
            code = main(["--home", home, "local", "chat", "--url", self.url, "--model", "fake/coder"])
        self.assertEqual(code, 0)
        self.assertEqual([message["role"] for message in FakeServer.requests[-1]["messages"]],
                         ["user", "assistant", "user"])
        self.assertIn("40 tokens in", output.getvalue())

    def test_window_bench_chats_and_times_speed_tests(self):
        import time
        from nightshift.webapp.api import ModelBench
        bench = ModelBench()

        def finish():
            deadline = time.monotonic() + 10
            while bench.status()["running"] and time.monotonic() < deadline:
                time.sleep(0.02)
            return bench.status()

        self.assertFalse(bench.start("https://example.com/v1", "hi", True, 1, None)["ok"])
        self.assertFalse(bench.start(self.url, "", True, 1, None)["ok"])
        self.assertTrue(bench.start(self.url, "hello", True, 1, None)["ok"])
        status = finish()
        self.assertEqual((status["model"], status["error"]), ("fake/coder", ""))
        self.assertEqual([item["role"] for item in status["history"]], ["user", "assistant"])
        self.assertTrue(bench.start(self.url, "", False, 3, None)["ok"])
        status = finish()
        self.assertEqual(len(status["results"]), 3)
        self.assertEqual(len(status["history"]), 2)  # speed tests don't join the conversation
        self.assertEqual(FakeServer.requests[-1]["max_tokens"], 400)
        bench.clear()
        self.assertEqual(bench.status()["history"], [])

    def test_probe_refuses_public_endpoints(self):
        with tempfile.TemporaryDirectory() as home, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--home", home, "local", "probe", "--url", "https://example.com/v1"]), 1)


class WindowsRouteTests(unittest.TestCase):
    def setUp(self):
        lmstudio._DIRECT.clear()
        self.addCleanup(lmstudio._DIRECT.clear)

    def test_wsl_uses_windows_curl_only_when_it_cannot_connect(self):
        with patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}), \
                patch("nightshift.inference.lmstudio.shutil.which", return_value="/mnt/c/curl.exe"), \
                patch("nightshift.inference.lmstudio.socket.create_connection", side_effect=OSError):
            self.assertEqual(route_through_windows("http://192.168.4.53:1234/v1/models"), "/mnt/c/curl.exe")
        lmstudio._DIRECT.clear()
        with patch.dict(os.environ, {"WSL_DISTRO_NAME": "Ubuntu"}), \
                patch("nightshift.inference.lmstudio.shutil.which", return_value="/mnt/c/curl.exe"), \
                patch("nightshift.inference.lmstudio.socket.create_connection"):
            self.assertIsNone(route_through_windows("http://192.168.4.53:1234/v1/models"))
        with patch.dict(os.environ, {"WSL_DISTRO_NAME": ""}):
            self.assertIsNone(route_through_windows("http://192.168.4.53:1234/v1/models"))


if __name__ == "__main__":
    unittest.main()
