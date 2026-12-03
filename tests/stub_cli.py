"""가짜 CLI. STUB_MODE 환경변수로 동작을 고른다. 실제 claude/codex는 실행하지 않는다."""
import json
import os
import sys
import time

mode = os.environ.get("STUB_MODE", "echo")
prompt = sys.stdin.buffer.read().decode("utf-8")
if mode == "sleep":
    time.sleep(60)
elif mode == "fail":
    sys.stderr.write("login expired\n")
    sys.exit(3)
elif mode == "env":
    leaked = [k for k in ("CLI_BRIDGE_API_KEY", "DISCORD_TOKEN", "BRIDGE_TEST_SECRET") if k in os.environ]
    print(json.dumps({"result": json.dumps({"leaked": leaked, "has_path": "PATH" in os.environ}),
                      "usage": {"input_tokens": 1, "output_tokens": 1}}))
else:
    print(json.dumps({"result": prompt, "usage": {"input_tokens": 3, "output_tokens": 4,
                                                  "cache_read_input_tokens": 10}}))
