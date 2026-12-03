import argparse
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


# claude: 도구를 전부 끄고(--tools ""), 권한 프롬프트가 떠도 자동 거부(dontAsk). 기본 시스템 프롬프트는 짧은 고정 문구로 바꾼다.
# 대화 내용과 시스템 지시는 stdin으로 보낸다(명령줄 길이 제한과 인자 주입을 피한다).
CLAUDE_SYSTEM_PROMPT = (
    "You are a text-only chat model behind an OpenAI-compatible API. The user message contains optional "
    "<system_instructions> and a <conversation>. Follow the system instructions and write only the next "
    "Assistant reply. You have no tools and no files."
)
CLAUDE_ARGS = (
    "--print", "--output-format", "json", "--no-session-persistence", "--strict-mcp-config",
    "--tools", "", "--disallowedTools", "*", "--permission-mode", "dontAsk", "--disable-slash-commands",
    "--system-prompt", CLAUDE_SYSTEM_PROMPT,
)
# codex: read-only 샌드박스는 파일 쓰기만 막고 읽기는 막지 못한다. 그래서 기본으로 꺼 두고 --enable-codex로만 켠다.
CODEX_ARGS = (
    "--ask-for-approval", "never", "exec", "--json", "--ephemeral",
    "--skip-git-repo-check", "--ignore-user-config", "--sandbox", "read-only",
    "-c", 'web_search="disabled"', "-",
)
PROGRAMS = {"claude-cli": "claude", "codex-cli": "codex"}
DEFAULT_MODELS = ("claude-cli",)
MAX_BODY = 2 * 1024 * 1024
KEEPALIVE_SECONDS = 10

# 응답 생성에 영향이 없거나 CLI가 정하는 값이라 조용히 버리는 필드(클라이언트가 흔히 보낸다)
IGNORED_FIELDS = {
    "temperature", "top_p", "presence_penalty", "frequency_penalty", "seed", "max_tokens", "max_completion_tokens",
    "stop", "top_k", "min_p", "top_a", "repetition_penalty", "logit_bias", "logprobs", "top_logprobs", "user",
    "store", "metadata", "reasoning_effort", "verbosity", "service_tier", "prediction", "safety_identifier",
    "prompt_cache_key",
}
# 있으면 의미가 달라져서(도구 호출, 구조화 출력 등) 지원하지 못하는 필드
REJECTED_FIELDS = {"tools", "tool_choice", "functions", "function_call", "parallel_tool_calls", "audio", "modalities",
                   "web_search_options"}

# CLI 자식 프로세스에 넘기는 환경 변수. 나머지(Discord 토큰, API 키 등)는 넘기지 않는다.
ENV_EXACT = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "USERPROFILE", "HOME", "HOMEDRIVE",
    "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432",
    "COMMONPROGRAMFILES", "TEMP", "TMP", "USERNAME", "USERDOMAIN", "COMPUTERNAME", "OS", "PROCESSOR_ARCHITECTURE",
    "NUMBER_OF_PROCESSORS", "LANG", "TERM", "TZ", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "XDG_CONFIG_HOME",
    "XDG_DATA_HOME", "XDG_CACHE_HOME",
}
ENV_PREFIXES = ("ANTHROPIC_", "CLAUDE_", "CODEX_", "OPENAI_", "LC_")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def child_env(extra=()):
    """CLI에 넘길 환경 변수만 골라 새 dict로 만든다."""
    wanted = {name.upper() for name in extra}
    return {
        key: value for key, value in os.environ.items()
        if key.upper() in ENV_EXACT or key.upper().startswith(ENV_PREFIXES) or key.upper() in wanted
    }


def build_command(model, executable):
    return [executable, *(CLAUDE_ARGS if model == "claude-cli" else CODEX_ARGS)]


def parse_request(body):
    if not isinstance(body, dict):
        raise APIError(400, "Expected a JSON object.")
    model = body.get("model")
    if not isinstance(model, str) or model not in PROGRAMS:
        raise APIError(404, "Unknown model. Use GET /v1/models to list available models.")
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        raise APIError(400, "stream must be a boolean.")
    if body.get("n") not in (None, 1) or isinstance(body.get("n"), bool):
        raise APIError(400, "Only n=1 is supported.")
    for key in sorted(REJECTED_FIELDS & body.keys()):
        if body[key] not in (None, [], {}, "none"):
            raise APIError(400, f"Unsupported field: {key}. Tool calls and other non-text features are not supported.")
    response_format = body.get("response_format")
    if response_format not in (None, {"type": "text"}):
        raise APIError(400, "Unsupported field: response_format. Only plain text replies are supported.")
    # IGNORED_FIELDS와 그 밖의 모르는 필드는 조용히 버린다. 대부분의 OpenAI 클라이언트가 이런 값을 함께 보낸다.
    options = body.get("stream_options")
    if options is not None and not isinstance(options, dict):
        raise APIError(400, "stream_options must be an object.")
    include_usage = bool((options or {}).get("include_usage", False)) and stream
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise APIError(400, "messages must be a non-empty array.")
    conversation = []
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in (
            "system", "developer", "user", "assistant"
        ) or message.get("tool_calls"):
            raise APIError(400, "Only system, developer, user, and assistant text messages are supported.")
        content = message.get("content")
        if content is None and message["role"] == "assistant":
            content = ""
        if isinstance(content, list) and all(
            isinstance(part, dict) and part.get("type") == "text"
            and isinstance(part.get("text"), str) for part in content
        ):
            content = "".join(part["text"] for part in content)
        if not isinstance(content, str):
            raise APIError(400, "Message content must be text or an array of text parts.")
        try:
            content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise APIError(400, "Message content must be valid Unicode text.") from exc
        conversation.append({"role": message["role"], "content": content})
    return model, conversation, stream, include_usage


def render_prompt(messages):
    """대화를 CLI에 넘길 평문으로 만든다. JSON으로 이스케이프하지 않아서 긴 시스템 지시와 줄바꿈이 그대로 읽힌다."""
    system = [m["content"] for m in messages if m["role"] in ("system", "developer") and m["content"].strip()]
    turns = [m for m in messages if m["role"] in ("user", "assistant")]
    parts = []
    if system:
        parts.append("<system_instructions>\n" + "\n\n".join(system) + "\n</system_instructions>")
    if turns:
        lines = [("User: " if m["role"] == "user" else "Assistant: ") + m["content"] for m in turns]
        parts.append("<conversation>\n" + "\n\n".join(lines) + "\n</conversation>")
    parts.append(
        "Write only the next Assistant reply (in character if the system instructions define one). "
        "Do not write the User's lines, do not start with a label such as 'Assistant:', and do not use tools."
    )
    return "\n\n".join(parts)


def read_result(model, output):
    if model == "claude-cli":
        result = json.loads(output)
        if not isinstance(result, dict) or result.get("is_error"):
            raise APIError(502, "Claude CLI reported an error.")
        answer, usage = result.get("result"), result.get("usage")
    else:
        answer = usage = None
        for line in output.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise APIError(502, "Codex CLI returned an invalid event.")
            item = event.get("item")
            if event.get("type") == "item.completed" and isinstance(item, dict):
                if item.get("type") == "agent_message":
                    answer = item.get("text")
            if event.get("type") == "turn.completed":
                usage = event.get("usage")
            if event.get("type") == "turn.failed":
                raise APIError(502, "Codex CLI reported a failed turn.")
    if not isinstance(answer, str):
        raise APIError(502, "The CLI returned no assistant text.")
    if not isinstance(usage, dict):
        return answer, None
    input_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
    if type(input_tokens) is not int or type(output_tokens) is not int:
        return answer, None
    if model == "claude-cli":
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            extra = usage.get(key)
            input_tokens += extra if type(extra) is int else 0
    return answer, {
        "prompt_tokens": input_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


def kill_tree(proc):
    """자식과 그 하위 프로세스까지 끝낸다. Windows에서 proc.kill()은 해당 프로세스 하나만 끝낸다."""
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10, check=False)
        proc.kill()
    except (OSError, subprocess.SubprocessError):
        pass


def run_cli(server, model, messages, timeout, cancel=None):
    """CLI를 한 번 실행해 (답변, usage)를 돌려준다. 동시 실행 수를 제한하고, 시간 초과나 취소(cancel)가 되면 프로세스 트리를 끝낸다."""
    program = PROGRAMS[model]
    executable = server.executables.get(program)
    if not executable:
        raise APIError(503, f"{program} executable was not found on PATH.")
    prompt = render_prompt(messages).encode("utf-8")
    if not server.slots.acquire(timeout=timeout):
        raise APIError(429, "Too many concurrent requests. Try again shortly.")
    try:
        with tempfile.TemporaryDirectory(prefix="cli-openai-", ignore_cleanup_errors=True) as workdir:
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
            try:
                proc = subprocess.Popen(
                    build_command(model, executable), cwd=workdir, env=child_env(server.pass_env), creationflags=flags,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
            except OSError as exc:
                raise APIError(502, f"Could not launch {program}.") from exc
            box = {}

            def talk():
                try:
                    box["io"] = proc.communicate(prompt)
                except Exception as exc:  # noqa: BLE001  stdin 쓰기 실패 등은 종료 코드로 판단한다
                    box["exc"] = exc

            worker = threading.Thread(target=talk, daemon=True)
            worker.start()
            deadline = time.monotonic() + timeout
            while worker.is_alive():
                worker.join(0.25)
                if cancel is not None and cancel.is_set():
                    kill_tree(proc)
                    worker.join(5)
                    raise APIError(499, "Client disconnected.")
                if time.monotonic() > deadline:
                    kill_tree(proc)
                    worker.join(5)
                    raise APIError(504, f"{program} timed out after {timeout:g} seconds.")
    finally:
        server.slots.release()
    stdout, stderr = box.get("io", (b"", b""))
    if proc.returncode or "exc" in box:
        tail = (stderr or b"").decode("utf-8", "replace").strip()[:300]
        print(f"[{program}] exit {proc.returncode}: {tail}", file=sys.stderr, flush=True)  # 프롬프트는 찍지 않는다
        raise APIError(502, f"{program} exited with code {proc.returncode}. Check CLI login and configuration.")
    try:
        return read_result(model, stdout.decode("utf-8-sig"))
    except (ValueError, TypeError) as exc:
        raise APIError(502, f"{program} returned an invalid response.") from exc


def stream_chunks(completion, answer, usage, include_usage):
    header = {**completion, "object": "chat.completion.chunk"}
    for delta, reason in (({"role": "assistant", "content": ""}, None), ({"content": answer}, None), ({}, "stop")):
        chunk = {**header, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        if include_usage:
            chunk["usage"] = None
        yield chunk
    if include_usage:
        yield {**header, "choices": [], "usage": usage}


def error_body(exc):
    kind = "invalid_request_error" if exc.status < 500 else "server_error"
    if exc.status == 401:
        kind = "authentication_error"
    elif exc.status == 429:
        kind = "rate_limit_error"
    return {"error": {"message": str(exc), "type": kind, "param": None, "code": None}}


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # 요청을 천천히 보내며 스레드를 붙잡는 연결을 끊는다(응답 대기 중에는 영향 없음)

    def respond(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def cors_headers(self):
        if self.server.origin:
            self.send_header("Vary", "Origin")
            if self.headers.get("Origin") == self.server.origin:
                self.send_header("Access-Control-Allow-Origin", self.server.origin)

    def do_OPTIONS(self):
        try:
            self.guard()
        except APIError as exc:
            self.respond(exc.status, error_body(exc))
            return
        self.send_response(204)
        self.cors_headers()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.end_headers()

    def do_GET(self):
        self.handle_api()

    def do_POST(self):
        self.handle_api()

    def handle_api(self):
        try:
            self.dispatch()
        except APIError as exc:
            self.respond(exc.status, error_body(exc))

    def guard(self):
        """Host와 Origin을 확인한다. DNS rebinding처럼 브라우저를 거쳐 들어오는 요청을 막는다."""
        if self.server.check_host:
            host, _, port = self.headers.get("Host", "").rpartition(":")
            if not host or host.startswith("[") and not host.endswith("]"):  # 포트가 없는 Host 헤더
                host, port = self.headers.get("Host", ""), ""
            if host.lower() not in self.server.allowed_hosts or port not in ("", str(self.server.server_port)):
                raise APIError(403, "Host header is not allowed.")
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            raise APIError(403, "Origin is not allowed.")

    def dispatch(self):
        self.guard()
        if self.server.token and not hmac.compare_digest(
            self.headers.get("Authorization", "").encode(), f"Bearer {self.server.token}".encode()
        ):
            raise APIError(401, "Invalid bearer token.")
        path = self.path.partition("?")[0].rstrip("/")
        if self.command == "GET" and path == "/v1/models":
            models = [{"id": model, "object": "model", "created": 0, "owned_by": "local"}
                      for model in self.server.models]
            self.respond(200, {"object": "list", "data": models})
            return
        if self.command != "POST" or path != "/v1/chat/completions":
            raise APIError(404, "Unknown endpoint.")
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "Content-Type must be application/json.")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise APIError(400, "Invalid Content-Length.") from exc
        if length <= 0:
            raise APIError(400, "A JSON body is required.")
        if length > MAX_BODY:
            raise APIError(413, "Request body exceeds 2 MiB.")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise APIError(400, "Invalid JSON body.") from exc
        model, messages, stream, include_usage = parse_request(body)
        if model not in self.server.models:
            raise APIError(404, "Unknown model. Use GET /v1/models to list available models.")
        if not self.server.executables.get(PROGRAMS[model]):
            raise APIError(503, f"{PROGRAMS[model]} executable was not found on PATH.")
        completion = {
            "id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion",
            "created": int(time.time()), "model": model,
        }
        if stream:
            self.stream_reply(completion, model, messages, include_usage)
            return
        answer, usage = run_cli(self.server, model, messages, self.server.cli_timeout)
        completion["choices"] = [{
            "index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop",
        }]
        if usage is not None:
            completion["usage"] = usage
        self.respond(200, completion)

    def stream_reply(self, completion, model, messages, include_usage):
        """헤더를 먼저 보내고 CLI가 끝날 때까지 keep-alive 주석을 보낸다. 중간에 오류가 나면 SSE 오류 이벤트로 알린다."""
        self.send_response(200)
        self.cors_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.flush()
        box, cancel, done = {}, threading.Event(), threading.Event()

        def work():
            try:
                box["ok"] = run_cli(self.server, model, messages, self.server.cli_timeout, cancel)
            except APIError as exc:
                box["err"] = exc
            except Exception:  # noqa: BLE001
                box["err"] = APIError(502, "Unexpected bridge error.")
            finally:
                done.set()

        threading.Thread(target=work, daemon=True).start()
        try:
            while not done.wait(KEEPALIVE_SECONDS):
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
            if "err" in box:
                self.wfile.write(("data: " + json.dumps(error_body(box["err"]), ensure_ascii=False) + "\n\n").encode())
            else:
                answer, usage = box["ok"]
                for chunk in stream_chunks(completion, answer, usage, include_usage):
                    self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except OSError:  # 클라이언트가 끊었다: 돌고 있는 CLI를 멈춘다
            cancel.set()


def resolve_executables(programs):
    """CLI 실행 파일을 시작할 때 한 번 찾아 고정한다. Windows에서 현재 폴더의 같은 이름 파일이 먼저 잡히지 않게 한다."""
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    return {program: shutil.which(program) for program in programs}


def make_server(host, port, *, models=DEFAULT_MODELS, executables=None, timeout=180, origin=None, token=None,
                max_concurrent=2, pass_env=(), allow_hosts=()):
    server = ThreadingHTTPServer((host, port), Handler)
    server.models = list(models)
    server.executables = resolve_executables({PROGRAMS[m] for m in server.models}) if executables is None else executables
    server.cli_timeout = timeout
    server.origin = origin
    server.token = token
    server.slots = threading.BoundedSemaphore(max_concurrent)
    server.pass_env = tuple(pass_env)
    loopback = host in LOOPBACK_HOSTS
    server.check_host = loopback
    server.allowed_hosts = LOOPBACK_HOSTS | {h.lower() for h in allow_hosts}
    return server


def main():
    parser = argparse.ArgumentParser(description="Run a local OpenAI-compatible bridge for Claude Code and Codex.")
    parser.add_argument("--host", default="127.0.0.1", help="bind address (non-loopback requires CLI_BRIDGE_API_KEY)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timeout", type=int, default=180, help="CLI timeout in seconds")
    parser.add_argument("--max-concurrent", type=int, default=2, help="CLI processes allowed at once")
    parser.add_argument("--origin", help="Allow requests from one browser origin, such as http://localhost:3000")
    parser.add_argument("--enable-codex", action="store_true",
                        help="also serve codex-cli. Its read-only sandbox can still read your files; use only with a token")
    parser.add_argument("--pass-env", action="append", default=[], metavar="NAME",
                        help="extra environment variable to pass to the CLI (default: only a small allowlist)")
    parser.add_argument("--allow-host", action="append", default=[], metavar="HOST",
                        help="extra Host header name to accept on loopback (e.g. a tunnel name)")
    args = parser.parse_args()
    if args.timeout <= 0 or not 1 <= args.port <= 65535 or args.max_concurrent < 1:
        parser.error("Specify a positive timeout/concurrency and a port between 1 and 65535.")
    token = os.environ.get("CLI_BRIDGE_API_KEY") or None
    if args.host not in LOOPBACK_HOSTS and not token:
        parser.error("Binding a non-loopback address requires CLI_BRIDGE_API_KEY.")
    if args.enable_codex and not token:
        parser.error("--enable-codex requires CLI_BRIDGE_API_KEY (codex can read local files).")
    models = (*DEFAULT_MODELS, "codex-cli") if args.enable_codex else DEFAULT_MODELS
    server = make_server(args.host, args.port, models=models, timeout=args.timeout, origin=args.origin, token=token,
                         max_concurrent=args.max_concurrent, pass_env=args.pass_env, allow_hosts=args.allow_host)
    with server:
        for model in server.models:
            if not server.executables.get(PROGRAMS[model]):
                print(f"warning: {PROGRAMS[model]} was not found on PATH; {model} will return 503.", file=sys.stderr)
        print(f"OpenAI-compatible API listening at http://{args.host}:{args.port}/v1 "
              f"(models: {', '.join(server.models)}; auth: {'on' if token else 'off, loopback only'})", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
