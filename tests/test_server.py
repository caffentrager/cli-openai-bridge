import http.client
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

STUB = str(Path(__file__).resolve().parent / "stub_cli.py")


def stub_command(model, executable):
    return [sys.executable, "-I", STUB]


class Bridge:
    """가짜 CLI로 실제 HTTP 서버를 임시 포트에 띄운다."""

    def __init__(self, **kw):
        kw.setdefault("executables", {"claude": "stub", "codex": "stub"})
        kw.setdefault("timeout", 20)
        kw.setdefault("pass_env", ["STUB_MODE"])  # 가짜 CLI에 동작 모드를 알린다(실제 환경 변수 허용 목록과는 별개)
        self.srv = server.make_server("127.0.0.1", 0, **kw)
        self.port = self.srv.server_port
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)

    def __enter__(self):
        self.old = server.build_command
        server.build_command = stub_command
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()
        server.build_command = self.old

    def request(self, method, path, body=None, headers=None, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        conn.request(method, path, body=None if body is None else json.dumps(body), headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, (data.decode() if raw else json.loads(data or b"null")), resp


def chat(**extra):
    return {"model": "claude-cli", "messages": [{"role": "user", "content": "안녕"}], **extra}


class ParseTests(unittest.TestCase):
    def test_common_client_fields_are_ignored_not_rejected(self):
        body = chat(max_tokens=100, max_completion_tokens=50, stop=["\n"], top_k=40, min_p=0.1,
                    repetition_penalty=1.1, logit_bias={}, n=None, tools=None, tool_choice="none",
                    response_format={"type": "text"}, some_new_field=1, stream_options={"include_obfuscation": False})
        model, messages, stream, usage = server.parse_request(body)
        self.assertEqual((model, stream, usage), ("claude-cli", False, False))

    def test_meaning_changing_fields_are_rejected(self):
        for extra in ({"tools": [{"type": "function"}]}, {"response_format": {"type": "json_object"}},
                      {"functions": [{"name": "x"}]}, {"n": 2}):
            with self.assertRaises(server.APIError) as ctx:
                server.parse_request(chat(**extra))
            self.assertEqual(ctx.exception.status, 400, extra)

    def test_assistant_null_content_and_text_parts(self):
        body = chat()
        body["messages"] = [{"role": "assistant", "content": None},
                            {"role": "user", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}]
        _, messages, _, _ = server.parse_request(body)
        self.assertEqual([m["content"] for m in messages], ["", "ab"])

    def test_include_usage_only_counts_when_streaming(self):
        self.assertTrue(server.parse_request(chat(stream=True, stream_options={"include_usage": True}))[3])
        self.assertFalse(server.parse_request(chat(stream_options={"include_usage": True}))[3])


class PromptTests(unittest.TestCase):
    def test_system_is_separated_and_not_json_escaped(self):
        text = server.render_prompt([
            {"role": "system", "content": "당신은 마녀입니다.\n줄바꿈 유지"},
            {"role": "user", "content": "안녕"}, {"role": "assistant", "content": "어서 와"},
            {"role": "user", "content": "차 주세요"}])
        self.assertIn("<system_instructions>\n당신은 마녀입니다.\n줄바꿈 유지\n</system_instructions>", text)
        self.assertIn("User: 안녕\n\nAssistant: 어서 와\n\nUser: 차 주세요", text)
        self.assertNotIn('\\n', text)
        self.assertNotIn('"role"', text)

    def test_env_allowlist_drops_secrets(self):
        os.environ["BRIDGE_TEST_SECRET"] = "x"
        os.environ["ANTHROPIC_API_KEY"] = "k"
        try:
            env = server.child_env()
            self.assertNotIn("BRIDGE_TEST_SECRET", env)
            self.assertIn("ANTHROPIC_API_KEY", env)
            self.assertIn("BRIDGE_TEST_SECRET", server.child_env(["bridge_test_secret"]))
        finally:
            del os.environ["BRIDGE_TEST_SECRET"], os.environ["ANTHROPIC_API_KEY"]

    def test_claude_args_disable_tools(self):
        args = server.build_command("claude-cli", "claude")
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertIn("--system-prompt", args)


class HttpTests(unittest.TestCase):
    def test_models_lists_only_enabled(self):
        with Bridge() as b:
            _, data, _ = b.request("GET", "/v1/models")
            self.assertEqual([m["id"] for m in data["data"]], ["claude-cli"])
            status, data, _ = b.request("POST", "/v1/chat/completions", chat(model="codex-cli"))
            self.assertEqual(status, 404)
        with Bridge(models=("claude-cli", "codex-cli")) as b:
            self.assertEqual(len(b.request("GET", "/v1/models")[1]["data"]), 2)

    def test_chat_with_common_fields_returns_reply_and_usage(self):
        with Bridge() as b:
            status, data, _ = b.request("POST", "/v1/chat/completions", chat(max_tokens=64, stop=["x"]))
            self.assertEqual(status, 200)
            self.assertIn("User: 안녕", data["choices"][0]["message"]["content"])
            self.assertEqual(data["usage"], {"prompt_tokens": 13, "completion_tokens": 4, "total_tokens": 17})

    def test_stream_has_headers_chunks_and_done(self):
        with Bridge() as b:
            status, text, resp = b.request("POST", "/v1/chat/completions",
                                           chat(stream=True, stream_options={"include_usage": True}), raw=True)
            self.assertEqual(status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type"))
            events = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
            self.assertEqual(events[-1], "[DONE]")
            first = json.loads(events[0])
            self.assertEqual(first["choices"][0]["delta"], {"role": "assistant", "content": ""})
            self.assertEqual(json.loads(events[-2])["usage"]["total_tokens"], 17)

    def test_cli_failure_is_502_and_hides_stderr(self):
        with Bridge() as b:
            os.environ["STUB_MODE"] = "fail"
            try:
                status, data, _ = b.request("POST", "/v1/chat/completions", chat())
            finally:
                del os.environ["STUB_MODE"]
            self.assertEqual(status, 502)
            self.assertNotIn("login expired", json.dumps(data))

    def test_stream_error_is_reported_as_sse_event(self):
        with Bridge() as b:
            os.environ["STUB_MODE"] = "fail"
            try:
                status, text, _ = b.request("POST", "/v1/chat/completions", chat(stream=True), raw=True)
            finally:
                del os.environ["STUB_MODE"]
            self.assertEqual(status, 200)
            self.assertIn('"server_error"', text)
            self.assertTrue(text.rstrip().endswith("[DONE]"))

    def test_secrets_are_not_passed_to_the_cli(self):
        os.environ["BRIDGE_TEST_SECRET"] = "x"
        os.environ["DISCORD_TOKEN"] = "y"
        os.environ["STUB_MODE"] = "env"
        try:
            with Bridge(token="tok") as b:
                status, data, _ = b.request("POST", "/v1/chat/completions", chat(), {"Authorization": "Bearer tok"})
        finally:
            for k in ("BRIDGE_TEST_SECRET", "DISCORD_TOKEN", "STUB_MODE"):
                os.environ.pop(k, None)
        report = json.loads(data["choices"][0]["message"]["content"])
        self.assertEqual(status, 200)
        self.assertEqual(report["leaked"], [])
        self.assertTrue(report["has_path"])

    def test_timeout_kills_process_and_returns_504(self):
        os.environ["STUB_MODE"] = "sleep"
        try:
            with Bridge(timeout=1) as b:
                t0 = time.monotonic()
                status, _, _ = b.request("POST", "/v1/chat/completions", chat())
                self.assertEqual(status, 504)
                self.assertLess(time.monotonic() - t0, 15)
        finally:
            del os.environ["STUB_MODE"]

    def test_concurrency_limit_returns_429(self):
        os.environ["STUB_MODE"] = "sleep"
        try:
            with Bridge(timeout=2, max_concurrent=1) as b:
                results = []

                def call():
                    results.append(b.request("POST", "/v1/chat/completions", chat())[0])

                threads = [threading.Thread(target=call) for _ in range(2)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(30)
                self.assertEqual(sorted(results), [429, 504])
        finally:
            del os.environ["STUB_MODE"]

    def test_foreign_host_and_origin_are_rejected(self):
        with Bridge() as b:
            status, _, _ = b.request("GET", "/v1/models", headers={"Host": "evil.example:%d" % b.port})
            self.assertEqual(status, 403)
            status, _, _ = b.request("GET", "/v1/models", headers={"Host": "localhost:9999"})
            self.assertEqual(status, 403)
            status, _, _ = b.request("GET", "/v1/models", headers={"Origin": "http://evil.example"})
            self.assertEqual(status, 403)
            self.assertEqual(b.request("GET", "/v1/models", headers={"Host": "localhost:%d" % b.port})[0], 200)
            self.assertEqual(b.request("GET", "/v1/models", headers={"Host": "127.0.0.1"})[0], 200)
        with Bridge(origin="http://localhost:3000") as b:
            status, _, resp = b.request("GET", "/v1/models", headers={"Origin": "http://localhost:3000"})
            self.assertEqual(status, 200)
            self.assertEqual(resp.getheader("Access-Control-Allow-Origin"), "http://localhost:3000")

    def test_token_required_when_set(self):
        with Bridge(token="tok") as b:
            self.assertEqual(b.request("GET", "/v1/models")[0], 401)
            status, data, _ = b.request("GET", "/v1/models", headers={"Authorization": "Bearer nope"})
            self.assertEqual((status, data["error"]["type"]), (401, "authentication_error"))
            self.assertEqual(b.request("GET", "/v1/models", headers={"Authorization": "Bearer tok"})[0], 200)

    def test_missing_executable_is_503_before_streaming(self):
        with Bridge(executables={"claude": None}) as b:
            status, _, _ = b.request("POST", "/v1/chat/completions", chat(stream=True))
            self.assertEqual(status, 503)


if __name__ == "__main__":
    unittest.main()
