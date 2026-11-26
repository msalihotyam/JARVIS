"""Real STT engines for the offline bench, built by name. Engine libraries load only inside the factory."""

import gc
import os
import time
from pathlib import Path

# Set before any hub-backed library is imported, so nothing can reach the network.
OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1"}


class EngineRefused(ValueError):
    """The engine name or its model location is not allowed."""


class EngineNotInstalled(RuntimeError):
    """The engine library is not installed."""


def _local_model_dir(spec: str) -> Path:
    # A hub id ("large-v3", "org/model") is never a path that exists here, so it is refused before any import.
    if not spec or spec != spec.strip():
        raise EngineRefused("model directory is empty or padded")
    path = Path(spec)
    if not path.is_dir() or not (path / "model.bin").is_file():
        raise EngineRefused("model is not a local CTranslate2 directory")
    return path.resolve()


class FasterWhisper:
    def __init__(self, model_dir: Path) -> None:
        os.environ.update(OFFLINE_ENV)
        try:
            from faster_whisper import WhisperModel
        except ImportError as error:
            raise EngineNotInstalled("faster-whisper") from error
        self._model = WhisperModel(str(model_dir), device="auto", compute_type="default", local_files_only=True)

    def transcribe(self, audio_path: Path, hint: tuple[str, ...]) -> tuple[str, float]:
        started = time.perf_counter()
        segments, _info = self._model.transcribe(
            str(audio_path), language="tr", initial_prompt=", ".join(hint) or None,
        )
        text = " ".join(segment.text.strip() for segment in segments)
        return text, time.perf_counter() - started

    def peak_gpu_mb(self) -> float | None:
        return None  # shortcut: CTranslate2 exposes no peak-memory counter; read nvidia-smi by hand if needed.

    def close(self) -> None:
        self._model = None
        gc.collect()


_FACTORIES = {"faster-whisper": lambda spec: FasterWhisper(_local_model_dir(spec))}


def create(name: str):
    """Build one engine from "<kind>:<argument>"; raise EngineRefused or EngineNotInstalled."""
    kind, _, spec = name.partition(":")
    factory = _FACTORIES.get(kind)
    if factory is None:
        raise EngineRefused("unknown engine")
    return factory(spec)
