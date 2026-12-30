#!/usr/bin/env python3
import json
import re
import struct
import subprocess
import time
from pathlib import Path

FORBIDDEN_CONTAINER_SIGS = (b"lavf", b"lavc", b"x264", b"ffmpeg")
FORBIDDEN_MDAT_RE = re.compile(rb"(?:Lav[fc]\d|x264\s*-\s*core|FFmpeg)", re.IGNORECASE)


def _iter_mp4_boxes(fh, file_size: int):
    pos = 0
    while pos + 8 <= file_size:
        fh.seek(pos)
        hdr = fh.read(8)
        if len(hdr) < 8:
            break
        size, fourcc = struct.unpack(">I4s", hdr)
        if size == 1:
            ext = fh.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
        elif size == 0:
            size = file_size - pos
        if size < 8 or pos + size > file_size:
            break
        yield fourcc, pos, pos + size
        pos += size


def _count_h264_sei_nals(mp4_path: Path) -> int:
    proc = subprocess.Popen(
        [
            "ffmpeg", "-v", "error", "-i", str(mp4_path),
            "-map", "0:v:0", "-c:v", "copy",
            "-bsf:v", "h264_mp4toannexb", "-f", "h264", "pipe:1",
        ],
        stdout=subprocess.PIPE,
    )
    sei_count = 0
    buf = b""
    assert proc.stdout is not None
    while True:
        chunk = proc.stdout.read(2 * 1024 * 1024)
        if not chunk:
            break
        data = buf + chunk
        n = len(data)
        i = 0
        limit = n - 5
        while i < limit:
            idx = data.find(b"\x00\x00", i)
            if idx == -1 or idx >= limit:
                break
            if data[idx + 2] == 1:
                nal_type = data[idx + 3] & 0x1F
                if nal_type == 6:
                    sei_count += 1
                i = idx + 4
            elif data[idx + 2] == 0 and data[idx + 3] == 1:
                nal_type = data[idx + 4] & 0x1F
                if nal_type == 6:
                    sei_count += 1
                i = idx + 5
            else:
                i = idx + 1
        buf = data[-5:]
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"H.264 Annex-B SEI verification failed (rc={rc})")
    return sei_count


def verify_clean_binary(mp4_path: Path) -> dict:
    file_size = mp4_path.stat().st_size
    container_hits = {sig.decode("ascii"): 0 for sig in FORBIDDEN_CONTAINER_SIGS}
    mdat_sig_hits = 0
    boxes_seen = []

    with open(mp4_path, "rb") as fh:
        for fourcc, start, end in _iter_mp4_boxes(fh, file_size):
            boxes_seen.append(fourcc.decode("latin1"))
            fh.seek(start)
            remaining = end - start
            if fourcc != b"mdat":
                data = fh.read(remaining).lower()
                for sig in FORBIDDEN_CONTAINER_SIGS:
                    container_hits[sig.decode("ascii")] += data.count(sig)
            else:
                prev_tail = b""
                chunk_size = 4 * 1024 * 1024
                while remaining > 0:
                    chunk = fh.read(min(chunk_size, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    window = prev_tail + chunk
                    for m in FORBIDDEN_MDAT_RE.finditer(window):
                        if not prev_tail or m.start() >= len(prev_tail) - 16:
                            mdat_sig_hits += 1
                    prev_tail = chunk[-32:]

    sei_nal_count = _count_h264_sei_nals(mp4_path)

    probe_txt = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", str(mp4_path)],
        text=True,
    ).lower()
    probe_lines = [ln for ln in probe_txt.splitlines() if not ln.startswith("filename=")]
    probe_body = "\n".join(probe_lines)
    probe_hits = {sig.decode("ascii"): probe_body.count(sig.decode("ascii")) for sig in FORBIDDEN_CONTAINER_SIGS}

    clean = (
        sum(container_hits.values()) == 0
        and mdat_sig_hits == 0
        and sei_nal_count == 0
        and sum(probe_hits.values()) == 0
    )
    res = {
        "clean": clean,
        "boxes": boxes_seen,
        "container_hits": container_hits,
        "mdat_signature_hits": mdat_sig_hits,
        "h264_sei_nal_count": sei_nal_count,
        "ffprobe_tag_hits": probe_hits,
    }
    print(f"[SIG-VERIFY] {json.dumps(res)}", flush=True)
    if not clean:
        raise RuntimeError(f"Binary signature check FAILED: {res}")
    return res


def main():
    t0 = time.time()
    cfg = json.loads(Path("job_config.json").read_text(encoding="utf-8"))
    slices_root = Path("all_slices")
    out_dir = Path("master_out")
    out_dir.mkdir(parents=True, exist_ok=True)

    num_slices = len(cfg["slices"])
    vid_paths = []
    slice_stats = []
    for i in range(num_slices):
        p = slices_root / f"slice-{i:02d}" / f"slice_{i:02d}.mp4"
        if not p.exists():
            matches = list(slices_root.rglob(f"slice_{i:02d}.mp4"))
            if not matches:
                raise FileNotFoundError(f"Missing slice_{i:02d}.mp4")
            p = matches[0]
        vid_paths.append(p.resolve())
        jm = p.with_suffix(".json")
        if jm.exists():
            slice_stats.append(json.loads(jm.read_text(encoding="utf-8")))

    vlist = out_dir / "vlist.txt"
    vlist.write_text("\n".join(f"file '{p}'" for p in vid_paths) + "\n", encoding="utf-8")

    fps = float(cfg["fps"])
    fps_expr = f"{cfg['fps_num']}/{cfg['fps_den']}"
    fps_int = max(1, int(round(fps)))
    quality = cfg["quality"]
    h264_level = "5.1" if quality == "2k" else ("4.1" if fps <= 30.5 else "4.2")
    master_crf = str(cfg.get("master_crf", 16))
    master_preset = str(cfg.get("master_preset", "medium"))
    maxrate = "20M" if quality == "2k" else "12M"
    bufsize = "40M" if quality == "2k" else "24M"
    dur = float(cfg["duration"])
    fade_dur = 0.15
    fade_st = max(0.0, dur - fade_dur)

    v_filter = (
        "format=yuv420p,noise=alls=1:allf=t,"
        "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
    )

    out_mp4 = out_dir / cfg["out_name"]
    print(
        f"[STAGE 2] Organic YouTube-Standard V3 Merge ({num_slices} slices) -> "
        f"{quality}@{fps_expr} High@L{h264_level} CRF {master_crf} ({master_preset}) maxrate={maxrate} "
        f"+ temporal micro-grain + clean mp42 (CapCut/YouTube Safe)...",
        flush=True,
    )

    if cfg.get("has_audio", True):
        filter_complex = (
            f"[0:v]{v_filter}[vout];"
            f"[2:a]aformat=sample_rates=48000:channel_layouts=stereo[rt];"
            f"[1:a][rt]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
            f"afade=t=out:st={fade_st:.6f}:d={fade_dur:.6f}[aout]"
        )
        cmd = [
            "ffmpeg", "-y", "-v", "warning",
            "-fflags", "+genpts", "-f", "concat", "-safe", "0", "-i", str(vlist),
            "-i", "input.mp4",
            "-f", "lavfi", "-i", "anoisesrc=color=pink:sample_rate=48000:amplitude=0.001",
            "-filter_complex", filter_complex,
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-profile:v", "high", "-level:v", h264_level,
            "-preset", master_preset, "-crf", master_crf,
            "-maxrate", maxrate, "-bufsize", bufsize,
            "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-color_range", "tv",
            "-fps_mode", "cfr", "-r", fps_expr,
            "-bf", "2", "-g", str(fps_int * 2),
            "-bsf:v", "filter_units=remove_types=6",
            "-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-ac", "2",
            "-brand", "mp42",
            "-map_metadata", "-1",
            "-metadata:s:v:0", "encoder=",
            "-metadata:s:a:0", "encoder=",
            "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact",
            "-movflags", "+faststart+write_colr",
            "-shortest", str(out_mp4),
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-v", "warning",
            "-fflags", "+genpts", "-f", "concat", "-safe", "0", "-i", str(vlist),
            "-vf", v_filter,
            "-map", "0:v:0", "-an",
            "-c:v", "libx264", "-profile:v", "high", "-level:v", h264_level,
            "-preset", master_preset, "-crf", master_crf,
            "-maxrate", maxrate, "-bufsize", bufsize,
            "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709", "-color_range", "tv",
            "-fps_mode", "cfr", "-r", fps_expr,
            "-bf", "2", "-g", str(fps_int * 2),
            "-bsf:v", "filter_units=remove_types=6",
            "-brand", "mp42",
            "-map_metadata", "-1",
            "-metadata:s:v:0", "encoder=",
            "-fflags", "+bitexact", "-flags:v", "+bitexact",
            "-movflags", "+faststart+write_colr",
            str(out_mp4),
        ]

    subprocess.run(cmd, check=True)

    sig_check = verify_clean_binary(out_mp4)
    probe = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size,bit_rate:stream=codec_type,codec_name,profile,level,width,height,r_frame_rate,nb_frames,color_space,color_primaries,color_transfer,color_range",
        "-of", "json", str(out_mp4),
    ], text=True))

    vlist.unlink(missing_ok=True)
    merge_s = round(time.time() - t0, 2)
    sz_mb = round(out_mp4.stat().st_size / (1024 * 1024), 2)
    bench = {
        "file": out_mp4.name,
        "size_mb": sz_mb,
        "merge_s": merge_s,
        "signature_check": sig_check,
        "slices": slice_stats,
        "probe": probe,
    }
    print(f"[DONE] {out_mp4.name} ({sz_mb} MB) merged & verified in {merge_s}s!", flush=True)
    (out_dir / "render_benchmark.json").write_text(json.dumps(bench, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
