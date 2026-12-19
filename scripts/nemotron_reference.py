"""Parity of mnema/core/nemotron.py (int8 ONNX, numpy cache) with transformers (fp32, torch).

A one-off check, not a project dependency. Three steps:

1. Reference probabilities on a clip (16 kHz mono PCM16 WAV, e.g. 30 s of a call track cut
   with ffmpeg -ss 600 -t 30 -i system.m4a -ar 16000 -ac 1 clip.wav), in a throwaway env:

       REV=4e572ec9c9b543a15b5cacdb775037f6d43ea845  # transformers main, 2026-12-04
       uv run --no-project --python 3.12 --with numpy --with torch \\
         --with "transformers @ git+https://github.com/huggingface/transformers@$REV" \\
         python scripts/nemotron_reference.py reference clip.wav /tmp/nemotron-ref.npz

2. The same clip through mnema (downloads the pinned ONNX export once):

       uv run python scripts/nemotron_reference.py compare clip.wav /tmp/nemotron-ref.npz \\
         .work/diarization/nemotron-parity.md

   Agreement = share of (frame, speaker) cells on the same side of 0.5; the goal is ≥ 99 %.

3. The front-end fixture of tests/test_nemotron.py (the throwaway env of step 1):

       uv run --no-project ... python scripts/nemotron_reference.py features \\
         tests/fixtures/parakeet-features-v1.npz tests/fixtures/nemotron-features-v1.npz
"""

from __future__ import annotations

import argparse
import sys
import wave
from pathlib import Path

import numpy as np

MODEL = "nvidia/Nemotron-3-Diarization"
SR = 16000


def _read(wav: Path) -> np.ndarray:
    with wave.open(str(wav)) as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, SR):
            sys.exit(f"{wav}: need 16 kHz mono PCM16")
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768


def reference(wav: Path, out: Path) -> None:
    """transformers' offline forward (chunk 340, look-ahead 40, FIFO 40, update period 300)."""
    import torch
    from transformers import AutoModelForAudioFrameClassification, AutoProcessor

    processor = AutoProcessor.from_pretrained(MODEL)
    model = AutoModelForAudioFrameClassification.from_pretrained(MODEL).eval()
    inputs = processor(_read(wav), sampling_rate=SR, return_tensors="pt")
    with torch.no_grad():
        logits = model(**inputs).logits
    mask = inputs["attention_mask"][0].bool()
    probs = logits[0].sigmoid()[mask].numpy()
    np.savez_compressed(out, probs=probs.astype(np.float32), model=MODEL)
    print(f"{out}: {probs.shape[0]} frames, speakers {(probs > 0.5).any(0).nonzero()[0].tolist()}")


def features(source: Path, out: Path) -> None:
    """NemotronAsrStreamingFeatureExtractor on the pcm of the Parakeet fixture."""
    from transformers import AutoProcessor

    extractor = AutoProcessor.from_pretrained(MODEL).feature_extractor
    ref = np.load(source)
    data = {}
    for name in ("long", "short"):
        pcm = ref[f"{name}_pcm"].astype(np.float32) / 32768
        got = extractor(pcm, sampling_rate=SR, return_tensors="np")
        data[f"{name}_features"] = got["input_features"][0].astype(np.float32)  # [frames, 128]
        data[f"{name}_length"] = np.int64(got["attention_mask"][0].sum())
    np.savez_compressed(out, **data, recipe=f"{MODEL} feature extractor on {source.name}")
    print(out, {k: v.shape for k, v in data.items()})


def compare(wav: Path, ref_path: Path, report: Path) -> None:
    import onnxruntime as ort

    from mnema.core import nemotron

    ref = np.load(ref_path)["probs"]
    audio = _read(wav)
    folder = nemotron.model_dir(lambda f, m: print(m))
    session = ort.InferenceSession(str(folder / nemotron.GRAPH), providers=["CPUExecutionProvider"])
    mel, frames, length = nemotron._mel_reader(audio)
    ours = nemotron._probabilities(session, mel, frames, length)
    n = min(len(ours), len(ref))
    same = (ours[:n] > nemotron.THRESHOLD) == (ref[:n] > nemotron.THRESHOLD)
    agreement = float(same.mean())
    frames_all = float(same.all(1).mean())
    diff = float(np.abs(ours[:n] - ref[:n]).max())
    turns = nemotron._segments(ours)
    ref_turns = nemotron._segments(ref)
    verdict = "ok" if agreement >= 0.99 else "below the 99 % goal"
    lines = [
        "# Nemotron-3: ONNX int8 vs transformers",
        "",
        f"- Clip: `{wav.name}`, {len(audio) / SR:.1f} s; "
        f"frames ours {len(ours)}, reference {len(ref)}",
        f"- Graph: `{nemotron._EXPORT[0]}@{nemotron._EXPORT[1]}` `{nemotron.GRAPH}`; "
        f"reference `{MODEL}`",
        f"- Agreement by (frame, speaker): {agreement:.2%} ({verdict})",
        f"- Frames with every speaker the same: {frames_all:.2%}",
        f"- Max probability difference: {diff:.3f}",
        f"- Turns: ours {len(turns)}, reference {len(ref_turns)}; speakers ours "
        f"{sorted({t[2] for t in turns})}, reference {sorted({t[2] for t in ref_turns})}",
        "",
    ]
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="step", required=True)
    for name, args in (
        ("reference", ("wav", "out")),
        ("features", ("source", "out")),
        ("compare", ("wav", "ref", "report")),
    ):
        p = sub.add_parser(name)
        for arg in args:
            p.add_argument(arg, type=Path)
    a = parser.parse_args()
    if a.step == "reference":
        reference(a.wav, a.out)
    elif a.step == "features":
        features(a.source, a.out)
    else:
        compare(a.wav, a.ref, a.report)


if __name__ == "__main__":
    main()
