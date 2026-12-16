"""Tests for the Phonon model loader and audio decoding (no model downloads)."""

import hashlib
import io
import json
import tarfile

import numpy as np
import pytest
import soundfile as sf
import zstandard

from wordbird.server import phonon
from wordbird.server.phonon.container import FORMAT, read_container
from wordbird.server.transcriber import decode_wav


def encode_five_value(weight: np.ndarray) -> tuple[bytes, np.ndarray]:
    """Encode a matrix as a five-value record; return the blob and the exact values it decodes to."""
    rng = np.random.default_rng(0)
    o, i = weight.shape
    sign = np.sign(weight).astype(np.int8)
    lo = rng.uniform(0.01, 0.1, o).astype(np.float16)
    hi = (lo * 3).astype(np.float16)
    is_hi = np.abs(weight) > 0.5
    rb = (i + 4) // 5
    digits = np.ones((o, rb * 5), dtype=np.uint8)  # padding digit 1 = zero weight
    digits[:, :i] = sign + 1
    packed = (digits.reshape(o, rb, 5) * 3 ** np.arange(5)).sum(axis=2).astype(np.uint8)
    hi_bits = np.packbits(is_hi[sign != 0], bitorder="little")
    blob = packed.tobytes() + hi_bits.tobytes() + lo.tobytes() + hi.tobytes()
    expected = sign * np.where(is_hi, hi[:, None], lo[:, None]).astype(np.float16)
    return blob, expected.astype(np.float16)


def write_container(path, records):
    index, body = [], b""
    for name, kind, shape, blob in records:
        index.append({"n": name, "k": kind, "shape": list(shape), "b": len(blob)})
        body += blob
    header = json.dumps({"format": FORMAT, "index": index}).encode()
    path.write_bytes(len(header).to_bytes(8, "little") + header + body)


def test_read_container(tmp_path):
    rng = np.random.default_rng(1)
    # Odd column count exercises the padding of the last base-3 byte.
    weight = rng.uniform(-1, 1, (6, 13)) * (rng.uniform(size=(6, 13)) > 0.3)
    fv_blob, fv_expected = encode_five_value(weight)

    q = rng.integers(-128, 128, (4, 3), dtype=np.int8)
    scales = rng.uniform(0.1, 1, 4).astype(np.float16)
    dense = rng.normal(size=(5,)).astype(np.float16)

    path = tmp_path / "model.fermion"
    write_container(
        path,
        [
            ("encoder.layers.0.feed_forward1.linear1", "five_value", (6, 13), fv_blob),
            (
                "decoder.lstm.weight_ih_l0",
                "int8",
                (4, 3),
                q.tobytes() + scales.tobytes(),
            ),
            ("joint.head.bias", "fp16", (5,), dense.tobytes()),
        ],
    )
    out = read_container(str(path))

    np.testing.assert_array_equal(
        np.asarray(out["encoder.layers.0.feed_forward1.linear1.weight"]), fv_expected
    )
    np.testing.assert_allclose(
        out["decoder.lstm.weight_ih_l0"],
        q.astype(np.float32) * scales.astype(np.float32)[:, None],
    )
    np.testing.assert_array_equal(out["joint.head.bias"], dense)


def test_read_container_rejects_unknown_format(tmp_path):
    header = json.dumps({"format": "something-else", "index": []}).encode()
    path = tmp_path / "model.fermion"
    path.write_bytes(len(header).to_bytes(8, "little") + header)
    with pytest.raises(ValueError, match="unsupported container format"):
        read_container(str(path))


def test_join_byte_planes():
    # 8-byte header, a 4-byte padding gap, then two float32 tensors split into byte planes.
    base = 8
    payload = np.arange(4, dtype=np.uint8).tobytes()
    tensors = np.arange(6, dtype=np.float32).tobytes()
    original = bytes(range(base)) + payload + tensors
    planes = np.frombuffer(tensors, np.uint8).reshape(-1, 4).T.tobytes()
    meta = {
        "base": base,
        "plan": [[4, 4 + len(tensors), 4]],
        "payload_bytes": len(payload) + len(tensors),
        "original_bytes": len(original),
    }
    assert (
        phonon._join_byte_planes(bytes(range(base)) + payload + planes, meta)
        == original
    )


def test_unpack_verifies_checksums(tmp_path):
    content = b"container bytes"
    manifest = {
        "files": [
            {
                "path": "model.fermion",
                "original_sha256": hashlib.sha256(content).hexdigest(),
            }
        ]
    }

    def make_archive(name, data):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for member, blob in [
                ("bps_manifest.json", json.dumps(manifest).encode()),
                ("model.fermion", data),
            ]:
                info = tarfile.TarInfo(member)
                info.size = len(blob)
                tar.addfile(info, io.BytesIO(blob))
        path = tmp_path / name
        path.write_bytes(zstandard.ZstdCompressor().compress(buf.getvalue()))
        return path

    phonon._unpack(make_archive("good.bps.tar.zst", content), tmp_path / "good")
    assert (tmp_path / "good" / "model.fermion").read_bytes() == content

    with pytest.raises(RuntimeError, match="checksum mismatch"):
        phonon._unpack(make_archive("bad.bps.tar.zst", b"tampered"), tmp_path / "bad")
    assert not (tmp_path / "bad").exists()


def test_to_mlx_weights_layouts():
    tensors = {
        "encoder.subsampling.layers.0.weight": np.zeros((256, 1, 3, 3), np.float16),
        "encoder.layers.0.conv.depthwise_conv.weight": np.zeros(
            (1024, 1, 9), np.float16
        ),
        "encoder.layers.0.conv.pointwise_conv1.weight": np.zeros(
            (2048, 1024), np.float16
        ),
        "encoder.layers.0.conv.norm.num_batches_tracked": np.zeros((), np.float16),
        "encoder.layers.0.self_attn.bias_u": np.zeros((8, 128), np.float16),
        "decoder.lstm.weight_ih_l0": np.zeros((2560, 640), np.float16),
        "decoder.lstm.bias_ih_l0": np.ones(2560, np.float16),
        "decoder.lstm.bias_hh_l0": np.full(2560, 2, np.float16),
        "joint.head.weight": np.zeros((8198, 640), np.float16),
    }
    out = phonon.to_mlx_weights(tensors)
    assert {k: tuple(v.shape) for k, v in out.items()} == {
        "encoder.pre_encode.conv.0.weight": (256, 3, 3, 1),
        "encoder.layers.0.conv.depthwise_conv.weight": (1024, 9, 1),
        "encoder.layers.0.conv.pointwise_conv1.weight": (2048, 1, 1024),
        "encoder.layers.0.self_attn.pos_bias_u": (8, 128),
        "decoder.prediction.dec_rnn.lstm.0.Wx": (2560, 640),
        "decoder.prediction.dec_rnn.lstm.0.bias": (2560,),
        "joint.joint_net.2.weight": (8198, 640),
    }
    np.testing.assert_array_equal(
        np.asarray(out["decoder.prediction.dec_rnn.lstm.0.bias"]), 3
    )


def test_is_phonon_model():
    assert phonon.is_phonon_model("FermionResearch/Phonon-2.5-English")
    assert not phonon.is_phonon_model("mlx-community/parakeet-tdt-0.6b-v2")


def test_decode_wav_downmixes_and_resamples():
    sr = 24000
    t = np.arange(sr) / sr
    stereo = np.stack([np.sin(2 * np.pi * 440 * t), np.zeros_like(t)], axis=1) * 0.5
    buf = io.BytesIO()
    sf.write(buf, stereo, sr, format="WAV", subtype="FLOAT")

    audio = np.asarray(decode_wav(buf.getvalue(), 16000))
    assert audio.dtype == np.float32
    assert audio.shape == (16000,)
    np.testing.assert_allclose(np.abs(audio).max(), 0.25, atol=0.01)
