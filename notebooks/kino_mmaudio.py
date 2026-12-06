"""MMAudio video-to-audio ("Lägg till ljud") for the KINO session worker (Colab/Kaggle T4 16 GB, sm75, SFW only).

MMAudio (CVPR 2025, Rex Cheng, Univ. of Illinois + Sony AI; code MIT, weights CC-BY-NC 4.0 — fine for KINO's private
use) makes sound that is *synchronised* to a video from a short text prompt ("concert crowd cheering, applause"), or
sound from text alone. Upstream: https://github.com/hkchengrex/MMAudio . Model `large_44k_v2`, 44.1 kHz, ~6 GB VRAM in
16-bit, 8 s per window. Weak at music and speech (gibberish) — the default negative prompt is "music, speech, singing".

Lazy, first job only (or `MMAUDIO_PREFETCH` in the notebook):
  * own uv venv (Python 3.10, torch 2.5.1, open_clip, timm, av …) so MuseTalk / LTX / LatentSync keep their own torch
  * code pinned to MMAUDIO_COMMIT (tarball; upstream's `pip install -e .` pulls gradio, tensorboard, training deps that
    a worker does not need, so the code is used straight from its folder instead — same imports, nothing else changes)
  * weights: mmaudio_large_44k_v2.pth (4.1 GB, Hugging Face hkchengrex/MMAudio), v1-44.pth (1.2 GB) and
    synchformer_state_dict.pth (0.95 GB) from the MMAudio GitHub release, MD5-checked; plus apple/DFN5B-CLIP-ViT-H-14-384
    (~4 GB, fetched by open_clip itself into the engine's own HF cache)

The model is loaded inside the subprocess for the job and gone from VRAM when it exits, so it never competes with the
other engines; the worker also unloads MuseTalk/Qwen3.8 before it starts.

KINO changes to upstream `demo.py` (in `_run`, the code itself is untouched):
  * dtype by card: bf16 on Ampere+, fp16 on Turing (T4 has no bf16 units); if the audio comes out as NaN/silence the
    window is redone in fp32 (the 1B model is ~4 GB in fp32, it still fits)
  * clips longer than one window are cut into ~8 s windows (0.5 s overlap) and cross-faded (equal power), cap 60 s
  * the models are loaded once per job, not once per window; no md5 pass over the 4 GB checkpoint (upstream reads the whole
    file into RAM for it)

Everything above `# ---- inside the venv` is plain Python so the notebook and the tests can import it.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.request
from pathlib import Path

MMAUDIO_COMMIT = "974010a026c731054592d8f777218bd9d85a6c24"
MMAUDIO_TARBALL = f"https://codeload.github.com/hkchengrex/MMAudio/tar.gz/{MMAUDIO_COMMIT}"
VARIANT = "large_44k_v2"
CLIP_REPO = "apple/DFN5B-CLIP-ViT-H-14-384"
GH = "https://github.com/hkchengrex/MMAudio/releases/download/v0.1/"
# (path under code/, url, md5, bytes) — md5 values are upstream's own (mmaudio/utils/download_utils.py)
WEIGHTS = [
    ("weights/mmaudio_large_44k_v2.pth", "https://huggingface.co/hkchengrex/MMAudio/resolve/main/weights/mmaudio_large_44k_v2.pth",
     "01ad4464f049b2d7efdaa4c1a59b8dfe", 4122474715),
    ("ext_weights/v1-44.pth", GH + "v1-44.pth", "fab020275fa44c6589820ce025191600", 1221942998),
    ("ext_weights/synchformer_state_dict.pth", GH + "synchformer_state_dict.pth", "5b2f5594b0730f70e41e549b7c94390c", 950058171),
]
WINDOW = 8.0          # seconds per generation window (the model's training length)
OVERLAP = 0.5         # cross-fade between windows
MAX_SECONDS = 60      # cap per job (8 windows)
MIN_SECONDS = 1.0
NEED_GB = 24.0        # venv ~7 GB + weights ~6.3 GB + CLIP ~4 GB + room for clips
MIN_VRAM_MB = 7000    # ~6 GB for the model in 16-bit
DEFAULT_NEGATIVE = "music, speech, singing"
FPS = 25
PIP_PACKAGES = [
    "torch==2.5.1", "torchvision==0.20.1", "numpy==1.26.4", "pillow", "scipy", "tqdm", "einops",
    "open_clip_torch>=2.29.0", "timm>=1.0.12", "av>=14.0.1", "torchdiffeq>=0.2.5", "librosa>=0.8.1",
    "colorlog", "requests", "huggingface_hub>=0.26", "omegaconf",
]
PIN = "mmaudio:" + MMAUDIO_COMMIT[:12] + ":" + str(len(PIP_PACKAGES))
_lock = threading.Lock()
_setup_lock = threading.Lock()


def eprint(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- pure helpers (tested)

def clamp_seconds(seconds, probed=None, has_video: bool = True) -> float:
    """How many seconds to generate. A video decides for itself (probed length) but is capped; text-only uses `seconds`."""
    if has_video and probed and float(probed) > 0:
        s = float(probed)
        if seconds and float(seconds) > 0:
            s = min(s, float(seconds))
    else:
        s = float(seconds or WINDOW)
    return max(MIN_SECONDS, min(float(MAX_SECONDS), s))


def plan_windows(total, window: float = WINDOW, overlap: float = OVERLAP):
    """[(start, length)] covering `total` seconds in windows of at most `window` s that overlap by `overlap` s.
    One window if it fits (a second of slack is fine for the model); otherwise n equal windows (so the last one is
    never a tiny sliver)."""
    t = max(0.0, float(total))
    if t <= window + 1.0 + 1e-6:
        return [(0.0, round(t, 3))]
    n = int(math.ceil((t - overlap) / (window - overlap)))
    step = (t - overlap) / n
    out = []
    for k in range(n):
        start = k * step
        length = step + overlap if k < n - 1 else t - start
        out.append((round(start, 3), round(min(length, window + 1.0), 3)))
    return out


def crossfade_chunks(chunks, starts, sr: int, total_seconds: float):
    """Join audio windows (list of 1-D numpy arrays) placed at `starts` (s) into one array of total_seconds, with
    equal-power fades where neighbours overlap. Needs numpy (always present where this runs)."""
    import numpy as np
    n_total = int(round(total_seconds * sr))
    out = np.zeros(n_total, dtype=np.float32)
    for k, (c, s) in enumerate(zip(chunks, starts)):
        c = np.asarray(c, dtype=np.float32).copy()
        off = int(round(s * sr))
        if off >= n_total:
            continue
        if k > 0:  # fade in over the overlap with the previous window
            prev_end = int(round(starts[k - 1] * sr)) + len(chunks[k - 1])
            ov = max(0, min(len(c), prev_end - off))
            if ov > 1:
                t = np.linspace(0.0, 1.0, ov, dtype=np.float32)
                c[:ov] *= np.sin(t * np.pi / 2)
        if k < len(chunks) - 1:  # fade out over the overlap with the next window
            nxt = int(round(starts[k + 1] * sr))
            ov = max(0, min(len(c), off + len(c) - nxt))
            if ov > 1:
                t = np.linspace(0.0, 1.0, ov, dtype=np.float32)
                c[-ov:] *= np.cos(t * np.pi / 2)
        end = min(n_total, off + len(c))
        out[off:end] += c[:end - off]
    return out


def pick_dtypes(capability, cuda: bool = True):
    """Dtype attempts in order. bf16 needs Ampere (sm80+); Turing/Volta use fp16; every list ends in fp32."""
    if not cuda or not capability:
        return ["fp32"]
    major = int(capability[0])
    if major >= 8:
        return ["bf16", "fp32"]
    if major >= 7:
        return ["fp16", "fp32"]
    return ["fp32"]


def audio_is_bad(peak, finite: bool) -> bool:
    """NaN/inf or (near) silence from a half-precision run means that precision does not work on this card."""
    return (not finite) or float(peak) < 1e-4


def clean_prompt(text, limit: int = 300) -> str:
    return " ".join(str(text or "").split())[:limit]


def cut_cmd(src: Path, out: Path, start: float, length: float):
    """ffmpeg command for one window: video only, 25 fps, small (MMAudio looks at 384 px CLIP and 224 px sync frames)."""
    return ["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{length:.3f}", "-an",
            "-vf", f"fps={FPS},scale=-2:'min(384,ih)',format=yuv420p", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", str(out)]


def to_flac_cmd(wav: Path, out: Path):
    return ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(wav), "-ac", "1", "-sample_fmt", "s16", "-c:a", "flac", str(out)]


def md5_file(path: Path, chunk: int = 8 * 1024 * 1024) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def gpu_vram_mb() -> int:
    try:
        out = subprocess.check_output(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                                      text=True, timeout=8).strip().splitlines()
        return max(int(float(x)) for x in out if x.strip())
    except Exception:
        return 0


def fits(vram_mb, free_disk_gb, installed: bool = False):
    """(ok, reason). Advertised only if the card has room for the model and the disk for venv + weights."""
    if not vram_mb or int(vram_mb) < MIN_VRAM_MB:
        return False, f"för lite grafikminne ({int(vram_mb or 0)} MB, behöver {MIN_VRAM_MB})"
    if not installed and float(free_disk_gb or 0) < NEED_GB:
        return False, f"för lite disk ({float(free_disk_gb or 0):.0f} GB ledigt, behöver ca {NEED_GB:.0f} GB)"
    return True, "ok"


# ---------------------------------------------------------------- notebook side

def enabled() -> bool:
    return os.environ.get("KINO_MMAUDIO", "1") != "0"


def paths():
    import kino_venv as kv  # type: ignore
    home, free, ok = kv.pick_home("mmaudio", NEED_GB)
    return {"home": home, "venv": home / "venv", "code": home / "code", "cache": home / "cache",
            "free_gb": free, "disk_ok": ok}


def _weights_done(code: Path) -> bool:
    return all((code / rel).exists() and (code / rel).stat().st_size > 0 for rel, _, _, _ in WEIGHTS)


def is_ready() -> bool:
    p = paths()
    try:
        return ((p["venv"] / ".kino_ready").read_text().strip() == PIN
                and (p["code"] / ".kino_commit").read_text().strip() == MMAUDIO_COMMIT
                and _weights_done(p["code"])
                and (p["cache"] / ".clip_ok").exists())
    except Exception:
        return False


def wanted() -> tuple:
    """(advertise?, reason) — checked once at registration."""
    if not enabled():
        return False, "avstängd (MMAUDIO = False)"
    if os.environ.get("KINO_WORKER_MOCK") == "1":
        return True, "mock"
    p = paths()
    return fits(gpu_vram_mb(), p["free_gb"], installed=is_ready() or _weights_done(p["code"]))


def _ensure_code(code: Path):
    marker = code / ".kino_commit"
    if marker.exists() and marker.read_text().strip() == MMAUDIO_COMMIT and (code / "mmaudio").is_dir():
        return code
    eprint("MMAudio: hämtar koden", MMAUDIO_COMMIT[:8])
    tmp = Path(tempfile.mkdtemp(prefix="mmaudio-src-"))
    tgz = tmp / "src.tgz"
    urllib.request.urlretrieve(MMAUDIO_TARBALL, tgz)
    with tarfile.open(tgz) as tf:
        try:
            tf.extractall(tmp, filter="data")
        except TypeError:
            tf.extractall(tmp)
    src = next(p for p in tmp.iterdir() if p.is_dir() and p.name.startswith("MMAudio"))
    keep = []
    if code.exists():  # a new commit keeps the (big) weights it already has
        for rel, _, _, _ in WEIGHTS:
            f = code / rel
            if f.exists():
                keep.append((rel, tmp / ("keep_" + Path(rel).name)))
                shutil.move(str(f), str(keep[-1][1]))
        shutil.rmtree(code, ignore_errors=True)
    shutil.move(str(src), str(code))
    for rel, f in keep:
        (code / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), str(code / rel))
    marker.write_text(MMAUDIO_COMMIT)
    shutil.rmtree(tmp, ignore_errors=True)
    return code


def _download(url: str, dest: Path, md5: str, size: int, log=eprint):
    """Stream to a .part file, verify MD5, then move into place (a half download is never mistaken for the weights)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size == size and md5_file(dest) == md5:
        return
    part = dest.with_name(dest.name + ".part")
    log(f"MMAudio: hämtar {dest.name} ({size / 1e9:.1f} GB)")
    req = urllib.request.Request(url, headers={"User-Agent": "kino-session-worker/1.0"})
    with urllib.request.urlopen(req, timeout=120) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    if md5_file(part) != md5:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"MMAudio: {dest.name} hade fel kontrollsumma efter nedladdning – försöker igen vid nästa jobb")
    part.replace(dest)


def _ensure_weights(code: Path, log=eprint):
    for rel, url, md5, size in WEIGHTS:
        _download(url, code / rel, md5, size, log)


def ensure(log=eprint):
    """venv + code + weights + CLIP (disk/network only, no VRAM). Thread-safe, idempotent."""
    import kino_venv as kv  # type: ignore
    p = paths()
    if not p["disk_ok"] and not is_ready():
        raise RuntimeError(f"MMAudio behöver ca {NEED_GB:.0f} GB ledigt, bara {p['free_gb']:.1f} GB finns på {p['home'].parent}.")
    with _setup_lock:
        p["home"].mkdir(parents=True, exist_ok=True)
        py = kv.ensure_venv(p["venv"], PIP_PACKAGES, PIN, "MMAudio", _lock, log)
        _ensure_code(p["code"])
        _ensure_weights(p["code"], log)
        flag = p["cache"] / ".clip_ok"
        if not flag.exists():
            log(f"MMAudio: hämtar CLIP ({CLIP_REPO}, ca 4 GB)")
            rc, tail = kv.run_logged([py, str(Path(__file__).resolve()), "fetch-clip"], env=kv.lib_env(p["venv"], p["cache"]),
                                     cwd=p["code"], timeout=3600, prefix="mmaudio")
            if rc != 0:
                raise RuntimeError(f"MMAudio: kunde inte hämta CLIP: {kv.error_tail(tail) or rc}")
            flag.parent.mkdir(parents=True, exist_ok=True)
            flag.write_text("ok")
    return py, p


def prefetch(log=eprint):
    ensure(log)
    log("MMAudio redo (miljö + vikter hämtade)")


def _probe(path) -> float:
    try:
        return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                              "-of", "default=nw=1:nk=1", str(path)], text=True, timeout=30).strip())
    except Exception:
        return 0.0


def run(video, work: Path, prompt: str = "", negative=None, seconds=None, seed: int = 42, cfg: float = 4.5,
        steps: int = 25, timeout: int = 3300) -> Path:
    """video: an mp4 (or None for text-to-audio). Returns a mono 44.1 kHz FLAC of the generated sound (not mixed with
    anything — KINO's server mixes it with the clip's own audio, or replaces it, at the volume you chose)."""
    import kino_venv as kv  # type: ignore
    py, p = ensure()
    work = Path(work).resolve()  # the engine runs with cwd = its code folder, so every path must be absolute
    work.mkdir(parents=True, exist_ok=True)
    src = Path(video).resolve() if video and Path(video).exists() else None
    total = clamp_seconds(seconds, _probe(src) if src else None, has_video=src is not None)
    wins = plan_windows(total)
    neg = DEFAULT_NEGATIVE if negative is None else clean_prompt(negative)
    clips = []
    for k, (start, length) in enumerate(wins):
        if src is None:
            clips.append({"start": start, "length": length, "video": None})
            continue
        cp = work / f"win{k}.mp4"
        subprocess.check_call(cut_cmd(src, cp, start, length), timeout=300)
        clips.append({"start": start, "length": length, "video": str(cp)})
    wav = work / "mm_raw.wav"
    opts = {"variant": os.environ.get("KINO_MMAUDIO_VARIANT", VARIANT), "prompt": clean_prompt(prompt), "negative": neg,
            "seed": int(seed), "cfg": float(cfg), "steps": int(steps), "total": total, "windows": clips, "out": str(wav)}
    (work / "mm_opts.json").write_text(json.dumps(opts))
    eprint(f"MMAudio: startar ({total:.1f} s, {len(wins)} fönster, {'video' if src else 'bara text'})")
    rc, tail = kv.run_logged([py, str(Path(__file__).resolve()), "run", "--opts", str(work / "mm_opts.json")],
                             env=kv.lib_env(p["venv"], p["cache"]), cwd=p["code"], timeout=timeout, prefix="mmaudio")
    if rc != 0 or not wav.exists() or wav.stat().st_size == 0:
        raise RuntimeError(f"MMAudio misslyckades: {kv.error_tail(tail) or rc}")
    out = work / "mmaudio.flac"
    subprocess.check_call(to_flac_cmd(wav, out), timeout=300)
    return out


# ---------------------------------------------------------------- inside the venv

def _fetch_clip():
    import open_clip
    from open_clip import create_model_from_pretrained
    create_model_from_pretrained(f"hf-hub:{CLIP_REPO}", return_transform=False)
    open_clip.get_tokenizer("ViT-H-14-378-quickgelu")
    print("KINO MMAudio: CLIP hämtad", flush=True)


def _run(opts_path: str):
    opts = json.loads(Path(opts_path).read_text())
    import numpy as np
    import torch
    from scipy.io import wavfile
    from mmaudio.eval_utils import all_model_cfg, generate, load_video
    from mmaudio.model.flow_matching import FlowMatching
    from mmaudio.model.networks import get_my_mmaudio
    from mmaudio.model.utils.features_utils import FeaturesUtils

    torch.backends.cuda.matmul.allow_tf32 = True
    torch.backends.cudnn.allow_tf32 = True
    cuda = torch.cuda.is_available()
    device = "cuda" if cuda else "cpu"
    cap = torch.cuda.get_device_capability() if cuda else None
    model = all_model_cfg[opts["variant"]]
    for f in (model.model_path, model.vae_path, model.bigvgan_16k_path, model.synchformer_ckpt):
        if f is not None and not Path(f).exists():  # only for test variants; the default files are placed by the worker
            from mmaudio.utils.download_utils import download_model_if_needed
            download_model_if_needed(Path(f))
    seq_cfg = model.seq_cfg
    sr = seq_cfg.sampling_rate
    names = {"bf16": torch.bfloat16, "fp16": torch.float16, "fp32": torch.float32}
    print(f"KINO MMAudio {opts['variant']}: {torch.cuda.get_device_name() if cuda else 'CPU'}, torch {torch.__version__}", flush=True)

    def build(dtype):
        net = get_my_mmaudio(model.model_name).to(device, dtype).eval()
        net.load_weights(torch.load(model.model_path, map_location=device, weights_only=True))
        fu = FeaturesUtils(tod_vae_ckpt=model.vae_path, synchformer_ckpt=model.synchformer_ckpt, enable_conditions=True,
                           mode=model.mode, bigvgan_vocoder_ckpt=model.bigvgan_16k_path, need_vae_encoder=False)
        return net, fu.to(device, dtype).eval()

    def window_audio(net, fu, dtype, w, k):
        fm = FlowMatching(min_sigma=0, inference_mode="euler", num_steps=int(opts["steps"]))
        rng = torch.Generator(device=device)
        rng.manual_seed(int(opts["seed"]) + k)
        dur = float(w["length"])
        if w.get("video"):
            vi = load_video(Path(w["video"]), dur)
            clip_frames, sync_frames, dur = vi.clip_frames.unsqueeze(0), vi.sync_frames.unsqueeze(0), vi.duration_sec
        else:
            clip_frames = sync_frames = None
        seq_cfg.duration = dur
        net.update_seq_lengths(seq_cfg.latent_seq_len, seq_cfg.clip_seq_len, seq_cfg.sync_seq_len)
        with torch.inference_mode():
            audios = generate(clip_frames, sync_frames, [opts["prompt"]], negative_text=[opts["negative"]], feature_utils=fu,
                              net=net, fm=fm, rng=rng, cfg_strength=float(opts["cfg"]))
        return audios.float().cpu()[0].numpy().reshape(-1), dur

    chunks = starts = None
    for attempt in pick_dtypes(cap, cuda):
        dtype = names[attempt]
        net, fu = build(dtype)
        chunks, starts, bad = [], [], False
        for k, w in enumerate(opts["windows"]):
            a, dur = window_audio(net, fu, dtype, w, k)
            peak = float(np.max(np.abs(a))) if a.size else 0.0
            if audio_is_bad(peak, bool(np.isfinite(a).all())) and attempt != "fp32":
                print(f"KINO MMAudio: {attempt} gav {'NaN' if not np.isfinite(a).all() else 'tystnad'} – provar fp32", flush=True)
                bad = True
                break
            chunks.append(a)
            starts.append(float(w["start"]))
            print(f"KINO MMAudio: fönster {k + 1}/{len(opts['windows'])} klart ({attempt})", flush=True)
        if cuda:
            print(f"KINO MMAudio: topp-VRAM {torch.cuda.max_memory_allocated() / 1e9:.1f} GB", flush=True)
        del net, fu
        if cuda:
            torch.cuda.empty_cache()
        if not bad:
            break
    if not chunks:
        raise RuntimeError("MMAudio gav inget ljud")
    mix = crossfade_chunks(chunks, starts, sr, float(opts["total"]))
    mix = np.nan_to_num(mix)
    peak = float(np.max(np.abs(mix))) if mix.size else 0.0
    if peak > 0.98:
        mix = mix * (0.98 / peak)
    wavfile.write(opts["out"], sr, mix.astype(np.float32))
    print(f"KINO MMAudio klar: {len(mix) / sr:.1f} s, {sr} Hz", flush=True)


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run")
    r.add_argument("--opts", required=True)
    sub.add_parser("fetch-clip")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        sys.path.insert(0, os.getcwd())
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        _run(a.opts)
    elif a.cmd == "fetch-clip":
        sys.path.insert(0, os.getcwd())
        _fetch_clip()
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
