#!/usr/bin/env python3
"""
Upscale any video to near-4K and enhance it — v2, improved.

Shorts-aware: a vertical 1080x1920 Short is upscaled to 2160x3840
(vertical 4K), a landscape video to 3840x2160. Used by pipeline.py
as the final pass before upload — see upscale_video() below.

What's new in v2:
  1. Auto GPU detection — uses NVENC / VideoToolbox / QSV / VAAPI if
     your PC has it, so it's 3-5x faster. Falls back to CPU (libx264)
     automatically, and retries on CPU if the GPU encode fails.
  2. Smarter scaling — if a video is already 4K or bigger it is NOT
     upscaled again, it's just enhanced. No wasted work, no softening.
  3. Better cleanup — deblock + deband remove blockiness and banding
     in skies/gradients, before sharpening. Denoise now has
     light / normal / strong levels instead of just on/off.
  4. Live progress — shows % done while ffmpeg runs, not just silence.
  5. More control — --target 1080p/1440p/4k/8k, --codec, --crf,
     --sharpen, --jobs for parallel batch, --recursive, --force.
  6. Safer batch — skips files that are already done, unless --force.

Honest note: upscaling cannot invent true 4K detail that was
never in the source. It makes a 720p / 1080p video look much
cleaner and sharper on a 4K screen - close to 4K, not native 4K.
For true AI detail, use Real-ESRGAN / Topaz as a second step.

Requirements:
  - Python 3.8+
  - ffmpeg + ffprobe installed and on your PATH
    Windows:  choco install ffmpeg  (or download from ffmpeg.org)
    macOS:    brew install ffmpeg
    Linux:    sudo apt install ffmpeg

Usage:
  python video_upscale_to_4k.py video.mp4
  python video_upscale_to_4k.py video.mp4 -o video_4k.mp4 --target 4k
  python video_upscale_to_4k.py video.mp4 --mode quality --denoise strong
  python video_upscale_to_4k.py ./my_videos/ --batch --jobs 2 --recursive
  python video_upscale_to_4k.py video.mp4 --codec auto --crf 18
"""

import argparse
import concurrent.futures
import json
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}
TARGETS = {
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "4k": (3840, 2160),
    "8k": (7680, 4320),
}
def target_size_for(in_w, in_h, target="4k"):
    """Return (w, h) for target, swapped for vertical video.

    1080x1920 Short -> (2160, 3840). 1920x1080 video -> (3840, 2160).
    Unknown size -> landscape default.
    """
    w, h = TARGETS[target]
    if in_w and in_h and in_h > in_w:
        return (h, w)
    return (w, h)


DENOISE_SETTINGS = {
    # luma_spatial, luma_temporal, chroma_spatial, chroma_temporal
    "light": "hqdn3d=1.0:1.0:4:4",
    "normal": "hqdn3d=1.5:1.5:6:6",
    "strong": "hqdn3d=3.0:3.0:8:8",
}


def check_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            print(f"ERROR: '{tool}' not found. Install ffmpeg and try again.")
            print("  Windows: choco install ffmpeg")
            print("  macOS:   brew install ffmpeg")
            print("  Linux:   sudo apt install ffmpeg")
            sys.exit(1)


def available_encoders() -> set:
    """Return the set of video encoders this ffmpeg build supports."""
    try:
        out = subprocess.check_output(
            ["ffmpeg", "-hide_banner", "-encoders"], text=True,
            stderr=subprocess.STDOUT, timeout=15,
        )
        # lines look like: " V..... h264_nvenc  NVIDIA NVENC H.264 encoder"
        return set(re.findall(r"\b([a-z0-9_]+_(?:nvenc|videotoolbox|qsv|vaapi))\b", out))
    except Exception:
        return set()


def _gpu_present(kind: str) -> bool:
    """True only if the hardware for a GPU encoder is actually present.

    ffmpeg lists NVENC/VAAPI/QSV even on machines with no GPU, so
    picking them blindly fails on every encode (e.g. GitHub Actions
    runners). Check for the device/driver first.
    """
    import os
    if "nvenc" in kind:
        return shutil.which("nvidia-smi") is not None or bool(
            list(pathlib.Path("/dev").glob("nvidia*")))
    if "vaapi" in kind or "qsv" in kind:
        return os.path.exists("/dev/dri")
    return True  # videotoolbox: macOS always has it


def pick_encoder(requested: str, encoders: set) -> str:
    """Pick the best encoder. 'auto' tries GPU first, then CPU."""
    if requested != "auto":
        return requested
    # Prefer GPU on each OS, in order
    system = platform.system()
    candidates = []
    if system == "Darwin":
        candidates = ["h264_videotoolbox", "hevc_videotoolbox"]
    elif system == "Windows":
        candidates = ["h264_nvenc", "hevc_nvenc", "h264_qsv"]
    else:  # Linux
        candidates = ["h264_nvenc", "hevc_nvenc", "h264_vaapi", "h264_qsv"]
    for enc in candidates:
        if enc in encoders and _gpu_present(enc):
            print(f"  GPU encoder found: {enc} (faster)")
            return enc
    return "libx264"


def encoder_args(encoder: str, preset: str, crf: int) -> list:
    """Return ffmpeg args for an encoder. CRF means quality, lower = better."""
    if "nvenc" in encoder:
        # NVENC uses CQ instead of CRF, p7 is its slowest/best preset
        return ["-c:v", encoder, "-preset", "p7" if preset == "slow" else "p5",
                "-cq", str(crf), "-rc", "vbr"]
    if "videotoolbox" in encoder:
        # 0-100, higher = better. 75 is a good 4K balance.
        return ["-c:v", encoder, "-q:v", "75", "-allow_sw", "1"]
    if "qsv" in encoder or "vaapi" in encoder:
        return ["-c:v", encoder, "-preset", preset,
                "-global_quality", str(crf)]
    if encoder in ("libx265", "hevc"):
        return ["-c:v", "libx265", "-preset", preset, "-crf", str(crf),
                "-tag:v", "hvc1"]
    # Default: libx264
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]


def get_info(path: Path) -> dict:
    """Return width/height/duration via ffprobe, or {} on failure."""
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
        "-show_streams", "-show_format", str(path),
    ]
    try:
        out = subprocess.check_output(cmd, text=True)
        data = json.loads(out)
        video = next(s for s in data["streams"] if s["codec_type"] == "video")
        return {
            "width": int(video["width"]),
            "height": int(video["height"]),
            "duration": float(data["format"].get("duration", 0)),
        }
    except Exception:
        return {}


def build_filter(target_w: int, target_h: int, info: dict,
                 mode: str, denoise: str, sharpen: float) -> str:
    """
    Build the ffmpeg video filter chain, in order:
    deblock -> scale -> pad -> denoise -> deband -> unsharp -> eq
    If the input is already at/above target, scaling is skipped.
    """
    in_w = info.get("width", 0)
    in_h = info.get("height", 0)
    needs_upscale = not (in_w and in_h and in_w >= target_w and in_h >= target_h)

    filters = ["deblock=filter=strong:block=8"]  # remove blocky edges first
    if needs_upscale:
        filters.append(
            f"scale={target_w}:{target_h}:flags=lanczos:"
            "force_original_aspect_ratio=decrease"
        )
        filters.append(f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2")
    filters.append("format=yuv420p")

    if denoise != "none":
        filters.append(DENOISE_SETTINGS[denoise])

    # deband fixes banding in skies and smooth gradients
    filters.append("deband=1thr=0.02:2thr=0.02:3thr=0.02:4thr=0.02")

    if mode == "quality":
        filters.append(f"unsharp=5:5:{sharpen}:5:5:0.0")
        filters.append("eq=contrast=1.05:saturation=1.08:brightness=0.01")
    else:  # fast
        filters.append(f"unsharp=5:5:{sharpen * 0.7}:5:5:0.0")
        filters.append("eq=contrast=1.03:saturation=1.05")
    return ",".join(filters)


def run_ffmpeg(cmd: list, duration: float) -> int:
    """Run ffmpeg and show live % progress. Returns its exit code."""
    # -progress pipe:1 makes ffmpeg print out_time_ms lines we can read
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    last_pct = -1
    assert proc.stdout is not None
    for line in proc.stdout:
        if duration and "out_time_ms=" in line:
            try:
                ms = int(line.split("=", 1)[1].strip())
                pct = min(100, int(ms / (duration * 1_000_000) * 100))
                if pct != last_pct and pct % 5 == 0:
                    print(f"\r  Progress: {pct}%", end="", flush=True)
                    last_pct = pct
            except ValueError:
                pass
    proc.wait()
    print("\r  Progress: 100%" if proc.returncode == 0 else "")
    return proc.returncode


def upscale_one(input_path: Path, output_path: Path, target: str,
                mode: str, denoise: str, sharpen: float,
                codec: str, crf: int, force: bool) -> bool:
    info0 = get_info(input_path)
    target_w, target_h = target_size_for(
        info0.get("width", 0), info0.get("height", 0), target)
    if output_path.exists() and not force:
        print(f"  Skipped (already exists, use --force to redo): {output_path.name}")
        return True

    info = info0
    if info:
        already = info["width"] >= target_w and info["height"] >= target_h
        action = "enhancing (already 4K+)" if already else \
            f"{info['width']}x{info['height']} -> {target_w}x{target_h}"
        print(f"  Input: {action}")
    else:
        print("  Input: (could not read resolution, continuing anyway)")

    preset = "slow" if mode == "quality" else "medium"
    encoders = available_encoders()
    encoder = pick_encoder(codec, encoders)

    def make_cmd(enc: str) -> list:
        return [
            "ffmpeg", "-y", "-hide_banner",
            "-i", str(input_path),
            "-vf", build_filter(target_w, target_h, info, mode, denoise, sharpen),
            *encoder_args(enc, preset, crf),
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",          # keep original audio untouched
            "-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats",
            str(output_path),
        ]

    print(f"  Output: {output_path}  (encoder: {encoder}, CRF {crf})")
    start = time.time()
    code = run_ffmpeg(make_cmd(encoder), info.get("duration", 0))

    # If GPU failed, retry once on CPU — don't lose the whole job
    if code != 0 and encoder != "libx264":
        print("  GPU encode failed, retrying on CPU (libx264)...")
        code = run_ffmpeg(make_cmd("libx264"), info.get("duration", 0))

    elapsed = time.time() - start
    if code == 0 and output_path.exists():
        size_mb = output_path.stat().st_size / (1024 * 1024)
        print(f"  Done in {elapsed:.0f}s! {size_mb:.1f} MB\n")
        return True
    print(f"  FAILED for {input_path}\n")
    return False


def upscale_video(input_path, output_path=None, target="4k",
                  mode="quality", denoise="normal", sharpen=1.0,
                  codec="auto", crf=18):
    """Library entry point for pipeline.py — fail-open.

    Upscales one finished Short/video and returns the path of the
    upscaled file. On ANY failure returns str(input_path) unchanged,
    so the pipeline can still upload the un-upscaled file.
    Never raises, never calls sys.exit().
    """
    try:
        in_p = Path(input_path)
        if output_path is None:
            output_path = in_p.with_name(f"{in_p.stem}_{target}{in_p.suffix}")
        ok = upscale_one(in_p, Path(output_path), target, mode,
                         denoise, sharpen, codec, crf, force=True)
        if ok and Path(output_path).exists():
            return str(output_path)
    except Exception as e:
        print(f"[upscale] failed, using original file: {e}")
    return str(input_path)


def find_videos(folder: Path, recursive: bool) -> list:
    pattern = folder.rglob("*") if recursive else folder.iterdir()
    return sorted(
        p for p in pattern
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Upscale video to near-4K and enhance it.")
    parser.add_argument("input", help="Video file, or folder if --batch is used")
    parser.add_argument("-o", "--output", help="Output file (single-file mode only)")
    parser.add_argument("--batch", action="store_true",
                        help="Process every video in the input folder")
    parser.add_argument("--recursive", action="store_true",
                        help="With --batch, also search subfolders")
    parser.add_argument("--jobs", type=int, default=1,
                        help="Parallel jobs in batch mode (default 1, try 2)")
    parser.add_argument("--target", choices=list(TARGETS), default="4k",
                        help="Target size (default 4k = 3840x2160)")
    parser.add_argument("--mode", choices=["fast", "quality"], default="quality",
                        help="quality = slower, sharper (default). fast = quicker encode.")
    parser.add_argument("--denoise", choices=["none", "light", "normal", "strong"],
                        default="normal", help="Denoise strength (default normal)")
    parser.add_argument("--sharpen", type=float, default=1.0,
                        help="Sharpen strength 0.5-2.0 (default 1.0)")
    parser.add_argument("--codec", default="auto",
                        help="auto (default), libx264, libx265, h264_nvenc, h264_videotoolbox...")
    parser.add_argument("--crf", type=int, default=18,
                        help="Quality 0-51, lower = better (default 18)")
    parser.add_argument("--force", action="store_true",
                        help="Redo files even if the output already exists")
    args = parser.parse_args()

    if not 0 <= args.crf <= 51:
        print("ERROR: --crf must be 0-51")
        sys.exit(1)
    if not 0.5 <= args.sharpen <= 2.0:
        print("ERROR: --sharpen must be 0.5-2.0")
        sys.exit(1)

    check_ffmpeg()
    in_path = Path(args.input)
    if not in_path.exists():
        print(f"ERROR: not found: {in_path}")
        sys.exit(1)

    if args.batch:
        if not in_path.is_dir():
            print("ERROR: --batch needs a folder as input.")
            sys.exit(1)
        files = find_videos(in_path, args.recursive)
        if not files:
            print(f"No videos found in {in_path}")
            sys.exit(0)
        print(f"Found {len(files)} video(s). Target: {args.target} "
              f"({TARGETS[args.target][0]}x{TARGETS[args.target][1]})\n")
        ok = 0
        start = time.time()
        if args.jobs > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as ex:
                results = list(ex.map(
                    lambda f: upscale_one(
                        f, f.with_name(f"{f.stem}_{args.target}{f.suffix}"),
                        args.target, args.mode, args.denoise, args.sharpen,
                        args.codec, args.crf, args.force),
                    files))
            ok = sum(results)
        else:
            for f in files:
                out = f.with_name(f"{f.stem}_{args.target}{f.suffix}")
                print(f"Processing: {f.name}")
                if upscale_one(f, out, args.target, args.mode, args.denoise,
                               args.sharpen, args.codec, args.crf, args.force):
                    ok += 1
        print(f"Finished: {ok}/{len(files)} done in {time.time() - start:.0f}s.")
        return

    # Single file mode
    if not in_path.is_file():
        print(f"ERROR: {in_path} is not a file. Use --batch for folders.")
        sys.exit(1)
    output = Path(args.output) if args.output else in_path.with_name(
        f"{in_path.stem}_{args.target}{in_path.suffix}")
    print(f"Processing: {in_path.name}  (mode: {args.mode}, target: {args.target})")
    success = upscale_one(in_path, output, args.target, args.mode,
                          args.denoise, args.sharpen, args.codec,
                          args.crf, args.force)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
