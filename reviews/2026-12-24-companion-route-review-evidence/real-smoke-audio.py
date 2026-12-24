"""陪伴线路准入复审：原生音频最小烟测（手动执行，消耗少量真实额度）。

合成 1 秒 440Hz 提示音放进隔离数据目录的 uploads，按完整权限（原两人）与隔离陪伴两种模式各发一次，
确认共享底层的执行前拦截不会误杀原生音频输入。数据目录同 real-smoke.py 一样强制隔离。
用法：.venv\\Scripts\\python.exe reviews\\2026-12-24-companion-route-review-evidence\\real-smoke-audio.py <输出.json>
"""
import asyncio
import json
import math
import os
import struct
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORK = Path(tempfile.mkdtemp(prefix="cra-audio-", dir=r"D:\Temp" if Path(r"D:\Temp").is_dir() else None))
os.environ["AIONSHOME_DATA_DIR"] = str(WORK / "data")
sys.path.insert(0, str(ROOT / "aion-chat"))
os.chdir(ROOT / "aion-chat")
_MAIN_LIVE = Path(os.environ.get("AIONSHOME_SMOKE_MAIN_REPO", r"D:\AionsHome")) / "aion-chat" / "data"
(WORK / "data").mkdir()
if (_MAIN_LIVE / "antigravity_models.json").is_file():
    (WORK / "data" / "antigravity_models.json").write_bytes((_MAIN_LIVE / "antigravity_models.json").read_bytes())

import config  # noqa: E402

assert Path(config.DATA_DIR).resolve().is_relative_to(WORK), config.DATA_DIR
assert Path(config.DB_PATH).resolve().is_relative_to(WORK), config.DB_PATH
import ai_providers  # noqa: E402
import antigravity_acp  # noqa: E402
import codex_app_server  # noqa: E402

_main_codex = Path(r"D:\AionsHome\Connor-Codex\node_modules\@openai\codex\bin\codex.js")
if not ai_providers.get_codex_script() and _main_codex.is_file():
    ai_providers._CODEX_SCRIPT = str(_main_codex)


def _tone(path: Path):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 16000)))
                                 for i in range(16000)))


async def _say(route, meta):
    msgs = [{"role": "user", "content": "这是一段测试录音，用一句话说说你听到了什么声音。",
             "attachments": [{"type": "voice", "url": "/uploads/smoke-tone.wav"}]}]
    started, chunks, errors = time.monotonic(), [], []

    async def run():
        async for chunk in ai_providers.stream_ai(msgs, route, meta=meta, include_device_context=False):
            if isinstance(chunk, str) and not chunk.startswith(ai_providers.CLI_STATUS_PREFIX):
                chunks.append(chunk)

    try:
        await asyncio.wait_for(run(), 180)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{type(exc).__name__}: {str(exc)[:300]}")
    return {"ms": round((time.monotonic() - started) * 1000), "reply": "".join(chunks).strip()[:300], "errors": errors}


async def main():
    _tone(Path(config.UPLOADS_DIR) / "smoke-tone.wav")
    report = {}
    routes = {"codex_astra": "Codex-6.3-Astra", "agy_neon": "AGY ACP · Gemini Neon"}
    try:
        for name, route in routes.items():
            if route not in config.MODELS:
                report[name] = {"route": route, "skipped": "未登记"}
                continue
            report[name] = {
                "route": route,
                "audio_capable": bool(config.MODELS[route].get("audio")) or ai_providers.antigravity_model_supports_audio(
                    config.MODELS[route].get("model")),
                "full_mode": await _say(route, {"reasoning_effort": "low"}),
                "isolated": await _say(route, {"reasoning_effort": "low", "_isolated_companion": True}),
            }
    finally:
        await codex_app_server.close_codex_sessions()
        await antigravity_acp.close_sessions()
    Path(sys.argv[1]).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
