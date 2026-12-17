"""Load Fermion Research's Phonon speech models into stock mlx-audio Parakeet-TDT.

Phonon (https://huggingface.co/FermionResearch) models are compressed derivatives of
NVIDIA's Parakeet TDT 0.6B v3. The weights ship as a `model.fermion` container inside a
zstd-compressed, byte-plane-split tar archive. We unpack the archive once, expand the
container to dense weights with Fermion's reference reader (vendored in `container.py`,
Apache-2.0), rename them to mlx-audio's Parakeet layout, and load them into an unmodified
mlx-audio model. This avoids the `fermion-research` package, which pulls in torch and
transformers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
from pathlib import Path

import mlx.core as mx
import numpy as np

REPO_PREFIX = "FermionResearch/Phonon-"
# Phonon-2.x keeps Parakeet TDT 0.6B v3's architecture, tokenizer and feature extractor.
BASE_CONFIG_REPO = "mlx-community/parakeet-tdt-0.6b-v3"
CONTAINER = "model.fermion"


def is_phonon_model(model_id: str) -> bool:
    return model_id.startswith(REPO_PREFIX)


def _cache_root() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "wordbird" / "phonon"


def _join_byte_planes(data: bytes, meta: dict) -> bytes:
    """Undo the archive's byte-plane split: each multi-byte tensor is stored as
    `itemsize` planes (all first bytes, all second bytes, ...) to compress better."""
    raw = np.frombuffer(data, dtype=np.uint8)
    base = meta["base"]
    out = np.empty(meta["original_bytes"], dtype=np.uint8)
    out[:base] = raw[:base]
    src = base
    cursor = 0
    for start, end, itemsize in meta["plan"]:
        if start > cursor:  # padding between tensors, stored verbatim
            width = start - cursor
            out[base + cursor : base + start] = raw[src : src + width]
            src += width
        n = end - start
        planes = raw[src : src + n].reshape(itemsize, n // itemsize)
        out[base + start : base + end] = planes.T.reshape(-1)
        src += n
        cursor = end
    remaining = meta["payload_bytes"] - cursor
    if remaining:
        out[base + cursor :] = raw[src : src + remaining]
    return out.tobytes()


def _unpack(archive: Path, dest: Path) -> None:
    """Unpack a `.bps.tar.zst` archive into `dest`, verifying every file's sha256."""
    import zstandard

    staging = dest.with_name(dest.name + ".partial")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    manifest: dict | None = None
    written = set()
    with (
        open(archive, "rb") as fh,
        zstandard.ZstdDecompressor().stream_reader(fh) as stream,
        tarfile.open(fileobj=stream, mode="r|") as tar,
    ):
        for member in tar:
            handle = tar.extractfile(member)
            if handle is None:
                continue
            blob = handle.read()
            if member.name == "bps_manifest.json":
                manifest = {row["path"]: row for row in json.loads(blob)["files"]}
                continue
            if manifest is None:
                raise RuntimeError(f"{archive.name}: bps_manifest.json must come first")
            rel = member.name.removesuffix(".bps")
            row = manifest[rel]
            if "transform" in row:
                blob = _join_byte_planes(blob, row["transform"])
            if hashlib.sha256(blob).hexdigest() != row["original_sha256"]:
                raise RuntimeError(f"{archive.name}: checksum mismatch for {rel}")
            # Only plain file names are expected; refuse anything that could escape `staging`.
            if Path(rel).name != rel:
                raise RuntimeError(f"{archive.name}: unexpected member path {rel!r}")
            (staging / rel).write_bytes(blob)
            written.add(rel)
    if manifest is None or set(manifest) - written:
        raise RuntimeError(f"{archive.name}: archive is incomplete")
    shutil.rmtree(dest, ignore_errors=True)
    staging.rename(dest)


def fetch(model_id: str) -> Path:
    """Download and unpack a Phonon model; return the path of its `model.fermion` container."""
    from huggingface_hub import hf_hub_download, list_repo_files

    archives = [f for f in list_repo_files(model_id) if f.endswith(".bps.tar.zst")]
    if len(archives) != 1:
        raise RuntimeError(
            f"{model_id}: expected one .bps.tar.zst archive, found {archives}"
        )
    archive = Path(hf_hub_download(model_id, archives[0]))
    # The resolved blob name is the file's content hash, so a new upload unpacks afresh.
    dest = _cache_root() / model_id.replace("/", "--") / archive.resolve().name
    if not (dest / CONTAINER).is_file():
        _unpack(archive, dest)
    return dest / CONTAINER


# HF Transformers ParakeetForTDT names -> mlx-audio Parakeet names.
_RENAMES = [
    (r"^encoder\.subsampling\.layers\.", "encoder.pre_encode.conv."),
    (r"^encoder\.subsampling\.linear\.", "encoder.pre_encode.out."),
    (r"\.conv\.norm\.", ".conv.batch_norm."),
    (r"\.self_attn\.q_proj\.", ".self_attn.linear_q."),
    (r"\.self_attn\.k_proj\.", ".self_attn.linear_k."),
    (r"\.self_attn\.v_proj\.", ".self_attn.linear_v."),
    (r"\.self_attn\.o_proj\.", ".self_attn.linear_out."),
    (r"\.self_attn\.relative_k_proj\.", ".self_attn.linear_pos."),
    (r"\.self_attn\.bias_([uv])$", r".self_attn.pos_bias_\1"),
    (r"^decoder\.embedding\.", "decoder.prediction.embed."),
    (r"^decoder\.decoder_projector\.", "joint.pred."),
    (r"^encoder_projector\.", "joint.enc."),
    (r"^joint\.head\.", "joint.joint_net.2."),
]
_LSTM = re.compile(r"^decoder\.lstm\.(weight|bias)_(ih|hh)_l(\d+)$")


def to_mlx_weights(tensors: dict[str, mx.array | np.ndarray]) -> dict[str, mx.array]:
    """Rename HF-layout tensors to mlx-audio's and convert conv/LSTM layouts."""
    out: dict[str, mx.array] = {}
    for name, value in tensors.items():
        if name.endswith("num_batches_tracked"):
            continue
        value = mx.array(value)
        if m := _LSTM.match(name):
            kind, which, layer = m.groups()
            prefix = f"decoder.prediction.dec_rnn.lstm.{layer}."
            if kind == "weight":
                out[prefix + ("Wx" if which == "ih" else "Wh")] = value
            else:  # mlx's LSTM has a single bias: b_ih + b_hh
                out[prefix + "bias"] = out.get(prefix + "bias", 0) + value.astype(
                    mx.float32
                )
            continue
        for pattern, replacement in _RENAMES:
            name = re.sub(pattern, replacement, name)
        if value.ndim == 4:  # Conv2d [O, I, H, W] -> channels-last [O, H, W, I]
            value = value.transpose(0, 2, 3, 1)
        elif "depthwise_conv" in name:  # Conv1d [O, 1, K] -> [O, K, 1]
            value = value.transpose(0, 2, 1)
        elif "pointwise_conv" in name:  # kernel-1 Conv1d stored as [O, I] -> [O, 1, I]
            value = value.reshape(value.shape[0], 1, -1)
        out[name] = value
    return out


def load_model(model_id: str, dtype: mx.Dtype = mx.bfloat16):
    """Load a Phonon model as an mlx-audio Parakeet-TDT model."""
    from huggingface_hub import hf_hub_download
    from mlx_audio.stt.models.parakeet import Model

    from wordbird.server.phonon.container import read_container

    container = fetch(model_id)
    with open(hf_hub_download(BASE_CONFIG_REPO, "config.json")) as f:
        config = json.load(f)
    model = Model.from_config(config)
    weights = to_mlx_weights(read_container(str(container)))
    model.load_weights([(k, v.astype(dtype)) for k, v in weights.items()], strict=True)
    del weights
    mx.eval(model.parameters())
    model.eval()
    return model
