"""Reader for `fermion-five-value-parakeet-v1` containers.

Adapted from Fermion Research's reference reader (`fermion_container.py` in
https://huggingface.co/FermionResearch/Phonon-2.5, Apache-2.0). The five-value
expansion runs in MLX instead of numpy, which cuts model loading from ~4 s to well
under a second.

Layout: an 8-byte little-endian header length, a JSON header with an `index` of
records, then each record's bytes in order. Record kinds:

- `five_value` [O, I]: every weight is one of {0, ±lo[row], ±hi[row]}. Stored as
  base-3 sign digits (5 per byte), then one bit per non-zero weight selecting hi over
  lo (little-endian bit order), then fp16 `lo` [O] and fp16 `hi` [O].
- `int6` / `int8`: per-row symmetric integers followed by fp16 scales [O].
- `fp16`: stored as is.

Tensors are returned keyed by their HF Transformers (ParakeetForTDT) names.
"""

from __future__ import annotations

import json

import mlx.core as mx
import numpy as np

FORMAT = "fermion-five-value-parakeet-v1"

# Byte -> its five base-3 digits, least significant first.
_TRITS = mx.array(
    (np.arange(256)[:, None] // 3 ** np.arange(5)[None, :]) % 3, dtype=mx.uint8
)
_BIT_SHIFTS = mx.arange(8, dtype=mx.uint8)


def _five_value(blob: bytes, shape) -> mx.array:
    o, i = shape
    rb = (i + 4) // 5
    data = mx.array(np.frombuffer(blob, dtype=np.uint8))
    off = o * rb
    rbytes = len(blob) - off - 4 * o
    digits = _TRITS[data[:off].reshape(o, rb)].reshape(o, rb * 5)[:, :i]
    nonzero = (digits != 1).reshape(-1)
    bits = ((data[off : off + rbytes, None] >> _BIT_SHIFTS) & 1).reshape(-1)
    # The k-th non-zero weight (row-major) takes the k-th bit.
    rank = mx.maximum(mx.cumsum(nonzero.astype(mx.int32)) - 1, 0)
    is_hi = mx.logical_and(nonzero, bits[rank] == 1).reshape(o, i)
    scales = mx.array(np.frombuffer(blob[off + rbytes :], dtype=np.float16)).reshape(
        2, o, 1
    )
    magnitude = mx.where(is_hi, scales[1], scales[0])
    return (digits.astype(mx.float16) - 1) * magnitude


def _intn(blob: bytes, shape, bits: int) -> np.ndarray:
    o = shape[0]
    total = int(np.prod(shape))
    body, scales = blob[: -2 * o], np.frombuffer(blob[-2 * o :], dtype=np.float16)
    if bits == 8:
        q = np.frombuffer(body, dtype=np.int8).astype(np.int32)[:total]
    elif bits == 6:
        b = np.frombuffer(body, dtype=np.uint8).reshape(-1, 3).astype(np.uint32)
        packed = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
        u = np.stack([(packed >> s) & 0x3F for s in (0, 6, 12, 18)], axis=1).ravel()
        q = u[:total].astype(np.int32) - 32
    else:
        raise ValueError(f"unsupported int{bits} record")
    w = q.reshape(o, total // o).astype(np.float32) * scales.astype(np.float32)[:, None]
    return w.reshape(shape)


def read_container(path: str) -> dict[str, mx.array | np.ndarray]:
    """Read a container; five-value records come back as `<module>.weight` MLX arrays."""
    with open(path, "rb") as fh:
        n = int.from_bytes(fh.read(8), "little")
        header = json.loads(fh.read(n))
        if header.get("format") != FORMAT:
            raise ValueError(
                f"{path}: unsupported container format {header.get('format')!r}"
            )
        out: dict[str, mx.array | np.ndarray] = {}
        for entry in header["index"]:
            blob = fh.read(entry["b"])
            if len(blob) != entry["b"]:
                raise ValueError(f"{path}: truncated record {entry['n']}")
            kind, shape = entry["k"], tuple(entry["shape"])
            if kind == "five_value":
                out[entry["n"] + ".weight"] = _five_value(blob, shape)
            elif kind.startswith("int"):
                out[entry["n"]] = _intn(blob, shape, int(kind[3:]))
            elif kind == "fp16":
                out[entry["n"]] = (
                    np.frombuffer(blob, dtype=np.float16).reshape(shape).copy()
                )
            else:
                raise ValueError(f"{path}: unsupported record kind {kind!r}")
        if fh.read(1):
            raise ValueError(f"{path}: trailing bytes")
    return out
