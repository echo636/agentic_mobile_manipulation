"""Render a fixed-rate player video from the independent, timestamped player capture."""
import argparse
import gzip
import hashlib
import json
import subprocess
from pathlib import Path

from PIL import Image
from rgb_camera import gui, scene


def window_key(window):
    # Progress bars only change pixels after crossing a rendered column.
    bars = window.get('bars') or {}
    widths = tuple(None if k not in bars or not bars.get(total) else
                   int(158 * min(1, max(0, bars[k] / bars[total])))
                   for k, total in [('0', '1'), ('2', '3')])
    return ('window', window['type'], window['start'], window['slots'], window['cursor'], widths)


def render(samples, assets, output, fps=20, camera="front"):
    if output.exists():
        raise FileExistsError(output)
    pending = output.with_suffix('.partial.mp4')
    proc = subprocess.Popen(['ffmpeg','-nostdin','-loglevel','error','-y','-f','rawvideo',
        '-pix_fmt','rgb24','-s','660x450','-r',str(fps),'-i','-','-an','-c:v','libx264',
        '-threads','3','-preset','veryfast','-crf','20','-pix_fmt','yuv420p','-movflags','+faststart',str(pending)],
        stdin=subprocess.PIPE)
    first = last = previous_key = pixels = world = view = None
    maximum_gap = 0.
    count = ticks_written = changes = 0
    try:
        stream = gzip.open(samples, 'rt') if samples.suffix == '.gz' else samples.open()
        with stream:
            for line in stream:
                record = json.loads(line)
                t = record['t']
                if first is None:
                    first = last = t
                if t < last:
                    raise ValueError('Capture clock moved backwards')
                maximum_gap = max(maximum_gap,t-last)
                last = t
                # Every output tick strictly before this observation uses the preceding observation.
                while ticks_written < (t-first)*fps:
                    proc.stdin.write(pixels)
                    ticks_written += 1
                count += 1
                if 'view' not in record:
                    continue
                view = record['view']
                if record.get('world'):
                    world = record['world']
                    digest = (tuple(world['origin']), tuple(world['palette']),
                              hashlib.sha256(world['voxels'].encode()).digest())
                window = view.get('window')
                key = (window_key(window) if window else
                       ('world',digest,tuple(view['eye']),view['pitch'],view['yaw']))
                if key == previous_key:
                    continue
                if window:
                    image, _ = gui(window, assets)
                else:
                    image, _ = scene({**world, **view}, assets, None,
                                     recorded_front=camera == "front", player_views=camera == "around")
                pixels = image.resize((660,450), Image.Resampling.BILINEAR).tobytes()
                previous_key = key
                changes += 1
        if pixels is None:
            raise ValueError('Empty player capture')
        proc.stdin.write(pixels)
        ticks_written += 1
        proc.stdin.close()
        if proc.wait():
            raise RuntimeError('Video encoding failed')
        pending.replace(output)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        pending.unlink(missing_ok=True)
    return dict(start_epoch=first,end_epoch=last,samples=count,unique_render_transitions=changes,
                max_sample_gap_s=round(maximum_gap,4),source_duration_s=round(last-first,3),
                encoded_frames=ticks_written,fps=fps,encoded_duration_s=ticks_written/fps)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('samples','assets','output'):
        p.add_argument(name,type=Path)
    p.add_argument("--camera", choices=("front", "around"), default="front")
    args = p.parse_args()
    print(json.dumps(render(args.samples,args.assets,args.output,camera=args.camera)))
