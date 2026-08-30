## 2024-05-24 - N+1 I/O Bottlenecks
**Learning:** Found two significant I/O bottlenecks in the application:
1. `ffmpeg` was being called sequentially for every subtitle track in an MKV. Since MKV files can be large (10s of GBs), reading the file multiple times for multiple tracks creates an O(N) I/O bottleneck. Ffmpeg supports multiple output maps in a single command.
2. `compute_sha256(file_path)` was being called synchronously in FastAPI endpoints (`/add`, `/scan`, `/api/webhook`). Since this computes a hash of the entire file, it blocks the main event loop completely for potentially minutes on large files. Furthermore, this hash wasn't even stored in the schema, making it an entirely useless computation.

**Action:**
- Batched ffmpeg subtitle extraction into a single command with multiple `-map` arguments.
- Removed the unused, synchronous `compute_sha256` from the API endpoints.
## 2024-05-24 - asyncio.run blocking in tts_gen.py
**Learning:** Found an `asyncio.run(_generate_tts_for_sub(...))` called inside a synchronous loop in `generate_audio_from_srt`. Creating and destroying an event loop repeatedly via `asyncio.run` for hundreds of subtitles is incredibly slow and inefficient.
**Action:** Refactored `generate_audio_from_srt` to collect all coroutines and run them concurrently using `asyncio.gather` within a single event loop execution, significantly speeding up TTS generation.
## 2024-05-24 - asyncio.run blocking in tts_gen.py
**Learning:** Found an `asyncio.run(_generate_tts_for_sub(...))` called inside a synchronous loop in `generate_audio_from_srt`. Creating and destroying an event loop repeatedly via `asyncio.run` for hundreds of subtitles is incredibly slow and inefficient.
**Action:** Refactored `generate_audio_from_srt` to collect all coroutines and run them concurrently using `asyncio.gather` within a single event loop execution, significantly speeding up TTS generation.
