"""Hilbertx mark + TikTok-ready output.

Every archived video comes out in the format TikTok / Reels / Shorts accept:
  MP4 · H.264 (High) · 1080x1920 (9:16) · 30 fps · yuv420p · AAC 128k 44.1 kHz stereo · faststart
Wide or square videos are fitted in the middle over a blurred, darkened copy of themselves.
Output is capped below Telegram's 50 MB bot-upload limit.

The mark (Hilbertx wordmark + @channel + #ID) jumps between top-left and bottom-right every
few seconds, like TikTok's own watermark, so cropping one corner never removes it.

Speed: the mark is drawn ONCE as a picture (Pillow) instead of per frame, the blur is done at
1/4 resolution, vertical videos skip the blur entirely, and NVENC encodes on the GPU.
"""
import json
import os
import shutil
import subprocess

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_W, OUT_H, FPS = 1080, 1920, 30
SWITCH_SECS = 4.0               # mark changes corner every 4 s (TikTok-like)
MAX_UPLOAD = 47 * 1000 * 1000   # stay under Telegram's 50 MB bot upload limit
TARGET_KBPS = 5000              # plenty for 1080x1920 short video


def _bin(name):
    for c in (os.environ.get(name.upper() + "_BIN"), shutil.which(name)):
        if c and os.path.exists(c):
            return c
    raise FileNotFoundError(f"{name} not found (set {name.upper()}_BIN)")


def probe(path):
    out = subprocess.run([_bin("ffprobe"), "-v", "error", "-print_format", "json",
                          "-show_streams", "-show_format", path],
                         capture_output=True, text=True, check=True).stdout
    info = json.loads(out)
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    if not v:
        raise ValueError("no video stream")
    has_audio = any(s.get("codec_type") == "audio" for s in info["streams"])
    dur = float(info.get("format", {}).get("duration") or v.get("duration") or 0)
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = abs(int(sd["rotation"]))
    w, h = int(v["width"]), int(v["height"])
    if rot in (90, 270):
        w, h = h, w
    return {"width": w, "height": h, "duration": dur, "audio": has_audio}


def render_mark(dst, video_id, handle, align, logo=None, font=None, width=OUT_W):
    """Draw the mark block once: wordmark, @handle, #ID (left- or right-aligned)."""
    logo = logo or os.path.join(HERE, "assets", "wordmark.png")
    font = font or os.path.join(HERE, "assets", "Poppins-Bold.ttf")
    lw = int(width * 0.25)
    wm = Image.open(logo).convert("RGBA")
    wm = wm.resize((lw, round(lw * wm.height / wm.width)), Image.LANCZOS)
    f1 = ImageFont.truetype(font, int(width * 0.030))
    f2 = ImageFont.truetype(font, int(width * 0.040))
    t1, t2 = handle, f"#{video_id}"
    pad, gap, stroke = 6, int(width * 0.009), 2
    w1 = int(f1.getlength(t1)) + 2 * stroke
    w2 = int(f2.getlength(t2)) + 2 * stroke
    h1, h2 = f1.size + 8, f2.size + 8
    W = max(lw, w1, w2) + 2 * pad
    H = wm.height + gap + h1 + gap + h2 + 2 * pad
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    # soft shadow under the wordmark
    sh = Image.new("RGBA", wm.size, (0, 0, 0, 150))
    sh.putalpha(wm.getchannel("A").point(lambda a: a * 150 // 255))
    x0 = pad if align == "left" else W - pad - wm.width
    img.alpha_composite(sh, (x0 + 2, pad + 2))
    img.alpha_composite(wm, (x0, pad))
    d = ImageDraw.Draw(img)
    y = pad + wm.height + gap
    for text, fnt, tw, th in ((t1, f1, w1, h1), (t2, f2, w2, h2)):
        x = pad + stroke if align == "left" else W - pad - tw + stroke
        d.text((x + 2, y + 2), text, font=fnt, fill=(0, 0, 0, 170))
        d.text((x, y), text, font=fnt, fill=(255, 255, 255, 255),
               stroke_width=stroke, stroke_fill=(0, 0, 0, 110))
        y += th + gap
    img.save(dst)
    return img.size


def watermark(src, dst, video_id, handle, logo=None, font=None, encoder="auto"):
    info = probe(src)
    dur = info["duration"]
    W, H = OUT_W, OUT_H
    S = min(SWITCH_SECS, max(dur / 2.0, 0.5))
    base = os.path.splitext(dst)[0]
    mark_l, mark_r = base + "_markL.png", base + "_markR.png"
    mw, mh = render_mark(mark_l, video_id, handle, "left", logo, font)
    render_mark(mark_r, video_id, handle, "right", logo, font)
    mx = int(W * 0.045) - 6
    ay = int(H * 0.085)                        # A: top-left, under the app's top bar
    by = int(H * 0.80) - mh                    # B: bottom-right, above the caption area
    even = f"lt(mod(t\\,{2 * S:.3f})\\,{S:.3f})"

    vertical = abs(info["width"] / info["height"] - W / H) < 0.02
    if vertical:                               # already 9:16: just scale, no blur needed
        canvas = f"[0:v]scale={W}:{H},setsar=1,fps={FPS}[base];"
    else:                                      # blurred fill, blur done at 1/4 size
        canvas = (f"[0:v]split[a][b];"
                  f"[a]scale={W // 4}:{H // 4}:force_original_aspect_ratio=increase,crop={W // 4}:{H // 4},"
                  f"boxblur=10:2,eq=brightness=-0.10,scale={W}:{H}[bg];"
                  f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2[fg];"
                  f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,fps={FPS}[base];")
    fc = (canvas +
          f"[base][1:v]overlay=x={mx}:y={ay}:enable='{even}'[m1];"
          f"[m1][2:v]overlay=x=W-w-{mx}:y={by}:enable='not({even})',format=yuv420p[v]")

    # bitrate: good quality, but never above the Telegram upload limit
    # (more bits than the source had adds size, not quality)
    budget = int(MAX_UPLOAD * 8 / max(dur, 1) / 1000) - 160
    src_kbps = int(os.path.getsize(src) * 8 / max(dur, 1) / 1000)
    kbps = max(600, min(TARGET_KBPS, max(1500, int(src_kbps * 1.15)), budget))
    encoders = ["h264_nvenc", "libx264"] if encoder == "auto" else [encoder]
    last = None
    try:
        for enc in encoders:
            vopts = (["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "23",
                      "-b:v", f"{kbps}k", "-maxrate", f"{int(kbps * 1.2)}k", "-bufsize", f"{kbps * 2}k",
                      "-profile:v", "high"] if enc == "h264_nvenc"
                     else ["-c:v", enc, "-preset", "veryfast", "-crf", "23", "-maxrate", f"{int(kbps * 1.2)}k",
                           "-bufsize", f"{kbps * 2}k", "-profile:v", "high"])
            cmd = [_bin("ffmpeg"), "-y", "-v", "error", "-i", src, "-i", mark_l, "-i", mark_r]
            if not info["audio"]:              # TikTok-safe: always ship an audio track
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
            cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a:0" if info["audio"] else "3:a:0",
                    "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
            cmd += vopts + ["-g", str(FPS * 2), "-t", f"{dur:.3f}", "-movflags", "+faststart", dst]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0:
                return {"width": W, "height": H, "duration": round(dur, 2), "encoder": enc,
                        "kbps": kbps, "mb": round(os.path.getsize(dst) / 1e6, 1)}
            last = r.stderr[-800:]
    finally:
        for p in (mark_l, mark_r):
            if os.path.exists(p):
                os.remove(p)
    raise RuntimeError(f"ffmpeg failed: {last}")
