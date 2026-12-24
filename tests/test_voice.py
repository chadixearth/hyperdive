"""Unit tests for Phase 3 LocalVad, WhisperHttpAsr, and FullDuplexVoiceController voice/chat barge-in."""

from __future__ import annotations

import time

import httpx
import numpy as np

from hyperdive.protocol import AbortReason, EpochClock
from hyperdive.voice import (
    FullDuplexVoiceController,
    LocalVad,
    PCM_FRAME_SAMPLES,
    PCM_INPUT_RATE,
    VoiceMicGate,
    WhisperHttpAsr,
    WinMmMicRecorder,
    WinMmPcmPlayer,
    pcm_to_wav_bytes,
)


def _make_frames() -> tuple[bytes, bytes]:
    t = np.arange(PCM_FRAME_SAMPLES, dtype=np.float32) / float(PCM_INPUT_RATE)
    silence = np.zeros(PCM_FRAME_SAMPLES, dtype=np.int16).tobytes()
    speech = (0.35 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype(np.int16).tobytes()
    return silence, speech


def test_local_vad_detects_speech_onset_and_end_under_2ms() -> None:
    silence, speech = _make_frames()
    vad = LocalVad(onset_frames=2, hangover_frames=3)

    r0 = vad.process_frame(silence)
    assert not r0.is_speech
    assert r0.elapsed_ms < 2.0

    r1 = vad.process_frame(speech)
    assert r1.speech_started or vad.process_frame(speech).speech_started
    assert vad.in_speech

    ended = False
    for _ in range(5):
        if vad.process_frame(silence).speech_ended:
            ended = True
            break
    assert ended
    assert not vad.in_speech


def test_full_duplex_voice_barge_in_flushes_audio_bumps_epoch_and_transcribes() -> None:
    silence, speech = _make_frames()
    clock = EpochClock(initial=1)
    transcripts: list[str] = []

    class _FakeAsr:
        def transcribe(self, pcm_16k_mono: bytes) -> str:
            assert len(pcm_16k_mono) >= len(speech)
            return "stop and open settings"

    ctrl = FullDuplexVoiceController(
        clock,
        vad=LocalVad(onset_frames=1, hangover_frames=2),
        asr=_FakeAsr(),
        on_utterance=transcripts.append,
    )
    ctrl.playback.enqueue(b"\x10\x20" * 1000)
    assert ctrl.playback.buffered_bytes > 0

    ev_start = ctrl.feed_pcm(speech)
    assert ev_start.barge_in_event is not None
    assert ev_start.barge_in_event.reason == AbortReason.USER_VOICE
    assert clock.current == 2
    assert ctrl.playback.buffered_bytes == 0
    assert ev_start.barge_in_latency_ms is not None and ev_start.barge_in_latency_ms <= 10.0

    # Trailing silence ends utterance and runs ASR
    ctrl.feed_pcm(silence)
    ev_end = ctrl.feed_pcm(silence)
    assert ev_end.transcript == "stop and open settings"
    assert transcripts == ["stop and open settings"]


def test_chat_only_submission_interrupts_without_microphone() -> None:
    clock = EpochClock(initial=3)
    got: list[str] = []
    ctrl = FullDuplexVoiceController(clock, on_utterance=got.append)
    ctrl.playback.enqueue(b"\x01\x02" * 500)

    abort = ctrl.submit_chat_message("Open Notepad instead", interrupt_active=True)
    assert abort is not None
    assert abort.reason == AbortReason.USER_VOICE
    assert clock.current == 4
    assert ctrl.playback.buffered_bytes == 0
    assert got == ["Open Notepad instead"]


def test_whisper_http_asr_sends_valid_wav_and_parses_transcript() -> None:
    _, speech = _make_frames()
    wav_bytes = pcm_to_wav_bytes(speech)
    assert wav_bytes[:4] == b"RIFF"
    assert wav_bytes[8:12] == b"WAVE"

    seen_auth: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization", ""))
        return httpx.Response(200, json={"text": "hello hyperdive"})

    asr = WhisperHttpAsr(
        base_url="https://api.groq.com/openai/v1",
        model="whisper-large-v3-turbo",
        api_key="gsk-test",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert asr.transcribe(speech) == "hello hyperdive"
        assert seen_auth == ["Bearer gsk-test"]
    finally:
        asr.close()


def test_winmm_mic_recorder_captures_16khz_pcm_and_cleans_up() -> None:
    dev_count = WinMmMicRecorder.input_device_count()
    assert dev_count >= 0
    if dev_count == 0:
        return

    chunks: list[tuple[int, float]] = []
    mic = WinMmMicRecorder(
        on_chunk=lambda pcm, rms: chunks.append((len(pcm), rms)),
        chunk_ms=40,
        ring_buffers=6,
    )
    assert not mic.recording
    try:
        mic.start()
        assert mic.recording
        time.sleep(0.28)
    finally:
        mic.stop()

    assert not mic.recording
    assert mic.chunks_captured >= 2
    assert len(chunks) >= 2
    assert all(n > 0 and (n % 2) == 0 for n, _ in chunks)
    # Idempotent stop must not raise or leak handles.
    mic.stop()


def test_winmm_pcm_player_is_speaking_window() -> None:
    player: WinMmPcmPlayer | None = None
    try:
        player = WinMmPcmPlayer()
    except OSError:
        return  # Headless environment without audio output device.
    try:
        assert not player.is_speaking
        silence_20ms = b"\x00\x00" * 480
        player.play_chunk(silence_20ms)
        assert player.is_speaking
        player.reset()
        assert not player.is_speaking
    finally:
        player.close()


def test_voice_mic_gate_drops_room_noise_flushes_preroll_and_supports_ptt() -> None:
    silence, speech = _make_frames()
    sent: list[bytes] = []
    ended: list[int] = []
    gate = VoiceMicGate(
        on_send_pcm=sent.append,
        on_speech_end=lambda: ended.append(1),
        rms_threshold=0.03,
        onset_frames=2,
        hangover_frames=2,
        pre_roll_chunks=3,
    )

    # Quiet noise/silence is NEVER forwarded (eliminates phantom foreign-word transcripts!).
    for _ in range(5):
        assert gate.feed(silence, 0.002) is False
    assert sent == []
    assert gate.chunks_dropped == 5

    # Sustained speech flushes rolling pre-roll buffer + live speech so first syllable isn't clipped.
    gate.feed(speech, 0.25)
    gate.feed(speech, 0.25)
    assert len(sent) >= 3
    assert gate.active

    # Trailing silence calls on_speech_end() cleanly and returns to idle drop mode.
    gate.feed(silence, 0.001)
    gate.feed(silence, 0.001)
    assert ended == [1]
    assert not gate.active
    prev_len = len(sent)
    assert gate.feed(silence, 0.001) is False
    assert len(sent) == prev_len

    # Push-to-Talk mode drops loud audio when key is released, streams while held, signals end on release.
    ptt_state = {"down": False}
    ptt_sent: list[bytes] = []
    ptt_end: list[int] = []
    ptt_gate = VoiceMicGate(
        on_send_pcm=ptt_sent.append,
        on_speech_end=lambda: ptt_end.append(1),
        ptt=True,
        is_ptt_down=lambda: ptt_state["down"],
    )
    assert ptt_gate.feed(speech, 0.35) is False
    assert ptt_sent == []
    ptt_state["down"] = True
    assert ptt_gate.feed(speech, 0.35) is True
    assert len(ptt_sent) == 1
    ptt_state["down"] = False
    assert ptt_gate.feed(speech, 0.35) is False
    assert ptt_end == [1]
