"""语音合成（流式分句 edge-tts / macOS say 兜底）与本地 STT 转写适配。"""

from __future__ import annotations

import array
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave

from open_jarvis.config import get_api_key, get_data_dir, load_config, resolve_path


def tts_audio_dir() -> str:
    d = os.path.join(get_data_dir(), "tts_audio")
    os.makedirs(d, exist_ok=True)
    return d


def _cleanup_old(keep: int = 50) -> None:
    try:
        d = tts_audio_dir()
        files = sorted([os.path.join(d, f) for f in os.listdir(d) if f.endswith((".mp3", ".aiff"))], key=os.path.getmtime, reverse=True)
        for old in files[keep:]:
            os.remove(old)
    except Exception:
        pass


def _find_edge_tts() -> str:
    cfg = load_config()
    custom = resolve_path(str((cfg.get("voice") or {}).get("edge_tts_bin") or ""))
    if custom and os.path.isfile(custom):
        return custom
    return shutil.which("edge-tts") or ""


def pop_ready_sentence(buf: str, is_first: bool) -> tuple[str, str]:
    """从流式缓冲中切出适合立即合成的短句（首句抢跑，后续句合并提速）。"""
    hard_punc = "。！？!?\n；;"
    soft_punc = "，,、：:"
    min_hard = 4 if is_first else 36
    min_soft = 10 if is_first else 68
    for idx, ch in enumerate(buf):
        if ch in hard_punc and idx + 1 >= min_hard:
            return buf[: idx + 1].strip(), buf[idx + 1 :]
    for idx, ch in enumerate(buf):
        if ch in soft_punc and idx + 1 >= min_soft:
            return buf[: idx + 1].strip(), buf[idx + 1 :]
    return "", buf


def synthesize_tts(text: str) -> tuple[str, str]:
    """合成语音文件并返回 (文件名, 引擎名)；失败返回 ('', '')。"""
    clean = re.sub(r"[#*`_~>\[\]]+", "", (text or "")).strip()
    if not clean:
        return "", ""
    _cleanup_old()
    cfg = load_config()
    vcfg = cfg.get("voice") or {}
    voice = str(vcfg.get("tts_voice") or "zh-CN-YunxiNeural")
    rate = str(vcfg.get("tts_rate") or "+8%")
    fname = f"tts_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}.mp3"
    out_path = os.path.join(tts_audio_dir(), fname)

    edge_bin = _find_edge_tts()
    if edge_bin:
        try:
            p = subprocess.run(
                [edge_bin, "--voice", voice, f"--rate={rate}", "--text", clean[:600], "--write-media", out_path],
                capture_output=True, text=True, timeout=18, check=False,
            )
            if p.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 200:
                return fname, f"edge-tts({voice})"
        except Exception:
            pass

    if platform.system() == "Darwin" and vcfg.get("allow_mac_say_fallback", True):
        aiff_name = fname.replace(".mp3", ".aiff")
        aiff_path = os.path.join(tts_audio_dir(), aiff_name)
        try:
            p = subprocess.run(["/usr/bin/say", "-o", aiff_path, clean[:600]], capture_output=True, timeout=18, check=False)
            if p.returncode == 0 and os.path.isfile(aiff_path):
                return aiff_name, "macOS-say"
        except Exception:
            pass
    return "", ""


def is_stt_configured(cfg: dict | None = None) -> bool:
    """判断当前后端是否具备可用的服务端语音转写能力（本机声文或云端 OpenAI/GLM-ASR）。"""
    cfg = cfg or load_config()
    vcfg = cfg.get("voice") or {}
    provider = str(vcfg.get("stt_provider") or "none").strip().lower()
    if provider == "shengwen":
        return True
    if provider in ("openai_api", "auto"):
        return bool(get_api_key(cfg, kind="stt"))
    return False


def _wav_duration_sec(wav_bytes: bytes) -> float:
    """读取标准 WAV 字节流时长（秒）；非 WAV 或解析失败返回 0.0。"""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate() or 0
            if rate <= 0:
                return 0.0
            return wf.getnframes() / float(rate)
    except Exception:
        return 0.0


def _pack_wav_frames(pcm_bytes: bytes, *, nchannels: int, sampwidth: int, framerate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(nchannels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(framerate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _split_wav_for_asr(
    wav_bytes: bytes,
    *,
    max_chunk_sec: float = 26.0,
    target_chunk_sec: float = 24.0,
    search_window_sec: float = 3.0,
) -> list[bytes]:
    """将超过 26 秒的 PCM WAV 沿静音谷底自动切分为 <=26 秒的合法片段（规避 GLM-ASR-2512 30 秒硬上限）。"""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            if framerate <= 0 or nframes <= 0:
                return [wav_bytes]
            duration = nframes / float(framerate)
            if duration <= max_chunk_sec:
                return [wav_bytes]
            raw_pcm = wf.readframes(nframes)
    except Exception:
        return [wav_bytes]

    frame_bytes = nchannels * sampwidth
    max_frames = max(1, int(max_chunk_sec * framerate))
    target_frames = max(1, min(max_frames, int(target_chunk_sec * framerate)))
    win_frames = int(search_window_sec * framerate)
    min_chunk_frames = max(1, int(10.0 * framerate))
    # 100ms 能量检测步长（仅对标准单声道 16-bit PCM 启用静音谷底寻点，其他格式按固定时长切分）
    can_scan_energy = (nchannels == 1 and sampwidth == 2)
    step_frames = max(1, int(0.1 * framerate))
    pcm_samples = array.array("h")
    if can_scan_energy:
        pcm_samples.frombytes(raw_pcm[: nframes * 2])

    chunks: list[bytes] = []
    start = 0
    while start < nframes:
        remaining = nframes - start
        if remaining <= max_frames:
            end = nframes
        else:
            ideal_end = start + target_frames
            lo = max(start + min_chunk_frames, ideal_end - win_frames)
            hi = min(nframes, start + max_frames)
            if nframes - hi < int(3.0 * framerate) and (nframes - start) <= max_frames:
                end = nframes
            elif can_scan_energy and hi > lo + step_frames:
                best_pos = ideal_end
                best_energy = float("inf")
                pos = lo
                while pos + step_frames <= hi:
                    # 降采样每 4 个采样点算平均绝对振幅，100ms 仅需 ~400 次整数运算，毫秒级完成
                    seg = pcm_samples[pos : pos + step_frames : 4]
                    energy = sum(abs(v) for v in seg) / float(len(seg) or 1)
                    if energy < best_energy:
                        best_energy = energy
                        best_pos = pos + (step_frames // 2)
                    pos += step_frames
                end = min(hi, max(lo, best_pos))
            else:
                end = ideal_end

        seg_pcm = raw_pcm[start * frame_bytes : end * frame_bytes]
        if seg_pcm:
            chunks.append(
                _pack_wav_frames(
                    seg_pcm,
                    nchannels=nchannels,
                    sampwidth=sampwidth,
                    framerate=framerate,
                )
            )
        start = end
    return chunks or [wav_bytes]


def _transcribe_single_via_openai_api(
    wav_bytes: bytes,
    *,
    url: str,
    model: str,
    key: str,
    filename: str = "voice.wav",
    content_type: str = "audio/wav",
) -> tuple[bool, str]:
    """执行单段音频的 OpenAI 兼容 /audio/transcriptions 请求。"""
    boundary = f"----ojstt{uuid.uuid4().hex}"
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'.encode("utf-8"),
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8"),
        f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"),
        wav_bytes,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "Open-Jarvis/0.1",
        },
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        txt = str(data.get("text") or "").strip()
        return (True, txt) if txt else (False, "没听清您说的内容，请靠近麦克风再试一次。")
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace")[:200]
        return False, f"云端语音识别被拒（HTTP {exc.code}）：{raw_err}"
    except Exception as exc:
        return False, f"云端语音识别异常：{exc}"


def _transcribe_via_openai_api(wav_bytes: bytes, cfg: dict, *, filename: str = "voice.wav", content_type: str = "audio/wav") -> tuple[bool, str]:
    """调用 OpenAI 兼容 /audio/transcriptions 接口（支持智谱 glm-asr-2512 / OpenAI Whisper / Groq）。

    当音频时长超过 26 秒时，自动沿静音谷底切片并发分段转写再按序拼接，彻底规避 GLM-ASR-2512 30 秒单段硬上限。
    """
    vcfg = cfg.get("voice") or {}
    ai = cfg.get("ai") or {}
    api_base = str(vcfg.get("stt_api_base") or ai.get("api_base") or "").strip().rstrip("/")
    model = str(vcfg.get("stt_model") or "glm-asr-2512").strip()
    key = get_api_key(cfg, kind="stt")
    if not api_base or not key:
        return False, "未配置云端语音识别 API Key 或端点。"

    url = api_base if api_base.endswith("/audio/transcriptions") else (api_base + "/audio/transcriptions")
    max_chunk_sec = float(vcfg.get("stt_max_chunk_sec") or 26.0)
    chunks = _split_wav_for_asr(wav_bytes, max_chunk_sec=max(10.0, min(28.0, max_chunk_sec)))
    if len(chunks) == 1:
        return _transcribe_single_via_openai_api(
            chunks[0], url=url, model=model, key=key, filename=filename, content_type=content_type
        )

    # 多段长语音并发转写（上限 3 并发避免触发限流），严格按原始片段顺序拼接
    results: list[tuple[bool, str]] = [(False, "")] * len(chunks)

    def _run_one(idx: int, seg: bytes) -> tuple[int, bool, str]:
        ok_seg, txt_seg = _transcribe_single_via_openai_api(
            seg,
            url=url,
            model=model,
            key=key,
            filename=f"voice_part_{idx + 1}.wav",
            content_type="audio/wav",
        )
        return idx, ok_seg, txt_seg

    with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as pool:
        futs = [pool.submit(_run_one, i, seg) for i, seg in enumerate(chunks)]
        for fut in futs:
            idx, ok_seg, txt_seg = fut.result()
            results[idx] = (ok_seg, txt_seg)

    texts = [txt for ok_seg, txt in results if ok_seg and txt.strip()]
    if texts:
        return True, " ".join(texts).strip()
    first_err = next((err for ok_seg, err in results if not ok_seg and err), "长语音分段转写失败。")
    return False, first_err


def _transcribe_via_shengwen(wav_bytes: bytes, port: int) -> tuple[bool, str]:
    boundary = f"----oj{uuid.uuid4().hex}"
    payload = b"".join([
        f"--{boundary}\r\n".encode(), b'Content-Disposition: form-data; name="domain"\r\n\r\ngeneral\r\n',
        f"--{boundary}\r\n".encode(), b'Content-Disposition: form-data; name="file"; filename="voice.wav"\r\n',
        b"Content-Type: audio/wav\r\n\r\n", wav_bytes, f"\r\n--{boundary}--\r\n".encode(),
    ])
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/jobs", data=payload, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
    try:
        with opener.open(req, timeout=30) as resp:
            job_id = str(json.load(resp)["id"])
    except Exception as exc:
        return False, f"声文转写服务(端口{port})未响应：{exc}"

    t0 = time.time()
    deadline = t0 + 240
    while time.time() < deadline:
        time.sleep(0.15 if (time.time() - t0) < 12 else 0.4)
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/jobs/{job_id}", timeout=10) as r:
                st = json.load(r)
        except Exception:
            continue
        if st.get("status") == "done":
            with opener.open(f"http://127.0.0.1:{port}/api/jobs/{job_id}/download/txt", timeout=20) as r:
                raw_txt = r.read().decode("utf-8", errors="replace")
            lines = [re.sub(r"^讲话人\d+\s*[0-9:\.]*\s*", "", ln.strip()).strip() for ln in raw_txt.splitlines()]
            plain = " ".join(x for x in lines if x).strip()
            return (True, plain) if plain else (False, "没听清您说的内容。")
        if st.get("status") == "failed":
            return False, f"转写失败：{st.get('error', '')}"
    return False, "语音转写超时。"


def _transcribe_via_mac_bridge(wav_bytes: bytes, cfg: dict) -> tuple[bool, str]:
    """云端模式优先通过 Tailscale 桥接调用 Mac 本机免费「声文」；Mac 离线时 1.5s 内快速返回供云端兜底。"""
    if str(cfg.get("mode") or "") != "cloud":
        return False, "非云端模式"
    vcfg = cfg.get("voice") or {}
    if not bool(vcfg.get("prefer_mac_shengwen", True)):
        return False, "已关闭优先走 Mac 声文"
    br = cfg.get("cloud_bridge") or {}
    base = str(br.get("mac_hub_url") or "").strip().rstrip("/")
    if not br.get("enabled") or not base:
        return False, "未启用 Mac 桥接"

    # 1. 超短 TCP 探测（<=1.5s），Mac 关机/休眠时立即判定离线，避免拖慢手机语音交互
    probe_sec = min(float(br.get("probe_timeout_sec") or 1.5), 2.0)
    try:
        parsed = urllib.parse.urlparse(base)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if not host:
            return False, "Mac 桥接地址无效"
        with socket.create_connection((host, port), timeout=probe_sec):
            pass
    except Exception:
        return False, "Mac 离线或不可达"

    # 2. 发送已转码的 16kHz WAV 到 Mac /api/jarvis/transcribe?ext=.wav&local_only=1（仅走声文，不在 Mac 端重复调云端）
    headers = {"Content-Type": "audio/wav", "User-Agent": "Open-Jarvis-Bridge/0.1"}
    tok = str(br.get("bridge_token") or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(
        f"{base}/api/jarvis/transcribe?ext=.wav&local_only=1",
        data=wav_bytes,
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    audio_dur = _wav_duration_sec(wav_bytes)
    bridge_timeout = max(60, min(240, int(audio_dur * 1.5 + 45)))
    try:
        with opener.open(req, timeout=bridge_timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        if data.get("ok") and str(data.get("transcript") or "").strip():
            return True, str(data["transcript"]).strip()
        return False, str(data.get("error") or "Mac 声文未返回文字")
    except Exception as exc:
        return False, f"Mac 声文桥接异常：{exc}"


def transcribe_audio_bytes(
    audio_bytes: bytes,
    ext: str = ".webm",
    *,
    local_only: bool = False,
    prefer_mac: bool = True,
) -> tuple[bool, str]:
    """统一语音转写入口：云端支持按场景优先桥接 Mac 声文（素材/语音输入）或直走低延迟云端 GLM-ASR（实时通话）。"""
    cfg = load_config()
    vcfg = cfg.get("voice") or {}
    provider = str(vcfg.get("stt_provider") or "none").strip().lower()
    if provider not in ("shengwen", "openai_api", "auto"):
        return False, "当前未开启语音转写服务（请打开「极速识别」或配置 voice.stt_provider=openai_api/shengwen）。"
    if not audio_bytes or len(audio_bytes) < 500:
        return False, "录音过短，请靠近麦克风再试一次。"

    norm_ext = ext if ext.startswith(".") else f".{ext}"
    with tempfile.TemporaryDirectory(prefix="openjarvis_stt_") as td:
        src = os.path.join(td, "in" + norm_ext)
        wav = os.path.join(td, "out_16k.wav")
        with open(src, "wb") as sf:
            sf.write(audio_bytes)

        ffmpeg = "/opt/homebrew/bin/ffmpeg" if os.path.isfile("/opt/homebrew/bin/ffmpeg") else (shutil.which("ffmpeg") or "")
        if norm_ext.lower() == ".wav" and (local_only or not ffmpeg):
            wav_bytes = audio_bytes
        else:
            if not ffmpeg:
                return False, "服务端未安装 ffmpeg，无法转码浏览器音频（请在服务器执行 apt install ffmpeg）。"
            conv = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", src, "-ar", "16000", "-ac", "1", wav], capture_output=True, text=True, timeout=60, check=False)
            if conv.returncode != 0 or not os.path.isfile(wav):
                return False, f"音频转码失败：{(conv.stderr or '')[:120]}"
            with open(wav, "rb") as wf:
                wav_bytes = wf.read()

        if provider == "openai_api":
            if not local_only and prefer_mac:
                ok_mac, mac_txt = _transcribe_via_mac_bridge(wav_bytes, cfg)
                if ok_mac:
                    return True, mac_txt
            return _transcribe_via_openai_api(wav_bytes, cfg)

        port = int(vcfg.get("shengwen_port") or 8765)
        ok, txt_or_err = _transcribe_via_shengwen(wav_bytes, port)
        if ok:
            return True, txt_or_err
        # local_only=True（来自云端桥接调用）时直接返回失败，由云端使用独立 STT Key 兜底
        if not local_only and (provider == "auto" or "未响应" in txt_or_err) and get_api_key(cfg, kind="stt"):
            return _transcribe_via_openai_api(wav_bytes, cfg)
        return False, txt_or_err
