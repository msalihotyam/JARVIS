# Engine venvs

The STT and TTS workers run in their own venvs, `build/stt_venv` and
`build/tts_venv`. The service only uses them through `jarvis/engine_proc.py`.
Building a venv takes two steps. Lanes never do either step.

1. **Lock file (ESKİ, once, with network permission).** Run pip-compile with hashes:

   ```
   pip-compile --generate-hashes -o dev/engines/stt.lock stt.in
   ```

   Rules for the lock:
   - Run pip-compile on the same Python version and platform that will run step 2, because `--only-binary=:all:` needs matching wheels.
   - The lock must list every transitive dependency, because step 2 installs with `--no-deps`.
   - The file must be ASCII. Every requirement is `name==version` with at least one `--hash=sha256:`.
   - Index, URL, `-r`, `-e` and marker lines are refused.

   **STT venv pins (Salih, 14 Dec 2026).** Salih changed `build/stt_venv` by hand on the Predator (13-14 Dec 2026). A rebuilt venv needs the same pins:
   - `av<17` (installed 16.1.0). av 19 removed the `metadata_errors` argument of `av.open` that faster-whisper passes, so with av 19 every transcription fails with a TypeError. The `stt.in` for pip-compile must carry `av<17`.
   - Windows GPU: ctranslate2 needs the cuBLAS 12 and cuDNN 9 DLLs (error seen: `Library cublas64_12.dll is not found`). Installed into the venv: `nvidia-cublas-cu12` and `nvidia-cudnn-cu12==9.*`. Their bin folders (`Lib\site-packages\nvidia\cublas\bin` and `Lib\site-packages\nvidia\cudnn\bin`) must be on PATH for the process; today this is set per session. Open: making the worker add them itself is a later code slice.

2. **Setup (by hand on the Predator, Salih or ESKİ).** Run:

   ```
   python dev/engines/setup_venv.py --engine stt --lock dev/engines/stt.lock [--replace]
   ```

   The script validates the whole lock before it changes anything. The target is always `build/<engine>_venv`, and an existing venv is kept unless you pass `--replace`. It installs with `pip install --require-hashes --only-binary=:all:
   --no-deps`.

   After the install, it checks the result offline. The venv python runs `-I -c` and loads the worker's `ADAPTERS` table from `dev/engines/<engine>_worker.py`. The result is `passed`, or `skipped: worker missing` when the worker file does not exist.

Exit codes: 0 done, 1 refused, 2 usage.

## Engine selection (`engines.json`)

The service picks an engine only from one file, `<home>\.jarvis\engines.json`, which the
operator writes by hand; the service only reads it. Top-level keys are `stt` and `tts` only.
A missing file or section leaves that engine off; a broken file turns every engine off with
one `stt: no_engine <reason>` line. Every path is absolute, plain and link-free:

```
{
  "stt": {
    "python": "C:\\<venv>\\Scripts\\python.exe",
    "script": "C:\\<repo>\\dev\\engines\\stt_worker.py",
    "model_dir": "C:\\<models>\\<stt-model>"
  }
}
```
