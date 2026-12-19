"""Reference fbank for tests/test_voiceprint.py: torchaudio's kaldi fbank with the settings of
pyannote's WeSpeaker wrapper (pyannote/wespeaker-voxceleb-resnet34-LM), mean over time taken away.

The input is synthetic and seeded (tones, a chirp, noise and a stretch of digital silence), so the
fixture holds no one's voice. A one-off run in a throwaway environment, not a project dependency:

    uv venv /tmp/fbank-env --python 3.12
    VIRTUAL_ENV=/tmp/fbank-env uv pip install torch torchaudio numpy
    /tmp/fbank-env/bin/python scripts/voiceprint_reference.py tests/fixtures/voiceprint-fbank-v1.npz

Output: {long,short}_pcm (int16) and {long,short}_fbank (float32 [frames, 80]).
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np

SR = 16000


def signal(seconds: float, seed: int) -> np.ndarray:
    """Seeded test audio in int16: a chirp, two tones, noise and 0.1 s of digital silence."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * SR)) / SR
    chirp = np.sin(2 * np.pi * (100 + 3000 * t / seconds) * t)
    tones = 0.5 * np.sin(2 * np.pi * 440 * t) + 0.3 * np.sin(2 * np.pi * 1870 * t)
    x = 0.3 * chirp + 0.2 * tones * (t % 0.5 < 0.25) + 0.05 * rng.normal(size=t.size)
    x[int(0.4 * SR) : int(0.5 * SR)] = 0
    return np.clip(x * 12000, -32768, 32767).astype(np.int16)


def reference(pcm: np.ndarray) -> np.ndarray:
    import torch
    from torchaudio.compliance import kaldi

    waveform = torch.from_numpy(pcm.astype(np.float32) / 32768)[None]
    feats = kaldi.fbank(
        waveform * (1 << 15),
        num_mel_bins=80,
        frame_length=25,
        frame_shift=10,
        dither=0.0,
        sample_frequency=SR,
        window_type="hamming",
        use_energy=False,
    )
    return (feats - feats.mean(dim=0, keepdim=True)).numpy().astype(np.float32)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    data = {}
    for name, seconds, seed in (("long", 2.0, 1), ("short", 1.0137, 2)):
        pcm = signal(seconds, seed)
        data[f"{name}_pcm"] = pcm
        data[f"{name}_fbank"] = reference(pcm)
    np.savez_compressed(args.out, **data)
    for key, value in data.items():
        print(key, value.shape, value.dtype)


if __name__ == "__main__":
    main()
