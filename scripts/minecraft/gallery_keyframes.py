"""Export timestamped episode observations as variable-frame-rate, seekable MP4 files."""
import argparse
import json
import math
import subprocess
import tempfile
from pathlib import Path


def encode(folder, output):
    episode = json.loads((folder / "episode.json").read_text())
    frames = episode["frames"]
    times = [f["t"] for f in frames]
    if times != sorted(times) or not frames:
        raise ValueError(f"Invalid frame sequence in {folder}")
    # The first camera reading is held at the start when the capture starts slightly earlier.
    points = [(0.0, folder / frames[0]["file"])]
    for frame in frames[1:]:
        t = frame["t"]
        if t == points[-1][0]:
            points.pop()
        points.append((t, folder / frame["file"]))
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        tmp = Path(tmp)
        script = ["ffconcat version 1.0"]
        for i, (start, source) in enumerate(points):
            (tmp / f"obs-{i}.jpg").symlink_to(source.resolve())
            script += [f"file obs-{i}.jpg"]
            end = points[i + 1][0] if i + 1 < len(points) else episode["duration"]
            script.append(f"duration {max(0.001, end-start):.3f}")
        script += [f"file obs-{len(points)-1}.jpg"]
        (tmp / "frames.txt").write_text("\n".join(script) + "\n")
        video = tmp / "encoded.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "concat", "-safe", "0",
                        "-i", str(tmp / "frames.txt"), "-an", "-vsync", "vfr", "-c:v", "libx264",
                        "-threads", "2", "-bf", "0", "-g", "1", "-preset", "fast", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", str(video)], check=True)
        p = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_format",
                      "-show_streams", "-of", "json", str(video)]))
        if not math.isclose(float(p["format"]["duration"]), episode["duration"], abs_tol=.06):
            raise ValueError((episode["id"], p["format"]["duration"], episode["duration"]))
        video.replace(output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("archive", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    for row in json.loads((args.archive / "index.json").read_text()):
        encode(args.archive / "runs" / row["id"], args.output / (row["id"] + "-observations.mp4"))
        print(row["id"], flush=True)
