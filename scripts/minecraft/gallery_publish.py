"""Publish a staged full-task replay gallery on the existing static report service."""
import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def install(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and source.samefile(target):
        return
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        temp = Path(tmp) / "asset"
        try:
            os.link(source, temp)
        except OSError:
            shutil.copyfile(source, temp)
        os.replace(temp, target)


def publish(archive, stage, destination):
    files = {}
    episode_files = {}
    for row in json.loads((archive / "index.json").read_text()):
        root = Path("runs") / row["id"]
        ep = json.loads((archive / root / "episode.json").read_text())
        files[root / "episode.json"] = archive
        for frame in ep["frames"]:
            files[root / frame["file"]] = archive
        files[root / "trace.json"] = stage
        record = json.loads((stage / root / "trace.json").read_text())
        for event in record["tool_trace"]:
            for image in event.get("images", []):
                path = Path(image["file"])
                install(stage/path, destination/root/path)
        episode_files[root / "agent_steps.html"] = stage
        files[Path("media") / (row["id"]+"-observations.mp4")] = stage
        if row["video"]:
            video = Path(row["video"])
            files[video] = files[video.with_suffix(".vtt")] = archive
            files[Path("media") / (row["id"]+"-around.mp4")] = stage
    for file in (stage/"attachments").iterdir():
        files[file.relative_to(stage)] = stage
    for file in ("trace.js", "trace.css", "goals.js"):
        files[Path(file)] = HERE.parents[1] / "src/manipulation_agent/replay_assets"
    for file in ("episode_tools.js", "gallery.js", "gallery.css"):
        files[Path(file)] = HERE / "gallery"
    files.update(episode_files)
    files[Path("index.json")] = archive
    files[Path("index.html")] = HERE / "gallery"
    for name, folder in files.items():
        if not (folder/name).is_file():
            raise FileNotFoundError(folder/name)
    for name, folder in files.items():
        install(folder/name, destination/name)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ("archive", "stage", "destination"):
        p.add_argument(arg, type=Path)
    args = p.parse_args()
    publish(args.archive, args.stage, args.destination)
