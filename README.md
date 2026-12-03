# OpenAI 호환 CLI 미들웨어

Claude Code와 Codex CLI를 OpenAI Chat Completions 형식으로 호출하는 로컬 서버입니다. Python 3.10 이상과 사용할 CLI가 필요합니다. Python 패키지는 따로 설치하지 않아도 됩니다.

## 실행

PowerShell에서 실행합니다. CLI는 평소 사용하는 로그인 상태나 환경 변수를 사용합니다.

```powershell
Set-Location E:\llama\cli-openai-bridge
python server.py
```

| 클라이언트 설정 | 값 |
| --- | --- |
| Base URL | `http://127.0.0.1:8765/v1` |
| 모델 | `claude-cli` 또는 `codex-cli` |
| API 키 | 기본 실행에서는 자유 입력. 인증을 켜면 `CLI_BRIDGE_API_KEY`와 같은 값 |

다른 PowerShell 창에서 확인할 수 있습니다.

```powershell
Invoke-RestMethod http://127.0.0.1:8765/v1/models

$body = @{
    model = 'claude-cli'
    messages = @(@{ role = 'user'; content = 'Reply with just OK.' })
} | ConvertTo-Json -Depth 5

(Invoke-RestMethod http://127.0.0.1:8765/v1/chat/completions `
    -Method Post -ContentType 'application/json' -Body $body).choices[0].message.content
```

`--port`와 `--timeout`으로 기본 포트 8765와 제한 시간 180초를 변경할 수 있습니다. 브라우저 클라이언트에는 `--origin http://localhost:3000`처럼 정확한 출처를 지정하세요. `CLI_BRIDGE_API_KEY`를 설정하고 실행하면 모델 목록과 채팅 요청 모두에 `Authorization: Bearer <키>`가 필요합니다.

| 옵션 | 설명 |
| --- | --- |
| `--max-concurrent N` | 동시에 띄울 CLI 수(기본 2). 넘으면 대기하다가 시간이 지나면 429 |
| `--host ADDR` | 바인딩 주소(기본 `127.0.0.1`). 루프백이 아니면 `CLI_BRIDGE_API_KEY`가 필수 |
| `--enable-codex` | `codex-cli`도 제공. 아래 안전 설정 참고, `CLI_BRIDGE_API_KEY` 필수 |
| `--pass-env NAME` | CLI에 넘길 환경 변수 추가(여러 번 가능) |
| `--allow-host NAME` | 루프백에서 허용할 Host 이름 추가(터널 이름 등) |

## 호환 범위

- `GET /v1/models`와 `POST /v1/chat/completions`를 지원합니다. 클라이언트가 유지한 텍스트 대화 내역을 매 요청에 전달합니다.
- `system`/`developer` 메시지는 `<system_instructions>` 블록으로, 나머지 대화는 `User:`/`Assistant:` 평문으로 CLI에 보냅니다(JSON으로 이스케이프하지 않습니다). 캐릭터 카드처럼 긴 시스템 지시도 그대로 읽힙니다. Claude는 기본 코딩 에이전트 지시 대신 짧은 고정 시스템 프롬프트로 실행합니다.
- `stream: true`는 OpenAI SSE 형식과 `[DONE]`을 반환합니다. 응답 헤더를 먼저 보내고 CLI가 끝날 때까지 10초마다 keep-alive 주석을 보냅니다. 답변은 완성된 뒤 한 번에 전송하고, 중간에 오류가 나면 SSE 오류 이벤트로 알립니다. 클라이언트가 끊으면 돌던 CLI를 멈춥니다.
- `temperature`, `top_p`, `max_tokens`, `max_completion_tokens`, `stop`, `top_k`, `min_p`, `repetition_penalty`, `logit_bias`, `seed`, `user` 등 흔한 생성 필드와 모르는 필드는 오류 없이 **무시**합니다(실제 생성 설정은 각 CLI가 정합니다). 의미가 달라지는 `tools`, `tool_choice`, `functions`, `response_format`(text 제외), `n>1`은 400으로 거절합니다. 이미지, `/v1/responses`는 지원 범위 밖입니다.

## 안전 설정

- **Host·Origin 검사:** 루프백에 바인딩했을 때 `Host` 헤더가 `127.0.0.1`, `localhost`, `[::1]`(포트 일치)이 아니거나 `Origin`이 `--origin`과 다르면 403입니다. 웹페이지가 DNS rebinding으로 이 서버를 부르는 것을 막습니다.
- **인증:** 루프백 전용 기본 실행은 키가 없어도 됩니다. 루프백이 아닌 주소에 열거나 `--enable-codex`를 쓰려면 `CLI_BRIDGE_API_KEY`가 필요합니다.
- **Claude:** `--tools ""`로 내장 도구를 모두 끄고 `--permission-mode dontAsk`로 권한 요청은 자동 거부합니다. 매 요청 새 임시 폴더에서 실행합니다.
- **Codex:** 기본으로 꺼져 있습니다. `--sandbox read-only`는 파일 쓰기만 막고 읽기는 막지 못해서, 프롬프트에 따라 홈 폴더의 파일을 읽을 수 있기 때문입니다. 이 PC에는 codex가 설치돼 있지 않아 이 모델의 플래그는 실행해 확인하지 못했습니다.
- **환경 변수:** CLI에는 `PATH`, 사용자 폴더, 프록시·인증서 관련 변수와 `ANTHROPIC_*`, `CLAUDE_*`, `CODEX_*`, `OPENAI_*`만 넘깁니다. 그 밖의 변수(다른 서비스의 토큰 등)와 `CLI_BRIDGE_API_KEY`는 넘기지 않습니다.
- **프로세스:** 동시 실행 수를 제한하고, 시간 초과나 연결 끊김이 있으면 Windows에서도 하위 프로세스까지 종료합니다(`taskkill /T`). CLI 실행 파일은 시작할 때 한 번 찾아 고정하며 현재 폴더의 같은 이름 파일은 쓰지 않습니다. 오류 응답에 CLI의 stderr는 담지 않고 서버 콘솔에만 앞부분을 찍습니다(프롬프트는 찍지 않음).

## 시험

실제 CLI 없이 가짜 CLI로 동작을 확인합니다: `python -m unittest discover -s tests`
