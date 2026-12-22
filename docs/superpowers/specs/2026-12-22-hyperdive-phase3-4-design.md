# HyperDive Phase 3 & Phase 4B Design Specification
**Date:** 2026-12-22  
**Workspace:** `c:\Users\richa\OneDrive\Desktop\DeepDive`

---

## 1. Phase 3 — Full-Duplex Voice & Live Omni WebSocket Engine
1. **Local Full-Duplex VAD & Barge-In (`src/hyperdive/voice.py`):**
   - `LocalVad`: Sub-millisecond pure-NumPy RMS energy + zero-crossing + adaptive noise-floor VAD processing 20ms 16kHz mono PCM frames (`< 0.3 ms`/frame), plus optional Silero ONNX VAD hook when `onnxruntime` + model weights are supplied.
   - `FullDuplexVoiceController`: Solves `DuplexGUI` mid-action interruption — the moment speech onset fires during active agent work, atomically bumps `EpochClock(AbortReason.USER_VOICE)`, flushes speaker output queue, and cancels queued clicks in **`<= 15 ms`** with **`0` ghost clicks**.
   - Pluggable ASR backends (`AsrBackend` protocol): local `SherpaOnnxSenseVoiceAsr` (when `sherpa-onnx` + `SenseVoice-Small` installed), fast Whisper HTTP ASR (Groq `whisper-large-v3-turbo` / OpenAI), or native passthrough in Live Omni mode.
   - Native Windows `winmm.dll` 24kHz PCM playback queue (`WinMmPcmPlayer`) with instant `waveOutReset` barge-in flush.
2. **Live Omni WebSocket Adapters (`src/hyperdive/live_omni.py`):**
   - `encode_frame_jpeg(frame_bgra, max_width=1280, quality=70)` fast Pillow encoder (`~3–6 ms` on 1080p).
   - **`GeminiLiveAdapter`** (`models/gemini-4-live`, `v1beta` `BidiGenerateContent` WebSocket):
     - `thinkingConfig: {"thinkingLevel": "MINIMAL"}`, `proactivity: {"proactiveVideo": True}`, `responseModalities: ["AUDIO"]`, `inputAudioTranscription`, `outputAudioTranscription`, `contextWindowCompression: {"slidingWindow": {}}`, and `NON_BLOCKING` function declarations (`get_screen_delta`, `highlight`, `act_batch`).
     - Handles multi-part `serverContent` (`inlineData` 24kHz audio, transcriptions, `interrupted: true`), `toolCall` routed strictly through `SpeculativeExecutor` + hardcoded `SafetyPolicy` + `NativeConfirmGate`, `toolCallCancellation` -> immediate epoch bump, and `goAway` -> clean reconnect.
   - **`OpenAiRealtimeOmniAdapter`**: Compatible with `Qwen3.5-Omni` / `MiniCPM-o 4.5` (`vllm-omni`) and OpenAI Realtime WebSocket servers (`session.update`, `input_audio_buffer.append`, `input_audio_buffer.speech_started` -> epoch bump, `response.function_call_arguments.done` -> safety-gated executor).

## 2. Phase 4B — UFO2-Style Background PiP Isolated Windows Desktop (`src/hyperdive/pip_desktop.py`)
- Native Win32 `CreateDesktopW` / `CreateProcessW(lpDesktop=...)` / `SetThreadDesktop` / `EnumDesktopWindows` / `PrintWindow(PW_RENDERFULLCONTENT)` / `CloseDesktop`.
- Runs background apps in an isolated secondary desktop (`WinSta0\HyperDivePiP_<id>`) without hijacking the user's primary cursor or stealing focus, exporting live PNG/BGRA preview frames to both CLI (`hyperdive pip`) and the Companion UI (`hyperdive ui`).
- Cleanly detects restricted sandbox desktop ACLs (`ERROR_ACCESS_DENIED`) and degrades gracefully with explicit diagnostics.

## 3. Proof Targets
| Check | Target |
|---|---|
| Local VAD frame processing (20ms PCM) | `<= 1 ms` |
| Mid-click voice barge-in abort latency | `<= 15 ms` with `0` ghost clicks |
| 1080p -> 1280px JPEG encoding (Live video stream) | `<= 15 ms` |
| Gemini 4 Live + Qwen-Omni WebSocket protocol & tool execution | Full local WebSocket integration test verifying setup, audio/video frames, non-blocking tool call through SafetyPolicy, and `interrupted` / `toolCallCancellation` epoch bump |
| PiP Desktop lifecycle & Companion UI integration | Unit tests + live Win32 `CreateDesktopW` probe + Companion UI `/api/pip/*` endpoints |
