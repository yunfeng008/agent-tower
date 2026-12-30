"""长语音超过 30 秒（GLM-ASR-2512 硬上限）自动静音谷底切片与分段转写测试。"""

from __future__ import annotations

import io
import json
import math
import struct
import unittest
import urllib.error
from unittest.mock import patch
import wave

from open_jarvis.voice import engine


def _make_pcm_wav(duration_sec: float, *, rate: int = 16000, quiet_at_secs: tuple[float, ...] = ()) -> bytes:
    """生成指定时长的 16kHz 单声道 16-bit WAV，并在指定时间点插入 0.4s 静音谷底。"""
    nframes = int(duration_sec * rate)
    samples = bytearray(nframes * 2)
    for i in range(nframes):
        t = i / rate
        in_quiet = any(abs(t - q) <= 0.2 for q in quiet_at_secs)
        val = 0 if in_quiet else int(6000 * math.sin(2 * math.pi * 440 * t))
        struct.pack_into("<h", samples, i * 2, val)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(samples))
    return buf.getvalue()


def _wav_duration(raw_wav: bytes) -> float:
    with wave.open(io.BytesIO(raw_wav), "rb") as wf:
        return wf.getnframes() / float(wf.getframerate() or 16000)


def _extract_wav_from_multipart(body: bytes) -> bytes:
    marker = b"Content-Type: audio/wav\r\n\r\n"
    start = body.index(marker) + len(marker)
    end = body.rindex(b"\r\n--")
    return body[start:end]


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestLongAudioChunking(unittest.TestCase):
    def test_65s_audio_is_chunked_under_30s_and_merged_in_order(self) -> None:
        # 构造 65 秒录音，在 24s 和 49s 处设置明显停顿
        wav_65s = _make_pcm_wav(65.0, quiet_at_secs=(24.0, 49.0))
        seen_durations: list[float] = []

        class _FakeOpener:
            def open(self, req, timeout=60):
                chunk_wav = _extract_wav_from_multipart(req.data)
                dur = _wav_duration(chunk_wav)
                seen_durations.append(dur)
                if dur > 30.0:
                    raise urllib.error.HTTPError(
                        req.full_url,
                        400,
                        "Bad Request",
                        hdrs=None,
                        fp=io.BytesIO(b'{"error":{"message":"audio duration exceeds 30s limit"}}'),
                    )
                idx = len(seen_durations)
                return _FakeResp({"text": f"第{idx}段内容({dur:.1f}s)"})

        cfg = {
            "mode": "cloud",
            "ai": {"api_base": "https://open.bigmodel.cn/api/paas/v4"},
            "voice": {"stt_provider": "openai_api", "stt_model": "glm-asr-2512"},
        }
        with patch("open_jarvis.voice.engine.get_api_key", return_value="dummy-key"):
            with patch("urllib.request.build_opener", return_value=_FakeOpener()):
                ok, text = engine._transcribe_via_openai_api(wav_65s, cfg)

        self.assertTrue(ok, f"期望长录音自动切片成功，实际报错: {text}")
        self.assertGreaterEqual(len(seen_durations), 3)
        self.assertTrue(all(d <= 28.0 for d in seen_durations), f"存在超过安全阈值的分段: {seen_durations}")
        self.assertAlmostEqual(sum(seen_durations), 65.0, delta=0.5)
        self.assertIn("第1段内容", text)
        self.assertIn("第3段内容", text)

    def test_short_10s_audio_sends_single_request(self) -> None:
        wav_10s = _make_pcm_wav(10.0)
        calls = []

        class _FakeOpener:
            def open(self, req, timeout=60):
                calls.append(_wav_duration(_extract_wav_from_multipart(req.data)))
                return _FakeResp({"text": "短句测试"})

        cfg = {
            "mode": "cloud",
            "ai": {"api_base": "https://open.bigmodel.cn/api/paas/v4"},
            "voice": {"stt_provider": "openai_api", "stt_model": "glm-asr-2512"},
        }
        with patch("open_jarvis.voice.engine.get_api_key", return_value="dummy-key"):
            with patch("urllib.request.build_opener", return_value=_FakeOpener()):
                ok, text = engine._transcribe_via_openai_api(wav_10s, cfg)

        self.assertTrue(ok)
        self.assertEqual(text, "短句测试")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
