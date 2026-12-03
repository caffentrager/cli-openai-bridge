@echo off
setlocal
title CLI OpenAI bridge (127.0.0.1:8765)
cd /d E:\llama\cli-openai-bridge
REM The API key is read from .api_key (not printed). The Charxcord bot uses the same value as BRIDGE_API_KEY in its .env.
REM Codex is enabled here: its read-only sandbox can still read local files, so keep the key private and the port on loopback.
if not exist .api_key (
  echo .api_key was not found in E:\llama\cli-openai-bridge. Create it first.
  pause
  exit /b 1
)
set /p CLI_BRIDGE_API_KEY=<.api_key
python server.py --enable-codex --port 8765
echo.
echo Bridge stopped.
pause
