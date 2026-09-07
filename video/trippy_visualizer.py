#!/usr/bin/env python3
"""Audio-reactive psychedelic music video renderer.

Analyzes a song (any format libsndfile reads: wav, aif, flac, ogg...) and
renders a kaleidoscopic tunnel / plasma / feedback-trail visual that reacts to
bass, highs and onsets, then muxes the original audio into an MP4.

Usage:
    python3 trippy_visualizer.py song.aif out.mp4 [--fps 30] [--width 1280]
        [--height 720] [--title MONSTER] [--duration 15] [--seed 7]
"""
import argparse
import math
import subprocess
import sys

import numpy as np
import soundfile as sf
from PIL import Image, ImageDraw, ImageFont
import imageio_ffmpeg

TAU = 2 * math.pi


# --------------------------------------------------------------------------
# Audio analysis
# --------------------------------------------------------------------------
def smooth(x, attack, release):
    """One-pole envelope follower with separate attack / release."""
    out = np.empty_like(x)
    acc = 0.0
    for i, v in enumerate(x):
        k = attack if v > acc else release
        acc += (v - acc) * k
        out[i] = acc
    return out


def normalize(x, pct=97):
    hi = np.percentile(x, pct)
    return np.clip(x / (hi + 1e-9), 0, 1.0).astype(np.float32)


def analyze(path, fps, n_bands=48, max_seconds=None):
    data, sr = sf.read(path, dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if max_seconds:
        mono = mono[: int(max_seconds * sr)]
    duration = len(mono) / sr
    n_frames = int(math.ceil(duration * fps))
    hop = sr / fps
    win = 2048
    window = np.hanning(win).astype(np.float32)
    freqs = np.fft.rfftfreq(win, 1 / sr)
    edges = np.geomspace(40, 14000, n_bands + 1)
    band_idx = np.searchsorted(edges, freqs) - 1
    valid = (band_idx >= 0) & (band_idx < n_bands)
    counts = np.maximum(np.bincount(band_idx[valid], minlength=n_bands), 1)

    rms = np.zeros(n_frames, np.float32)
    bass = np.zeros(n_frames, np.float32)
    mid = np.zeros(n_frames, np.float32)
    high = np.zeros(n_frames, np.float32)
    flux = np.zeros(n_frames, np.float32)
    bands = np.zeros((n_frames, n_bands), np.float32)
    prev = None
    m_bass = (freqs >= 20) & (freqs < 160)
    m_mid = (freqs >= 160) & (freqs < 2500)
    m_high = (freqs >= 2500) & (freqs < 12000)
    for i in range(n_frames):
        c = int(i * hop)
        s = max(0, c - win // 2)
        seg = mono[s : s + win]
        if len(seg) < win:
            seg = np.pad(seg, (0, win - len(seg)))
        spec = np.abs(np.fft.rfft(seg * window))
        rms[i] = np.sqrt(np.mean(seg * seg))
        bass[i] = spec[m_bass].mean()
        mid[i] = spec[m_mid].mean()
        high[i] = spec[m_high].mean()
        if prev is not None:
            flux[i] = np.maximum(spec - prev, 0).sum()
        prev = spec
        bands[i] = np.bincount(band_idx[valid], weights=spec[valid], minlength=n_bands) / counts

    feats = {
        "rms": normalize(smooth(rms, 0.5, 0.15)),
        "bass": normalize(smooth(bass, 0.7, 0.2)),
        "mid": normalize(smooth(mid, 0.5, 0.2)),
        "high": normalize(smooth(high, 0.6, 0.25)),
    }
    # log compress bands then smooth across time for the spectrum ring
    b = np.log1p(bands * 4.0)
    b = b / (np.percentile(b, 98) + 1e-9)
    for k in range(1, n_frames):
        b[k] = np.maximum(b[k], b[k - 1] * 0.82)
    feats["bands"] = np.clip(b, 0, 1).astype(np.float32)

    # onset detection from spectral flux
    fl = flux / (np.percentile(flux, 98) + 1e-9)
    local = np.convolve(fl, np.ones(int(fps * 0.5)) / (fps * 0.5), mode="same")
    onset = np.zeros(n_frames, np.float32)
    last = -999
    min_gap = int(fps * 0.12)
    for i in range(1, n_frames - 1):
        if fl[i] > 0.28 and fl[i] > local[i] * 1.4 and fl[i] >= fl[i - 1] and fl[i] >= fl[i + 1] and i - last > min_gap:
            onset[i] = min(1.0, fl[i])
            last = i
    feats["onset"] = onset
    return feats, n_frames, duration


# --------------------------------------------------------------------------
# Palettes (Inigo Quilez style cosine palettes -> 256 entry LUTs)
# --------------------------------------------------------------------------
def cos_palette(a, b, c, d, n=256):
    t = np.linspace(0, 1, n, endpoint=False)[:, None]
    return np.clip(a + b * np.cos(TAU * (c * t + d)), 0, 1).astype(np.float32)


PALETTES = [
    cos_palette([0.5, 0.5, 0.5], [0.5, 0.5, 0.5], [1.0, 1.0, 1.0], [0.00, 0.33, 0.67]),  # rainbow
    cos_palette([0.5, 0.5, 0.5], [0.5, 0.5, 0.5], [1.0, 1.0, 0.5], [0.80, 0.90, 0.30]),  # acid
    cos_palette([0.5, 0.5, 0.5], [0.5, 0.5, 0.5], [2.0, 1.0, 0.0], [0.50, 0.20, 0.25]),  # magma
    cos_palette([0.8, 0.5, 0.4], [0.2, 0.4, 0.2], [2.0, 1.0, 1.0], [0.00, 0.25, 0.25]),  # peach/teal
    cos_palette([0.5, 0.5, 0.5], [0.5, 0.5, 0.5], [1.0, 0.7, 0.4], [0.00, 0.15, 0.20]),  # sunset
    cos_palette([0.3, 0.5, 0.6], [0.7, 0.5, 0.4], [1.0, 1.0, 1.0], [0.60, 0.10, 0.90]),  # neon cyan/purple
]


# --------------------------------------------------------------------------
# Renderer
# --------------------------------------------------------------------------
class Renderer:
    def __init__(self, w, h, fps, feats, seed=7, title=None):
        self.w, self.h, self.fps = w, h, fps
        self.f = feats
        self.rng = np.random.default_rng(seed)
        ys, xs = np.mgrid[0:h, 0:w].astype(np.float32)
        aspect = w / h
        self.x = (xs / (w - 1) * 2 - 1) * aspect
        self.y = ys / (h - 1) * 2 - 1
        self.r = np.sqrt(self.x**2 + self.y**2)
        self.theta = np.arctan2(self.y, self.x)
        self.vignette = (1.0 - np.clip((self.r - 0.55) / 1.2, 0, 1) ** 1.8)[..., None].astype(np.float32)
        self.prev = np.zeros((h, w, 3), np.float32)
        self.rot = 0.0
        self.tunnel = 0.0
        self.hue = 0.0
        self.swirl = 0.0
        self.segs = 6
        self.next_segs = 6
        self.seg_blend = 1.0
        self.palette_i = 0
        self.palette_j = 1
        self.pal_blend = 1.0
        self.last_switch = -999
        self.flash = 0.0
        self.invert = 0.0
        self.n_bands = feats["bands"].shape[1]
        # band index per pixel for the spectrum ring (mirrored so it is symmetric)
        self.band_px = np.clip((np.abs(self.theta) / math.pi * self.n_bands).astype(np.int32), 0, self.n_bands - 1)
        self.title = title
        self.title_img = self._make_title() if title else None

    def _make_title(self):
        img = Image.new("L", (self.w, self.h), 0)
        d = ImageDraw.Draw(img)
        size = int(self.h * 0.22)
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:
            font = ImageFont.load_default()
        bbox = d.textbbox((0, 0), self.title, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        d.text(((self.w - tw) / 2 - bbox[0], (self.h - th) / 2 - bbox[1]), self.title, fill=255, font=font)
        return np.asarray(img).astype(np.float32) / 255.0

    def _palette(self):
        p = PALETTES[self.palette_i] * (1 - self.pal_blend) + PALETTES[self.palette_j] * self.pal_blend
        return p

    def _feedback(self, zoom, angle_deg):
        """Zoom + rotate the previous frame about its center (feedback trail)."""
        img = Image.fromarray(np.clip(self.prev * 255, 0, 255).astype(np.uint8))
        cx, cy = self.w / 2, self.h / 2
        a = math.radians(angle_deg)
        ca, sa = math.cos(a) / zoom, math.sin(a) / zoom
        # output (x, y) -> input coords
        coeffs = (ca, -sa, cx - ca * cx + sa * cy, sa, ca, cy - sa * cx - ca * cy)
        img = img.transform((self.w, self.h), Image.AFFINE, coeffs, resample=Image.BILINEAR)
        return np.asarray(img).astype(np.float32) / 255.0

    def frame(self, i):
        f = self.f
        t = i / self.fps
        bass, mid, high, rms = float(f["bass"][i]), float(f["mid"][i]), float(f["high"][i]), float(f["rms"][i])
        onset = float(f["onset"][i])

        # ---- evolve state ---------------------------------------------------
        self.rot += 0.004 + 0.035 * bass
        self.tunnel += 0.012 + 0.07 * rms
        self.hue += 0.0015 + 0.012 * high
        self.swirl = self.swirl * 0.9 + 0.1 * (mid * 2.0 - 1.0)
        self.flash = max(self.flash * 0.82, onset)
        self.invert *= 0.85

        if onset > 0.55 and t - self.last_switch > 6.0:
            self.last_switch = t
            self.palette_i, self.palette_j = self.palette_j, int(self.rng.integers(len(PALETTES)))
            if self.palette_j == self.palette_i:
                self.palette_j = (self.palette_i + 1) % len(PALETTES)
            self.pal_blend = 0.0
            self.segs, self.next_segs = self.next_segs, int(self.rng.choice([3, 4, 5, 6, 8, 10, 12]))
            self.seg_blend = 0.0
            if onset > 0.85:
                self.invert = 1.0
        self.pal_blend = min(1.0, self.pal_blend + 1.0 / (self.fps * 1.5))
        self.seg_blend = min(1.0, self.seg_blend + 1.0 / (self.fps * 1.0))

        # ---- coordinates ----------------------------------------------------
        zoom = 1.0 + 0.35 * bass
        rr = self.r / zoom + 0.03
        th0 = self.theta + self.rot + self.swirl * 0.8 * np.exp(-rr * 2.0)

        def fold(theta, segs):
            seg = TAU / segs
            m = np.mod(theta, seg)
            return np.abs(m - seg / 2) * segs / math.pi  # 0..1 across wedge, mirrored

        v = fold(th0, self.segs) * (1 - self.seg_blend) + fold(th0, self.next_segs) * self.seg_blend
        u = np.log(rr) * 1.6 - self.tunnel

        # ---- plasma ---------------------------------------------------------
        p = (
            np.sin(u * 3.0 + t * 0.7)
            + np.sin(v * 7.0 + u * 2.0 - t * 0.9)
            + np.sin((u + v * 2.0) * 4.0 + self.rot * 2.0)
            + np.sin(np.sqrt(u * u + v * v * 9.0) * 5.0 - t * 1.4 + bass * 3.0)
        ) * 0.25
        idx = ((p * 0.5 + 0.5) * 255.0 + self.hue * 255.0 + u * 20.0).astype(np.int64) & 255
        col = self._palette()[idx]

        # ---- spectrum ring ----------------------------------------------------
        bands = f["bands"][i]
        ring_r = 0.30 + 0.30 * bands[self.band_px] + 0.05 * bass
        ring = np.exp(-((self.r - ring_r) * (22.0 - 8.0 * bass)) ** 2)
        ring2 = np.exp(-((self.r - ring_r * 1.6) * 40.0) ** 2) * 0.6
        rc = self._palette()[(int(self.hue * 255) + 128) & 255]
        col = col + (ring + ring2)[..., None] * (rc * 0.5 + 0.5) * 0.7

        # ---- feedback trails ------------------------------------------------
        fb = self._feedback(1.0 + 0.015 + 0.03 * bass, 0.6 + 2.5 * mid)
        amt = 0.40 + 0.20 * rms
        fb = fb * 0.90  # energy loss so trails never blow out
        out = col * (1 - amt) + fb * amt + fb * col * 0.10

        # ---- beat flash / invert / vignette -----------------------------------
        out = out * (1.0 + 0.4 * self.flash)
        if self.invert > 0.02:
            out = out * (1 - self.invert) + (1.0 - out) * self.invert
        out = out * self.vignette

        # ---- title ------------------------------------------------------------
        if self.title_img is not None and t < 5.0:
            alpha = min(1.0, t / 0.8) * min(1.0, (5.0 - t) / 1.0)
            glow = self.title_img[..., None] * alpha
            out = out * (1 - glow * 0.8) + glow * np.array([1.0, 1.0, 1.0], np.float32)

        out = np.clip(out, 0, 1)
        self.prev = out
        return (out * 255).astype(np.uint8)


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("output")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--title", default=None)
    ap.add_argument("--duration", type=float, default=None, help="render only the first N seconds")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--crf", type=int, default=18)
    args = ap.parse_args()

    print("analyzing audio...", flush=True)
    feats, n_frames, duration = analyze(args.audio, args.fps, max_seconds=args.duration)
    print(f"{n_frames} frames, {duration:.1f}s, {int(feats['onset'].astype(bool).sum())} onsets", flush=True)

    r = Renderer(args.width, args.height, args.fps, feats, seed=args.seed, title=args.title)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg, "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{args.width}x{args.height}", "-r", str(args.fps), "-i", "-",
        "-i", args.audio,
        "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "medium", "-crf", str(args.crf), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "256k",
        "-t", f"{duration:.3f}", "-movflags", "+faststart",
        args.output,
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        for i in range(n_frames):
            proc.stdin.write(r.frame(i).tobytes())
            if i % (args.fps * 10) == 0:
                print(f"  frame {i}/{n_frames} ({i / n_frames * 100:.0f}%)", flush=True)
    finally:
        proc.stdin.close()
        proc.wait()
    if proc.returncode != 0:
        sys.exit(f"ffmpeg failed with code {proc.returncode}")
    print("done:", args.output)


if __name__ == "__main__":
    main()
