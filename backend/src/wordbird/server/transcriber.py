"""Speech-to-text transcription using Parakeet-TDT models via mlx-audio."""

import gc
import io
from typing import Any

import mlx.core as mx
import numpy as np
import soundfile as sf
from mlx_audio.stt.utils import load_model, resample_audio

from wordbird.prompt import DEFAULT_TRANSCRIPTION_MODEL
from wordbird.server import phonon


def decode_wav(wav_bytes: bytes, sample_rate: int) -> mx.array:
    """Decode WAV bytes to mono float32 audio at `sample_rate`."""
    audio, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    if sr != sample_rate:
        audio = resample_audio(audio, sr, sample_rate).astype(np.float32)
    return mx.array(audio)


class Transcriber:
    """Transcribes audio using MLX-based models on Apple Silicon."""

    def __init__(self, model_id: str | None = None):
        self._cli_model_id = model_id
        self._default_model_id = model_id or DEFAULT_TRANSCRIPTION_MODEL
        self._model: Any = None
        self._loaded_model_id: str | None = None

    def load(self, model_id: str | None = None):
        """Load (or reload) the transcription model."""
        model_id = model_id or self._default_model_id
        if self._loaded_model_id == model_id:
            return

        print(f"   🧠 Loading transcription model ({model_id})...")
        mx.synchronize()
        self._model = None
        gc.collect()
        mx.clear_cache()
        # Cap MLX's buffer cache so it can't grow unbounded over a long-lived
        # session (the cache is retained, not freed, while the model stays loaded).
        mx.set_cache_limit(2 * 1024**3)
        if phonon.is_phonon_model(model_id):
            self._model = phonon.load_model(model_id)
        else:
            self._model = load_model(model_id)
            # Recent mlx-audio keeps checkpoint dtypes (fp32 for parakeet-tdt-0.6b-v2);
            # inference runs in bf16 anyway, and bf16 weights are faster and half the size.
            self._model.set_dtype(mx.bfloat16)
            mx.eval(self._model.parameters())
        self._loaded_model_id = model_id
        print("   🧠 Transcription model ready.")

    def transcribe(self, wav_bytes: bytes, model_id: str | None = None) -> str:
        """Transcribe WAV audio bytes to text."""
        # CLI flag overrides front matter
        effective_id = self._cli_model_id or model_id or self._default_model_id
        self.load(effective_id)
        assert self._model is not None

        try:
            # Pass decoded audio rather than a file path: mlx-audio's file loader
            # adds 100-300 ms per call.
            audio = decode_wav(wav_bytes, self._model.preprocessor_config.sample_rate)
            result = self._model.generate(audio)
            return result.text.strip()
        finally:
            # Return MLX's scratch/activation cache to the system. Without this,
            # the cache ratchets up across runs and never shrinks while the model
            # stays loaded (Apple Silicon unified memory).
            mx.clear_cache()
