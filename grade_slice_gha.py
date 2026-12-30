#!/usr/bin/env python3
import json
import subprocess
import sys
import time
from pathlib import Path


def build_v7_chain(in_w: int, in_h: int, quality: str, t_start: float, t_end: float, fps_expr: str) -> str:
    is_vertical = in_h > in_w
    if is_vertical:
        work_w, work_h = 1440, 2560
        out_w, out_h = (1440, 2560) if quality == "2k" else (1080, 1920)
    else:
        work_w, work_h = 2560, 1440
        out_w, out_h = (2560, 1440) if quality == "2k" else (1920, 1080)

    bloom_w = max(64, (work_w // 4) // 2 * 2)
    bloom_h = max(64, (work_h // 4) // 2 * 2)
    final_scale = f",scale={out_w}:{out_h}:flags=lanczos" if (out_w != work_w or out_h != work_h) else ""

    # Apply hqdn3d on pre-rolled frames first, then exact timestamp trim so chunk boundaries have ZERO flicker/drift
    return (
        f"[0:v]fps={fps_expr},"
        f"scale={work_w}:{work_h}:flags=lanczos+accurate_rnd+full_chroma_int,"
        "format=yuv444p,"
        "hqdn3d=2.6:2.0:4.5:3.5,"
        f"trim=start={t_start:.6f}:end={t_end:.6f},setpts=PTS-STARTPTS,"
        "unsharp=9:9:0.22:9:9:0.0,"
        "cas=strength=0.74,"
        "unsharp=3:3:0.35:3:3:0.0,"
        "format=gbrp,"
        "curves=master='0/0.024 0.11/0.098 0.34/0.355 0.66/0.70 0.88/0.91 1/1.0'"
        ":blue='0/0.044 0.24/0.278 0.60/0.628 1/1.0'"
        ":red='0/0.022 0.50/0.492 1/0.995'"
        ":green='0/0.022 0.50/0.498 1/0.995',"
        "selectivecolor=blues='0.18 0.34 -0.50 -0.16'"
        ":cyans='0.06 0.04 -0.10 0.0'"
        ":yellows='0.08 -0.02 -0.12 0.0'"
        ":reds='0.05 0.0 -0.07 0.0'"
        ":whites='0.03 0.0 -0.04 0.0',"
        "vibrance=intensity=0.12,"
        "format=gbrp,"
        "split=2[fg_base][fg_hi];"
        "[fg_hi]curves=master='0/0 0.78/0 0.90/0.50 1/1.0',"
        f"scale={bloom_w}:{bloom_h}:flags=bilinear,gblur=sigma=6,"
        f"scale={work_w}:{work_h}:flags=bicubic,format=gbrp[fg_bloom];"
        "[fg_base][fg_bloom]blend=all_mode=screen:all_opacity=0.25,"
        "format=gbrp,"
        "format=yuv444p,"
        f"vignette=angle=PI/7.8{final_scale},format=yuv420p[out]"
    )


def main():
    idx = int(sys.argv[1])
    cfg = json.loads(Path("job_config.json").read_text(encoding="utf-8"))
    sl = cfg["slices"][idx]
    in_mp4 = Path("input.mp4")
    out_dir = Path("slice_out")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_mp4 = out_dir / f"slice_{idx:02d}.mp4"

    fps = float(cfg["fps"])
    fps_expr = f"{cfg['fps_num']}/{cfg['fps_den']}"
    f0, f1 = int(sl["f0"]), int(sl["f1"])
    expected_frames = f1 - f0

    # Half-frame margin avoids floating-point boundary ambiguity
    t_start = max(0.0, (f0 - 0.5) / fps)
    t_end = (f1 - 0.5) / fps
    pre_seek = max(0.0, (f0 / fps) - 2.0)
    stop_at = (f1 / fps) + 1.0

    vf = build_v7_chain(cfg["width"], cfg["height"], cfg["quality"], t_start, t_end, fps_expr)

    t0 = time.time()
    cmd = [
        "ffmpeg", "-y", "-v", "warning",
        "-ss", f"{pre_seek:.6f}",
        "-copyts",
        "-i", str(in_mp4),
        "-to", f"{stop_at:.6f}",
        "-filter_complex", vf,
        "-map", "[out]", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
        "-bf", "0", "-g", str(max(1, int(round(fps * 2)))),
        "-pix_fmt", "yuv420p",
        "-colorspace", "bt709", "-color_primaries", "bt709",
        "-color_trc", "bt709", "-color_range", "tv",
        "-movflags", "+write_colr",
        str(out_mp4),
    ]
    print(f"[SLICE {idx:02d}] frames [{f0}..{f1}) ({expected_frames}f) | seek={pre_seek:.2f}s trim=[{t_start:.3f}..{t_end:.3f}]", flush=True)
    subprocess.run(cmd, check=True)

    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=nb_frames,duration",
        "-of", "json", str(out_mp4),
    ], text=True))
    actual_frames = int(probe["streams"][0]["nb_frames"])
    elapsed = round(time.time() - t0, 2)
    eff_fps = round(actual_frames / max(elapsed, 0.01), 2)
    print(f"[SLICE {idx:02d}] Done in {elapsed}s ({eff_fps} fps) | frames={actual_frames} (expected {expected_frames})", flush=True)

    meta = {
        "idx": idx,
        "expected_frames": expected_frames,
        "actual_frames": actual_frames,
        "elapsed_s": elapsed,
        "eff_fps": eff_fps,
    }
    (out_dir / f"slice_{idx:02d}.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
