"""Phase 3 Full-Duplex Voice & Chat Interrupt Pipeline (Local VAD, ASR, PCM playback, DuplexGUI barge-in)."""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import io
import math
import threading
import time
from typing import Callable, Protocol
import wave

import httpx
import numpy as np

from hyperdive.protocol import AbortEvent, AbortReason, EpochClock

PCM_INPUT_RATE = 16_000
PCM_OUTPUT_RATE = 24_000
PCM_FRAME_MS = 20
PCM_FRAME_SAMPLES = (PCM_INPUT_RATE * PCM_FRAME_MS) // 1000  # 320 samples
PCM_FRAME_BYTES = PCM_FRAME_SAMPLES * 2  # 640 bytes (16-bit mono LE)


@dataclass(frozen=True, slots=True)
class VadResult:
    """Output of a single 20ms frame VAD pass."""

    is_speech: bool
    speech_started: bool
    speech_ended: bool
    rms: float
    zcr: float
    elapsed_ms: float


class LocalVad:
    """Sub-millisecond pure-NumPy adaptive RMS + zero-crossing VAD for 16kHz 16-bit mono PCM."""

    def __init__(
        self,
        *,
        rms_threshold: float = 0.025,
        burst_multiplier: float = 2.8,
        onset_frames: int = 2,
        hangover_frames: int = 15,
        min_zcr: float = 0.01,
        max_zcr: float = 0.45,
    ) -> None:
        self._base_thresh = float(rms_threshold)
        self._burst_mult = float(burst_multiplier)
        self._onset_frames = max(1, int(onset_frames))
        self._hangover_frames = max(1, int(hangover_frames))
        self._min_zcr = float(min_zcr)
        self._max_zcr = float(max_zcr)

        self._noise_floor = rms_threshold * 0.35
        self._in_speech = False
        self._speech_streak = 0
        self._silence_streak = 0

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def reset(self) -> None:
        self._in_speech = False
        self._speech_streak = 0
        self._silence_streak = 0

    def process_frame(self, pcm_bytes: bytes) -> VadResult:
        t0 = time.perf_counter()
        if not pcm_bytes or len(pcm_bytes) < 4:
            return VadResult(False, False, False, 0.0, 0.0, (time.perf_counter() - t0) * 1000.0)

        raw = np.frombuffer(pcm_bytes, dtype=np.int16)
        n = raw.size
        f64 = raw.astype(np.float64)
        rms = math.sqrt(float(np.dot(f64, f64)) / n) / 32768.0
        signs = raw >= 0
        zcr = float(np.count_nonzero(signs[1:] != signs[:-1])) / (n - 1) if n > 1 else 0.0

        dynamic_thresh = max(self._base_thresh, self._noise_floor * 2.4)
        voice_like = rms >= dynamic_thresh and (self._min_zcr <= zcr <= self._max_zcr)
        strong_burst = rms >= (dynamic_thresh * self._burst_mult) and (self._min_zcr <= zcr <= self._max_zcr)

        speech_started = False
        speech_ended = False

        if voice_like:
            self._silence_streak = 0
            self._speech_streak += 1
            if not self._in_speech and (strong_burst or self._speech_streak >= self._onset_frames):
                self._in_speech = True
                speech_started = True
        else:
            # Track ambient noise floor gently during silence.
            self._noise_floor = (0.94 * self._noise_floor) + (0.06 * rms)
            self._speech_streak = 0
            if self._in_speech:
                self._silence_streak += 1
                if self._silence_streak >= self._hangover_frames:
                    self._in_speech = False
                    self._silence_streak = 0
                    speech_ended = True

        return VadResult(
            is_speech=self._in_speech,
            speech_started=speech_started,
            speech_ended=speech_ended,
            rms=rms,
            zcr=zcr,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )


class PcmPlaybackQueue:
    """Thread-safe 24kHz PCM audio output queue with instant barge-in flush."""

    def __init__(self, on_clear: Callable[[], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._chunks: deque[bytes] = deque()
        self._on_clear = on_clear
        self._flush_count = 0

    @property
    def buffered_bytes(self) -> int:
        with self._lock:
            return sum(len(c) for c in self._chunks)

    @property
    def flush_count(self) -> int:
        with self._lock:
            return self._flush_count

    def enqueue(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        with self._lock:
            self._chunks.append(pcm_bytes)

    def pop(self) -> bytes | None:
        with self._lock:
            return self._chunks.popleft() if self._chunks else None

    def clear(self) -> int:
        with self._lock:
            dropped = len(self._chunks)
            self._chunks.clear()
            self._flush_count += 1
        if self._on_clear is not None:
            self._on_clear()
        return dropped


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_char_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


class WinMmPcmPlayer:
    """Zero-dependency Windows winmm.dll PCM audio output with <2ms waveOutReset barge-in."""

    WAVE_MAPPER = 0xFFFFFFFF
    WAVE_FORMAT_PCM = 1

    def __init__(self, sample_rate: int = PCM_OUTPUT_RATE, channels: int = 1) -> None:
        self._winmm = ctypes.WinDLL("winmm")
        self._winmm.waveOutOpen.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.UINT,
            ctypes.POINTER(_WAVEFORMATEX),
            ctypes.c_size_t,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        self._winmm.waveOutOpen.restype = wintypes.UINT
        self._winmm.waveOutPrepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
        self._winmm.waveOutPrepareHeader.restype = wintypes.UINT
        self._winmm.waveOutUnprepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
        self._winmm.waveOutUnprepareHeader.restype = wintypes.UINT
        self._winmm.waveOutWrite.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
        self._winmm.waveOutWrite.restype = wintypes.UINT
        self._winmm.waveOutReset.argtypes = [wintypes.HANDLE]
        self._winmm.waveOutReset.restype = wintypes.UINT
        self._winmm.waveOutClose.argtypes = [wintypes.HANDLE]
        self._winmm.waveOutClose.restype = wintypes.UINT

        self._handle = wintypes.HANDLE()
        wfx = _WAVEFORMATEX(
            wFormatTag=self.WAVE_FORMAT_PCM,
            nChannels=channels,
            nSamplesPerSec=sample_rate,
            nAvgBytesPerSec=sample_rate * channels * 2,
            nBlockAlign=channels * 2,
            wBitsPerSample=16,
            cbSize=0,
        )
        res = int(self._winmm.waveOutOpen(ctypes.byref(self._handle), self.WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0))
        if res != 0:
            raise OSError(f"waveOutOpen failed with code {res}")
        self._lock = threading.Lock()
        self._active_headers: list[tuple[bytes, _WAVEHDR]] = []
        self._last_play_ts: float = 0.0

    @property
    def is_speaking(self) -> bool:
        return (time.perf_counter() - self._last_play_ts) < 0.35

    def play_chunk(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes or not self._handle:
            return
        with self._lock:
            self._reap_finished()
            hdr = _WAVEHDR()
            hdr.lpData = ctypes.c_char_p(pcm_bytes)
            hdr.dwBufferLength = len(pcm_bytes)
            self._winmm.waveOutPrepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._winmm.waveOutWrite(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._active_headers.append((pcm_bytes, hdr))
            self._last_play_ts = time.perf_counter()

    def _reap_finished(self) -> None:
        WHDR_DONE = 0x00000001
        remaining: list[tuple[bytes, _WAVEHDR]] = []
        for buf, hdr in self._active_headers:
            if hdr.dwFlags & WHDR_DONE:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            else:
                remaining.append((buf, hdr))
        self._active_headers = remaining

    def reset(self) -> None:
        with self._lock:
            self._last_play_ts = 0.0
            if self._handle:
                self._winmm.waveOutReset(self._handle)
                self._reap_finished()

    def close(self) -> None:
        with self._lock:
            self._last_play_ts = 0.0
            if self._handle:
                self._winmm.waveOutReset(self._handle)
                for _buf, hdr in self._active_headers:
                    self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                self._active_headers.clear()
                self._winmm.waveOutClose(self._handle)
                self._handle = wintypes.HANDLE()


class WinMmMicRecorder:
    """Zero-dependency Windows winmm.dll 16kHz 16-bit mono PCM microphone streamer.

    Uses CALLBACK_EVENT + WaitForSingleObject on a dedicated Python thread (never calls
    WinMM inside a C callback) with an 8-buffer ring for glitch-free full-duplex voice.
    """

    WAVE_MAPPER = 0xFFFFFFFF
    WAVE_FORMAT_PCM = 1
    CALLBACK_EVENT = 0x00050000
    WHDR_DONE = 0x00000001

    def __init__(
        self,
        *,
        on_chunk: Callable[[bytes, float], None],
        sample_rate: int = PCM_INPUT_RATE,
        channels: int = 1,
        chunk_ms: int = 40,
        ring_buffers: int = 8,
    ) -> None:
        self._on_chunk = on_chunk
        self._sample_rate = sample_rate
        self._channels = channels
        self._chunk_bytes = int((sample_rate * chunk_ms) // 1000) * channels * 2
        self._ring_count = max(4, ring_buffers)

        self._winmm = ctypes.WinDLL("winmm", use_last_error=True)
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        self._winmm.waveInGetNumDevs.argtypes = []
        self._winmm.waveInGetNumDevs.restype = wintypes.UINT
        self._winmm.waveInOpen.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.UINT,
            ctypes.POINTER(_WAVEFORMATEX),
            ctypes.c_size_t,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        self._winmm.waveInOpen.restype = wintypes.UINT
        self._winmm.waveInPrepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
        self._winmm.waveInPrepareHeader.restype = wintypes.UINT
        self._winmm.waveInUnprepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
        self._winmm.waveInUnprepareHeader.restype = wintypes.UINT
        self._winmm.waveInAddBuffer.argtypes = [wintypes.HANDLE, ctypes.POINTER(_WAVEHDR), wintypes.UINT]
        self._winmm.waveInAddBuffer.restype = wintypes.UINT
        self._winmm.waveInStart.argtypes = [wintypes.HANDLE]
        self._winmm.waveInStart.restype = wintypes.UINT
        self._winmm.waveInStop.argtypes = [wintypes.HANDLE]
        self._winmm.waveInStop.restype = wintypes.UINT
        self._winmm.waveInReset.argtypes = [wintypes.HANDLE]
        self._winmm.waveInReset.restype = wintypes.UINT
        self._winmm.waveInClose.argtypes = [wintypes.HANDLE]
        self._winmm.waveInClose.restype = wintypes.UINT

        self._k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        self._k32.CreateEventW.restype = wintypes.HANDLE
        self._k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._k32.WaitForSingleObject.restype = wintypes.DWORD
        self._k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32.CloseHandle.restype = wintypes.BOOL

        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._handle = wintypes.HANDLE()
        self._event_handle = wintypes.HANDLE()
        self._buffers: list[tuple[ctypes.Array[ctypes.c_char], _WAVEHDR]] = []
        self._recording = False
        self._level: float = 0.0
        self._chunks_captured: int = 0

    @classmethod
    def input_device_count(cls) -> int:
        try:
            w = ctypes.WinDLL("winmm")
            return int(w.waveInGetNumDevs())
        except Exception:
            return 0

    @property
    def recording(self) -> bool:
        with self._lock:
            return self._recording

    @property
    def level(self) -> int:
        return int(min(100, round(self._level * 400.0)))

    @property
    def chunks_captured(self) -> int:
        return self._chunks_captured

    def start(self) -> None:
        with self._lock:
            if self._recording:
                return
            if int(self._winmm.waveInGetNumDevs()) <= 0:
                raise RuntimeError("No Windows microphone input device detected.")

            ev = self._k32.CreateEventW(None, False, False, None)
            if not ev:
                raise OSError(f"CreateEventW failed: {ctypes.get_last_error()}")
            self._event_handle = wintypes.HANDLE(ev)

            wfx = _WAVEFORMATEX(
                wFormatTag=self.WAVE_FORMAT_PCM,
                nChannels=self._channels,
                nSamplesPerSec=self._sample_rate,
                nAvgBytesPerSec=self._sample_rate * self._channels * 2,
                nBlockAlign=self._channels * 2,
                wBitsPerSample=16,
                cbSize=0,
            )
            handle = wintypes.HANDLE()
            res = int(
                self._winmm.waveInOpen(
                    ctypes.byref(handle),
                    self.WAVE_MAPPER,
                    ctypes.byref(wfx),
                    ctypes.c_size_t(ev),
                    0,
                    self.CALLBACK_EVENT,
                )
            )
            if res != 0:
                self._k32.CloseHandle(self._event_handle)
                self._event_handle = wintypes.HANDLE()
                raise OSError(f"waveInOpen failed with code {res}")

            self._handle = handle
            self._buffers = []
            for _ in range(self._ring_count):
                buf = ctypes.create_string_buffer(self._chunk_bytes)
                hdr = _WAVEHDR()
                hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
                hdr.dwBufferLength = self._chunk_bytes
                self._winmm.waveInPrepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                self._winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                self._buffers.append((buf, hdr))

            res_start = int(self._winmm.waveInStart(self._handle))
            if res_start != 0:
                self._cleanup_handles()
                raise OSError(f"waveInStart failed with code {res_start}")

            self._stop_ev.clear()
            self._chunks_captured = 0
            self._level = 0.0
            self._recording = True
            self._thread = threading.Thread(target=self._capture_loop, name="hyperdive-mic-in", daemon=True)
            self._thread.start()

    def _capture_loop(self) -> None:
        while not self._stop_ev.is_set():
            self._k32.WaitForSingleObject(self._event_handle, 80)
            if self._stop_ev.is_set():
                break
            for buf, hdr in self._buffers:
                if hdr.dwFlags & self.WHDR_DONE:
                    nbytes = int(hdr.dwBytesRecorded)
                    pcm = bytes(buf.raw[:nbytes]) if nbytes > 0 else b""
                    if not self._stop_ev.is_set():
                        hdr.dwFlags &= ~self.WHDR_DONE
                        hdr.dwBytesRecorded = 0
                        self._winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    if pcm:
                        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
                        rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
                        self._level = rms
                        self._chunks_captured += 1
                        try:
                            self._on_chunk(pcm, rms)
                        except Exception:
                            pass

    def _cleanup_handles(self) -> None:
        if self._handle:
            try:
                self._winmm.waveInStop(self._handle)
            except Exception:
                pass
            try:
                self._winmm.waveInReset(self._handle)
            except Exception:
                pass
            for _buf, hdr in self._buffers:
                try:
                    self._winmm.waveInUnprepareHeader(self._handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                except Exception:
                    pass
            try:
                self._winmm.waveInClose(self._handle)
            except Exception:
                pass
            self._handle = wintypes.HANDLE()
        self._buffers.clear()
        if self._event_handle:
            try:
                self._k32.CloseHandle(self._event_handle)
            except Exception:
                pass
            self._event_handle = wintypes.HANDLE()

    def stop(self) -> None:
        with self._lock:
            if not self._recording:
                return
            self._recording = False
            self._stop_ev.set()
            if self._handle:
                try:
                    self._winmm.waveInReset(self._handle)
                except Exception:
                    pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        with self._lock:
            self._cleanup_handles()
            self._level = 0.0


class AsrBackend(Protocol):
    """Pluggable ASR backend turning 16kHz 16-bit mono PCM into text."""

    def transcribe(self, pcm_16k_mono: bytes) -> str: ...


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = PCM_INPUT_RATE) -> bytes:
    """Wrap raw 16-bit mono PCM in an in-memory WAV header (zero disk I/O)."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class WhisperHttpAsr:
    """Fast HTTP Whisper transcription backend (Groq whisper-large-v3-turbo / OpenAI / local Whisper)."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/audio/transcriptions"
        self._model = model
        self._api_key = api_key
        self._client = httpx.Client(timeout=15.0, transport=transport)

    def transcribe(self, pcm_16k_mono: bytes) -> str:
        wav_data = pcm_to_wav_bytes(pcm_16k_mono, PCM_INPUT_RATE)
        headers: dict[str, str] = {}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        resp = self._client.post(
            self._url,
            headers=headers,
            data={"model": self._model},
            files={"file": ("utterance.wav", wav_data, "audio/wav")},
        )
        resp.raise_for_status()
        payload = resp.json()
        return str(payload.get("text", "")).strip()

    def close(self) -> None:
        self._client.close()


class SherpaOnnxSenseVoiceAsr:
    """Optional offline SenseVoice-Small ASR via sherpa-onnx (zero cloud latency when installed)."""

    def __init__(self, model_dir: str) -> None:
        try:
            import sherpa_onnx  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Local SenseVoice-Small ASR requires `sherpa-onnx` and SenseVoice model files."
            ) from exc
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=f"{model_dir}/model.int8.onnx",
            tokens=f"{model_dir}/tokens.txt",
            use_itn=True,
        )

    def transcribe(self, pcm_16k_mono: bytes) -> str:
        samples = np.frombuffer(pcm_16k_mono, dtype=np.int16).astype(np.float32) / 32768.0
        stream = self._recognizer.create_stream()
        stream.accept_waveform(PCM_INPUT_RATE, samples)
        self._recognizer.decode_stream(stream)
        return str(stream.result.text).strip()


@dataclass(slots=True)
class VoiceFrameEvent:
    vad: VadResult
    barge_in_event: AbortEvent | None = None
    barge_in_latency_ms: float | None = None
    transcript: str | None = None


class FullDuplexVoiceController:
    """DuplexGUI-grade full-duplex barge-in controller supporting BOTH voice and chat interrupts."""

    def __init__(
        self,
        epoch_clock: EpochClock,
        *,
        vad: LocalVad | None = None,
        playback: PcmPlaybackQueue | None = None,
        asr: AsrBackend | None = None,
        on_barge_in: Callable[[AbortEvent], None] | None = None,
        on_utterance: Callable[[str], None] | None = None,
    ) -> None:
        self._clock = epoch_clock
        self.vad = vad or LocalVad()
        self.playback = playback or PcmPlaybackQueue()
        self._asr = asr
        self._on_barge_in = on_barge_in
        self._on_utterance = on_utterance
        self._utterance_buf = bytearray()
        self._barge_in_armed = True

    def set_barge_in_enabled(self, enabled: bool) -> None:
        self._barge_in_armed = bool(enabled)

    def submit_chat_message(self, text: str, *, interrupt_active: bool = True) -> AbortEvent | None:
        """Accept a chat message cleanly without requiring a microphone (with optional barge-in)."""
        clean = text.strip()
        if not clean:
            return None
        abort_evt: AbortEvent | None = None
        if interrupt_active:
            self.playback.clear()
            abort_evt = self._clock.bump(AbortReason.USER_VOICE, details=f"chat interrupt: {clean[:48]}")
            if self._on_barge_in is not None:
                self._on_barge_in(abort_evt)
        if self._on_utterance is not None:
            self._on_utterance(clean)
        return abort_evt

    def feed_pcm(self, pcm_frame: bytes) -> VoiceFrameEvent:
        """Feed one 16kHz 16-bit mono PCM frame; bumps EpochClock in <1ms on speech barge-in."""
        vad_res = self.vad.process_frame(pcm_frame)
        barge_evt: AbortEvent | None = None
        barge_ms: float | None = None
        transcript: str | None = None

        if vad_res.speech_started:
            self._utterance_buf.clear()
            if self._barge_in_armed:
                t_start = time.perf_counter_ns()
                self.playback.clear()
                barge_evt = self._clock.bump(
                    AbortReason.USER_VOICE,
                    details="voice speech onset barge-in",
                    triggered_perf_ns=t_start,
                )
                if self._on_barge_in is not None:
                    self._on_barge_in(barge_evt)
                barge_ms = (time.perf_counter_ns() - t_start) / 1_000_000.0

        if vad_res.is_speech:
            self._utterance_buf.extend(pcm_frame)

        if vad_res.speech_ended and self._utterance_buf:
            pcm_utterance = bytes(self._utterance_buf)
            self._utterance_buf.clear()
            if self._asr is not None:
                transcript = self._asr.transcribe(pcm_utterance)
                if transcript and self._on_utterance is not None:
                    self._on_utterance(transcript)

        return VoiceFrameEvent(
            vad=vad_res,
            barge_in_event=barge_evt,
            barge_in_latency_ms=barge_ms,
            transcript=transcript,
        )


_PTT_USER32 = ctypes.WinDLL("user32", use_last_error=True)
_PTT_USER32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_PTT_USER32.GetAsyncKeyState.restype = ctypes.c_short
VK_RCONTROL = 0xA3
VK_F9 = 0x78


def is_ptt_key_down() -> bool:
    """Return True while the user is holding Right Ctrl or F9 (zero-hook Win32 poll)."""
    try:
        return bool(
            (_PTT_USER32.GetAsyncKeyState(VK_RCONTROL) & 0x8000)
            or (_PTT_USER32.GetAsyncKeyState(VK_F9) & 0x8000)
        )
    except Exception:
        return False


class VoiceMicGate:
    """Adaptive LocalVad + pre-roll ring gate that blocks room/YouTube/keyboard bleed from Live WS.

    - In hands-free mode: buffers the last `pre_roll_chunks` (240ms) and ONLY starts streaming
      once `LocalVad` detects sustained human-voice speech (`onset_frames=3` = 120ms, voice ZCR
      band, adaptive noise floor). Drops brief clicks/static completely and calls `on_speech_end()`
      when trailing silence completes.
    - In Push-to-Talk (`ptt=True`) mode: streams audio ONLY while `is_ptt_down()` is True (0.0%
      speaker bleed even with loud YouTube/games on laptop speakers!).
    """

    def __init__(
        self,
        *,
        on_send_pcm: Callable[[bytes], Any],
        on_speech_end: Callable[[], Any] | None = None,
        is_ai_speaking: Callable[[], bool] | None = None,
        ptt: bool = False,
        is_ptt_down: Callable[[], bool] | None = None,
        rms_threshold: float = 0.032,
        onset_frames: int = 3,
        hangover_frames: int = 12,
        pre_roll_chunks: int = 6,
        echo_barge_rms: float = 0.085,
    ) -> None:
        self._on_send_pcm = on_send_pcm
        self._on_speech_end = on_speech_end
        self._is_ai_speaking = is_ai_speaking
        self._ptt = bool(ptt)
        self._is_ptt_down = is_ptt_down or is_ptt_key_down
        self._echo_barge_rms = float(echo_barge_rms)
        self.vad = LocalVad(
            rms_threshold=rms_threshold,
            burst_multiplier=2.6,
            onset_frames=onset_frames,
            hangover_frames=hangover_frames,
            min_zcr=0.015,
            max_zcr=0.40,
        )
        self._pre_roll: deque[bytes] = deque(maxlen=max(1, pre_roll_chunks))
        self._streaming = False
        self._ptt_active = False
        self.chunks_forwarded = 0
        self.chunks_dropped = 0

    @property
    def active(self) -> bool:
        return self._ptt_active if self._ptt else self._streaming

    def feed(self, pcm: bytes, rms: float) -> bool:
        """Process one 40ms 16kHz PCM chunk. Returns True if forwarded to the Live WebSocket."""
        if not pcm:
            return False

        if self._ptt:
            down = bool(self._is_ptt_down())
            if down:
                self._ptt_active = True
                self.chunks_forwarded += 1
                self._on_send_pcm(pcm)
                return True
            if self._ptt_active:
                self._ptt_active = False
                if self._on_speech_end is not None:
                    self._on_speech_end()
            self.chunks_dropped += 1
            return False

        # While HyperDive's own speaker is playing, require clear loud barge-in speech.
        if self._is_ai_speaking is not None and self._is_ai_speaking() and rms < self._echo_barge_rms:
            self.chunks_dropped += 1
            return False

        res = self.vad.process_frame(pcm)
        if res.speech_started:
            self._streaming = True
            while self._pre_roll:
                self.chunks_forwarded += 1
                self._on_send_pcm(self._pre_roll.popleft())
            self.chunks_forwarded += 1
            self._on_send_pcm(pcm)
            return True

        if self._streaming:
            self.chunks_forwarded += 1
            self._on_send_pcm(pcm)
            if res.speech_ended:
                self._streaming = False
                if self._on_speech_end is not None:
                    self._on_speech_end()
            return True

        # Idle/noise: hold in rolling pre-roll buffer ONLY (never flood Gemini with room/video noise!).
        self._pre_roll.append(pcm)
        self.chunks_dropped += 1
        return False
