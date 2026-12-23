#!/usr/bin/env python3
"""Colab GPU multi-stage video content scanner for Jellyfin ContentFilter.

Runs a three-stage GPU pipeline on an input video (typically a lightweight 480p
proxy uploaded to Google Drive) and emits a standard ``WEBVTT JellyfinContentFilter
1.0.0`` ``.jcf`` sidecar file:

1. **Stage 1 — Whisper ``large-v3-turbo`` (PyTorch CUDA):** Word-level profanity
   detection mapped to ``Language.*`` categories (``channel: audio``, ``action: mute``).
2. **Stage 2 — NudeNet ONNX (1 fps):** Fast explicit nudity detection providing
   1-second-accurate boundaries for ``SexAndNudity.FullNudity``.
3. **Stage 3 — ``Qwen/Qwen3-VL-32B-Instruct-FP8`` (or ``Qwen3-VL-8B`` on 24 GB GPUs):**
   Multi-frame 10-second window classification mapped directly to Jellyfin
   ``FilterDictionary`` categories (``SexAndNudity.*``, ``Violence.*``,
   ``SubstanceUse.*``) with tightened rules against common false positives
   (shirtless men, non-gory funerals, casual feast wine).

Designed for Google Colab G4 (96 GB RTX PRO 6000 Blackwell) or L4 (24 GB).
"""

from __future__ import annotations

import argparse
import gc
import glob
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
from PIL import Image

# Word-boundary regex patterns mirroring Jellyfin.Plugin.ContentFilter/Model/FilterDictionary.cs
PROFANITY_PATTERNS: dict[str, re.Pattern[str]] = {
    "Language.GeneralProfanity": re.compile(
        r"\b(?:arse|arses|ass|asses|asshole|assholes|bastard|bastards|bitch|bitches|"
        r"bitched|bitching|bloody|bollocks|bugger|buggers|bullshit|bullshits|"
        r"bullshitted|bullshitting|crap|craps|crapped|crapping|crappy|cunt|cunts|"
        r"damn|damns|damned|damning|dick|dicks|dickhead|dickheads|dipshit|dipshits|"
        r"douche|douches|douchebag|douchebags|fuck|fucks|fucked|fucking|fucker|"
        r"fuckers|fuckface|fuckfaces|fuckhead|fuckheads|fuckup|fuckups|goddamn|"
        r"goddamned|hell|horseshit|jackass|jackasses|motherfucker|motherfuckers|"
        r"motherfucked|motherfucking|piss|pisses|pissed|pissing|prick|pricks|"
        r"screw|screws|screwed|screwing|shit|shits|shitted|shitting|shitty|"
        r"wank|wanks|wanked|wanking|wanker|wankers|whore|whores|tits|cock|cocks)\b",
        re.IGNORECASE,
    ),
    "Language.Blasphemy": re.compile(
        r"\b(?:jesus\s+christ|oh\s+god|god\s+damn|goddamn|goddamned|holy\s+shit)\b",
        re.IGNORECASE,
    ),
    "Language.RacialAndBigotedSlurs": re.compile(
        r"\b(?:chink|chinks|cracker|crackers|fag|fags|heeb|heebs|jap|japs|jiz|"
        r"kike|kikes|kraut|krauts|nigger|niggers|pollack|pollacks|wetback|"
        r"wetbacks|wop|wops)\b",
        re.IGNORECASE,
    ),
}

# Explicit NudeNet classes and minimum confidence thresholds for FullNudity confirmation
NUDENET_EXPLICIT_THRESHOLDS: dict[str, float] = {
    "FEMALE_BREAST_EXPOSED": 0.38,
    "FEMALE_GENITALIA_EXPOSED": 0.35,
    "MALE_GENITALIA_EXPOSED": 0.35,
    "BUTTOCKS_EXPOSED": 0.42,
    "ANUS_EXPOSED": 0.35,
}

# Post-filter regexes to suppress recurring VLM false positives on medieval/drama footage
SHIRTLESS_MEN_RE = re.compile(
    r"\b(?:shirtless\s+m[ae]n|male\s+characters.*exposed\s+torsos|shirt\s+open|shaved\s+by)\b",
    re.IGNORECASE,
)
NON_GORY_RE = re.compile(
    r"\b(?:funeral|bandaged\s+body|butchery|kitchen\s+scene.*raw)\b",
    re.IGNORECASE,
)

VLM_PROMPT = """You are a precise media content-filter classifier tagging timestamps for a Jellyfin parental-control filter.
These 5 sequential frames represent a 10-second video clip.

Evaluate the clip for these 3 categories:
- C1 (Sexual Content & Nudity): Explicit sex scenes, implied sex, passionate making out, full or partial female nudity (exposed breasts, buttocks, genitalia), male genitalia, brothel/lingerie scenes, sexual assault.
  NOT C1: Shirtless men in non-sexual contexts (barber, bathing, fighting, desert/beach warriors), fully clothed characters talking, or normal medieval attire.
- C2 (Graphic or Moderate Violence & Gore): Beheadings, severed heads/limbs, dismembered bodies, active gore, bloodied wounds/corpses, stabbings, lethal sword fights, severe injury, frightening undead monsters attacking.
  NOT C2: Peaceful funerals or shrouded bodies with no visible gore, kitchen/butchery food prep, or characters merely carrying swords or riding horses.
- C3 (Substance Use): Explicit drug use, heavy drunkenness or binge drinking.
  NOT C3: Casual wine goblets at a feast table.

Assign the most specific Jellyfin category if flagged (otherwise "None"):
SexAndNudity.Graphic | SexAndNudity.FullNudity | SexAndNudity.PartialNudity | SexAndNudity.ImpliedSex | SexAndNudity.PhysicalIntimacy | Violence.Graphic | Violence.Moderate | Violence.Mild | SubstanceUse.Alcohol | SubstanceUse.Drugs | None

Output ONLY valid JSON on one line (no markdown fences):
{"C1": false, "C2": false, "C3": false, "category": "None", "description": "short factual 1-sentence description"}"""


def format_timestamp(seconds: float) -> str:
    """Format a floating-point timestamp in seconds as ``HH:MM:SS.mmm``.

    Args:
        seconds: Non-negative timestamp in seconds.

    Returns:
        WebVTT/JCF-compliant timestamp string (e.g., ``00:30:10.000``).
    """
    clamped = max(0.0, float(seconds))
    total_ms = int(round(clamped * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def extract_frames(video_path: str, frames_dir: str, width: int = 640) -> list[str]:
    """Extract 1 fps JPEG frames from ``video_path`` using ``ffmpeg``.

    Args:
        video_path: Path to the input video file.
        frames_dir: Directory where ``frame_00001.jpg`` ... files will be written.
        width: Target frame width in pixels (height scales preserving aspect ratio).

    Returns:
        Sorted list of extracted JPEG file paths.

    Raises:
        subprocess.CalledProcessError: If ``ffmpeg`` exits with a non-zero status.
    """
    os.makedirs(frames_dir, exist_ok=True)
    existing = sorted(glob.glob(os.path.join(frames_dir, "frame_*.jpg")))
    if existing:
        return existing

    # Scale to a fixed width (-2 keeps height divisible by 2 for yuv420p) at 1 fps.
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            video_path,
            "-vf",
            f"fps=1,scale={width}:-2",
            "-q:v",
            "3",
            os.path.join(frames_dir, "frame_%05d.jpg"),
        ],
        check=True,
    )
    return sorted(glob.glob(os.path.join(frames_dir, "frame_*.jpg")))


def run_whisper_stage(
    video_path: str,
    model_id: str = "openai/whisper-large-v3-turbo",
    batch_size: int = 8,
    pad_seconds: float = 0.15,
) -> dict[str, Any]:
    """Transcribe audio with word-level timestamps and match profanity rules.

    Uses ``ffmpeg`` to decode raw 16 kHz mono PCM directly (avoiding PyAV version
    mismatches on Colab) and runs Hugging Face ``transformers`` Whisper on CUDA.

    Args:
        video_path: Path to the input video file.
        model_id: Hugging Face Whisper model repository ID.
        batch_size: Chunk batch size for the ASR pipeline (8 fits comfortably on G4;
            use 2 on 24 GB L4 when ``return_timestamps="word"`` is enabled).
        pad_seconds: Pre/post mute padding in seconds around each matched word.

    Returns:
        Dictionary containing ``elapsed_s``, ``word_count``, and ``hits`` (list of
        profanity cue dictionaries).

    Raises:
        subprocess.CalledProcessError: If ``ffmpeg`` fails to decode audio.
    """
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor, pipeline

    t0 = time.time()
    # Decode directly to 16 kHz mono float32 PCM so Whisper skips PyAV container probing.
    pcm = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            video_path,
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "pipe:1",
        ]
    )
    audio_np = np.frombuffer(pcm, dtype=np.float32)

    dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
    w_model = AutoModelForSpeechSeq2Seq.from_pretrained(
        model_id, dtype=dtype, low_cpu_mem_usage=True
    ).to("cuda")
    w_proc = AutoProcessor.from_pretrained(model_id)
    asr = pipeline(
        "automatic-speech-recognition",
        model=w_model,
        tokenizer=w_proc.tokenizer,
        feature_extractor=w_proc.feature_extractor,
        dtype=dtype,
        device="cuda",
        chunk_length_s=30,
        batch_size=batch_size,
    )

    with torch.inference_mode():
        result = asr(
            {"raw": audio_np, "sampling_rate": 16000},
            return_timestamps="word",
            generate_kwargs={"language": "english"},
        )

    hits: list[dict[str, Any]] = []
    chunks = result.get("chunks", [])
    for idx, ch in enumerate(chunks):
        word = ch.get("text", "").strip()
        ts = ch.get("timestamp", (None, None))
        if not ts or ts[0] is None:
            continue
        start_s = float(ts[0])
        end_s = float(ts[1]) if ts[1] is not None else start_s + 0.4
        clean = re.sub(r"[^a-zA-Z']", "", word)
        for category, pattern in PROFANITY_PATTERNS.items():
            if pattern.search(clean):
                context = " ".join(
                    c.get("text", "").strip()
                    for c in chunks[max(0, idx - 4) : min(len(chunks), idx + 5)]
                )
                hits.append(
                    {
                        "start": round(max(0.0, start_s - pad_seconds), 3),
                        "end": round(end_s + pad_seconds, 3),
                        "word": word,
                        "category": category,
                        "channel": "audio",
                        "action": "mute",
                        "context": context,
                    }
                )
                break

    del asr, w_model, w_proc
    gc.collect()
    torch.cuda.empty_cache()

    return {
        "model": model_id,
        "elapsed_s": round(time.time() - t0, 2),
        "word_count": len(chunks),
        "hits": hits,
    }


def run_nudenet_stage(frame_paths: list[str], batch_size: int = 64) -> dict[int, list[tuple[str, float]]]:
    """Run NudeNet ONNX detection across all 1 fps frames for 1-second nudity precision.

    Args:
        frame_paths: Sorted list of 1 fps JPEG frame paths.
        batch_size: Number of frames processed per NudeNet batch.

    Returns:
        Mapping from 0-indexed second offset to list of ``(class_name, score)`` tuples
        for frames meeting ``NUDENET_EXPLICIT_THRESHOLDS``.
    """
    from nudenet import NudeDetector

    detector = NudeDetector()
    nude_secs: dict[int, list[tuple[str, float]]] = {}
    for start_idx in range(0, len(frame_paths), batch_size):
        batch = frame_paths[start_idx : start_idx + batch_size]
        for offset, dets in enumerate(detector.detect_batch(batch)):
            sec = start_idx + offset
            matched = [
                (str(d["class"]), round(float(d["score"]), 3))
                for d in dets
                if d["class"] in NUDENET_EXPLICIT_THRESHOLDS
                and float(d["score"]) >= NUDENET_EXPLICIT_THRESHOLDS[d["class"]]
            ]
            if matched:
                nude_secs[sec] = matched
    return nude_secs


def parse_vlm_response(text: str) -> dict[str, Any]:
    """Parse a JSON moderation response emitted by Qwen3-VL.

    Args:
        text: Raw decoded assistant text from the VLM.

    Returns:
        Dictionary with ``flags`` (``C1``/``C2``/``C3`` booleans), ``category``,
        ``description``, and ``raw`` text.
    """
    flags = {"C1": False, "C2": False, "C3": False}
    category = "None"
    description = ""

    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        raw_json = match.group(0)
        try:
            obj = json.loads(raw_json)
            for key in flags:
                flags[key] = bool(obj.get(key, False))
            category = str(obj.get("category", "None"))
            description = str(obj.get("description", ""))
        except json.JSONDecodeError:
            # Fallback regex recovery when a model emits trailing text or minor syntax noise
            for key in flags:
                if re.search(rf'"{key}"\s*:\s*true', raw_json, re.IGNORECASE):
                    flags[key] = True
            description = text.strip()[:200]
    return {
        "flags": flags,
        "category": category,
        "description": description,
        "raw": text.strip(),
    }


def run_vlm_stage(
    frame_paths: list[str],
    model_id: str = "Qwen/Qwen3-VL-32B-Instruct-FP8",
    window_sec: int = 10,
    batch_size: int = 4,
    checkpoint_path: str | None = None,
) -> dict[str, Any]:
    """Scan 10-second multi-frame windows with Qwen3-VL.

    Samples 5 evenly spaced frames per window (``t+1, t+3, t+5, t+7, t+9``),
    resizes to 448x252 for high throughput, and writes periodic checkpoints if
    ``checkpoint_path`` is provided.

    Args:
        frame_paths: Sorted list of 1 fps JPEG frame paths.
        model_id: Hugging Face Qwen3-VL model ID.
        window_sec: Window duration in seconds (default 10).
        batch_size: Number of windows evaluated per ``model.generate`` batch.
        checkpoint_path: Optional JSON path for incremental checkpointing every 40 windows.

    Returns:
        Dictionary containing ``model``, ``load_s``, ``scan_s``, ``peak_vram_gb``,
        and ``windows`` (per-window parsed classification results).
    """
    from transformers import AutoModelForImageTextToText, AutoProcessor

    t_load = time.time()
    processor = AutoProcessor.from_pretrained(model_id)
    processor.tokenizer.padding_side = "left"
    model = AutoModelForImageTextToText.from_pretrained(
        model_id, dtype="auto", device_map="auto"
    ).eval()
    load_s = round(time.time() - t_load, 2)
    print(f"[VLM] Loaded {model_id} in {load_s}s | VRAM: {torch.cuda.max_memory_allocated()/1e9:.2f} GB", flush=True)

    total_secs = len(frame_paths)
    window_starts = list(range(0, total_secs, window_sec))
    results: list[dict[str, Any]] = []
    t_start = time.time()

    for b_idx in range(0, len(window_starts), batch_size):
        batch_starts = window_starts[b_idx : b_idx + batch_size]
        texts: list[str] = []
        batch_images: list[Image.Image] = []
        for st in batch_starts:
            # Sample 5 evenly spaced frames within the window (0-indexed into frame_paths)
            indices = [min(total_secs - 1, st + k) for k in (0, 2, 4, 6, 8)]
            imgs = [Image.open(frame_paths[i]).convert("RGB").resize((448, 252)) for i in indices]
            content: list[dict[str, Any]] = [{"type": "image", "image": im} for im in imgs]
            content.append({"type": "text", "text": VLM_PROMPT})
            msgs = [{"role": "user", "content": content}]
            texts.append(processor.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True))
            batch_images.extend(imgs)

        inputs = processor(text=texts, images=batch_images, padding=True, return_tensors="pt").to(model.device)
        with torch.inference_mode():
            gen = model.generate(**inputs, max_new_tokens=120, do_sample=False)
        trimmed = [out[len(inp) :] for inp, out in zip(inputs.input_ids, gen)]
        decoded = processor.batch_decode(trimmed, skip_special_tokens=True)

        for st, resp in zip(batch_starts, decoded):
            parsed = parse_vlm_response(resp)
            results.append(
                {
                    "start": st,
                    "end": min(total_secs, st + window_sec),
                    **parsed,
                }
            )

        done = len(results)
        if checkpoint_path and (done % 40 == 0 or done == len(window_starts)):
            elapsed = time.time() - t_start
            print(f"[VLM] {done}/{len(window_starts)} ({elapsed:.1f}s, {done/elapsed:.2f} win/s)", flush=True)
            with open(checkpoint_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "model": model_id,
                        "load_s": load_s,
                        "scan_s": round(elapsed, 2),
                        "peak_vram_gb": round(torch.cuda.max_memory_allocated() / 1e9, 2),
                        "windows": results,
                    },
                    fh,
                    indent=2,
                )

    peak_vram = round(torch.cuda.max_memory_allocated() / 1e9, 2)
    del model, processor
    gc.collect()
    torch.cuda.empty_cache()

    return {
        "model": model_id,
        "load_s": load_s,
        "scan_s": round(time.time() - t_start, 2),
        "peak_vram_gb": peak_vram,
        "windows": results,
    }


def merge_cues(cues: list[dict[str, Any]], gap_seconds: float = 10.0) -> list[dict[str, Any]]:
    """Merge adjacent cues sharing the same channel and category within ``gap_seconds``.

    Args:
        cues: Unmerged list of cue dictionaries containing ``start``, ``end``,
            ``channel``, ``category``, ``action``, and ``description``.
        gap_seconds: Maximum gap in seconds between consecutive cues to merge.

    Returns:
        Chronologically sorted list of merged cue dictionaries.
    """
    ordered = sorted(cues, key=lambda c: (c["channel"], c["category"], c["start"]))
    merged: list[dict[str, Any]] = []
    for cue in ordered:
        if (
            merged
            and merged[-1]["channel"] == cue["channel"]
            and merged[-1]["category"] == cue["category"]
            and cue["start"] - merged[-1]["end"] <= gap_seconds
        ):
            merged[-1]["end"] = max(merged[-1]["end"], cue["end"])
        else:
            merged.append(dict(cue))
    merged.sort(key=lambda c: c["start"])
    return merged


def fuse_and_serialize_jcf(
    title: str,
    year: str,
    source: str,
    whisper_data: dict[str, Any],
    nudenet_secs: dict[int, list[tuple[str, float]]],
    vlm_data: dict[str, Any],
    merge_gap: float = 10.0,
) -> tuple[str, list[dict[str, Any]]]:
    """Fuse Whisper, NudeNet, and VLM outputs into a compliant JCF WebVTT string.

    NudeNet detections confirm explicit ``SexAndNudity.FullNudity`` with 1-second
    precision (requiring either nearby VLM ``C1`` confirmation or confidence >= 0.60
    to eliminate isolated 1-frame false positives).

    Args:
        title: Media title for the ``NOTE`` header.
        year: Release year string for the ``NOTE`` header.
        source: Scanner identifier string for the ``NOTE`` header.
        whisper_data: Output dictionary from :func:`run_whisper_stage`.
        nudenet_secs: Output mapping from :func:`run_nudenet_stage`.
        vlm_data: Output dictionary from :func:`run_vlm_stage`.
        merge_gap: Maximum gap in seconds when merging adjacent same-category video cues.

    Returns:
        Tuple of ``(jcf_text, all_cues)`` where ``jcf_text`` is ready to write to a
        ``.jcf`` sidecar file.
    """
    windows = vlm_data.get("windows", [])
    video_cues: list[dict[str, Any]] = []

    # 1. Exact 1-second NudeNet explicit nudity cues (padded -1s / +2s)
    for sec, detections in sorted(nudenet_secs.items()):
        near_vlm_c1 = any(
            w["flags"].get("C1") and not (w["end"] < sec - 15 or w["start"] > sec + 15)
            for w in windows
        )
        max_score = max(score for _, score in detections)
        if near_vlm_c1 or max_score >= 0.60:
            labels = sorted(set(cls for cls, _ in detections))
            video_cues.append(
                {
                    "start": max(0.0, float(sec - 1)),
                    "end": float(sec + 2),
                    "category": "SexAndNudity.FullNudity",
                    "channel": "video",
                    "action": "skip",
                    "description": f"Explicit nudity ({', '.join(labels)})",
                }
            )

    # 2. Qwen3-VL multi-frame cues with false-positive suppression
    for w in windows:
        desc = w.get("description", "")
        if w["flags"].get("C1") and not SHIRTLESS_MEN_RE.search(desc):
            has_nude = any(w["start"] <= s < w["end"] for s in nudenet_secs)
            raw_cat = w.get("category", "")
            cat = (
                "SexAndNudity.FullNudity"
                if has_nude
                else (raw_cat if raw_cat.startswith("SexAndNudity.") else "SexAndNudity.PhysicalIntimacy")
            )
            video_cues.append(
                {
                    "start": float(w["start"]),
                    "end": float(w["end"]),
                    "category": cat,
                    "channel": "video",
                    "action": "skip",
                    "description": desc[:120],
                }
            )

        if w["flags"].get("C2") and not NON_GORY_RE.search(desc):
            raw_cat = w.get("category", "")
            cat = raw_cat if raw_cat.startswith("Violence.") else "Violence.Moderate"
            video_cues.append(
                {
                    "start": float(w["start"]),
                    "end": float(w["end"]),
                    "category": cat,
                    "channel": "video",
                    "action": "skip",
                    "description": desc[:120],
                }
            )

        if w["flags"].get("C3"):
            raw_cat = w.get("category", "")
            cat = raw_cat if raw_cat.startswith("SubstanceUse.") else "SubstanceUse.Alcohol"
            video_cues.append(
                {
                    "start": float(w["start"]),
                    "end": float(w["end"]),
                    "category": cat,
                    "channel": "video",
                    "action": "skip",
                    "description": desc[:120],
                }
            )

    merged_video = merge_cues(video_cues, gap_seconds=merge_gap)
    audio_cues = [
        {
            "start": float(h["start"]),
            "end": float(h["end"]),
            "category": h["category"],
            "channel": "audio",
            "action": "mute",
            "description": f'Spoken: "{h["word"]}"',
        }
        for h in whisper_data.get("hits", [])
    ]
    all_cues = sorted(merged_video + audio_cues, key=lambda c: c["start"])

    lines = [
        "WEBVTT JCF",
        "",
        "NOTE",
        f"TITLE {title}",
    ]
    if year:
        lines.append(f"YEAR {year}")
    lines.append(f"SOURCE {source}")

    for cue in all_cues:
        lines.extend(
            [
                "",
                f"{format_timestamp(cue['start'])} --> {format_timestamp(cue['end'])}",
                f"description: {cue['description']}",
                f"category: {cue['category']}",
                f"channel: {cue['channel']}",
                f"action: {cue['action']}",
            ]
        )
    return "\n".join(lines) + "\n", all_cues


def main() -> None:
    """CLI entry point for running the full Colab GPU content filter scan."""
    parser = argparse.ArgumentParser(
        description="Scan a video on GPU (Whisper + NudeNet + Qwen3-VL) and emit a Jellyfin .jcf file."
    )
    parser.add_argument("--video", required=True, help="Path to input video (e.g. 480p proxy MP4).")
    parser.add_argument("--output-jcf", required=True, help="Destination path for the generated .jcf file.")
    parser.add_argument("--title", required=True, help="Media title for JCF NOTE metadata.")
    parser.add_argument("--year", default="", help="Release year for JCF NOTE metadata.")
    parser.add_argument(
        "--vlm-model",
        default="Qwen/Qwen3-VL-32B-Instruct-FP8",
        help="Hugging Face Qwen3-VL model ID (use Qwen/Qwen3-VL-8B-Instruct on 24 GB GPUs).",
    )
    parser.add_argument("--whisper-batch-size", type=int, default=8, help="Whisper ASR batch size (8 for G4, 2 for L4).")
    parser.add_argument("--vlm-batch-size", type=int, default=4, help="VLM window batch size.")
    parser.add_argument("--work-dir", default="/content/cf_work", help="Local scratch directory for extracted frames.")
    args = parser.parse_args()

    out_path = Path(args.output_jcf)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    frames_dir = os.path.join(args.work_dir, "frames")

    print(f"[1/4] Extracting 1 fps frames from {args.video}...", flush=True)
    frame_paths = extract_frames(args.video, frames_dir)
    print(f"      {len(frame_paths)} frames ready.", flush=True)

    print("[2/4] Running Whisper large-v3-turbo (word-level profanity)...", flush=True)
    whisper_data = run_whisper_stage(args.video, batch_size=args.whisper_batch_size)
    print(f"      {len(whisper_data['hits'])} profanity hits in {whisper_data['elapsed_s']}s.", flush=True)

    print("[3/4] Running NudeNet (1 fps explicit nudity)...", flush=True)
    nudenet_secs = run_nudenet_stage(frame_paths)
    print(f"      {len(nudenet_secs)} explicit seconds flagged.", flush=True)

    print(f"[4/4] Running {args.vlm_model} across {len(frame_paths)//10 + 1} windows...", flush=True)
    checkpoint_json = str(out_path.with_suffix(".vlm.json"))
    vlm_data = run_vlm_stage(
        frame_paths,
        model_id=args.vlm_model,
        batch_size=args.vlm_batch_size,
        checkpoint_path=checkpoint_json,
    )

    source_tag = f"colab-gpu-{args.vlm_model.split('/')[-1].lower()}+nudenet+whisper"
    jcf_text, all_cues = fuse_and_serialize_jcf(
        title=args.title,
        year=args.year,
        source=source_tag,
        whisper_data=whisper_data,
        nudenet_secs=nudenet_secs,
        vlm_data=vlm_data,
    )
    out_path.write_text(jcf_text, encoding="utf-8")
    print(f"Done! Wrote {len(all_cues)} cues to {out_path}", flush=True)


if __name__ == "__main__":
    main()
