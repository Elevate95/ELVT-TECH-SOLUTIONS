# Trippy audio-reactive music video renderer

Renders a psychedelic kaleidoscope / tunnel / feedback-trail visual that reacts to a song
(bass drives zoom and rotation, highs drive color cycling, onsets trigger flashes and
palette / symmetry changes) and muxes the original audio into an MP4.

## Setup

```bash
pip install -r video/requirements.txt
```

`imageio-ffmpeg` ships its own ffmpeg binary, so nothing else needs to be installed.

## Usage

```bash
python3 video/trippy_visualizer.py song.aif out.mp4 --title "MONSTER"
```

Options:

| flag | default | meaning |
|------|---------|---------|
| `--fps` | 30 | frame rate |
| `--width` / `--height` | 1280 / 720 | output resolution |
| `--title` | none | text shown for the first 5 seconds |
| `--duration` | full song | render only the first N seconds (quick previews) |
| `--seed` | 7 | random seed for palette / symmetry choices |
| `--crf` | 18 | x264 quality (lower = better, larger) |

Rendering runs at roughly 8 frames per second at 720p on 4 cores, so a 2.5 minute song
takes about 9 minutes.
