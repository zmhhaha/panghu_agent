"""Local indicators for review, never automatic aesthetic vetoes."""
import re
import subprocess


def analyze(raw, *, include_motion=False):
    # Only inspect the final rendered clip. No media leaves the process host.
    try:
        p = subprocess.run(['ffmpeg','-nostdin','-hide_banner','-protocol_whitelist','pipe',
            '-f','mov','-i','pipe:0','-t','60','-vf',
            'scale=128:72,signalstats,metadata=print:key=lavfi.signalstats.YDIF,'
            'freezedetect=n=-45dB:d=1.5,select=gt(scene\\,0.4),showinfo',
            '-af','silencedetect=n=-45dB:d=1,volumedetect','-f','null','-'],
            input=raw,capture_output=True,timeout=20)
    except (OSError,subprocess.TimeoutExpired):
        return dict(status='unavailable',flags=[])
    if p.returncode:
        return dict(status='unavailable',flags=[])
    log = p.stderr.decode('utf8','replace')
    def values(key):
        return [float(x) for x in re.findall(key+r'\s*(-?\d+(?:\.\d+)?)',log)]
    # One local motion peak per window. Avoid spending all slots on a single
    # pan or hard cut. These guide sampling only, never a quality verdict.
    changes = values('lavfi.signalstats.YDIF=')
    log = '\n'.join(line for line in log.splitlines() if 'Parsed_metadata_' not in line)
    cuts = values('pts_time:')
    transitions = {round(t * 24) for t in cuts}
    peaks = []
    windows = min(6, (len(changes) + 47) // 48)
    for i in range(windows):
        span = range(i * len(changes) // windows, (i + 1) * len(changes) // windows)
        peak = max((n for n in span if n not in transitions and changes[n] > .1),
                   key=changes.__getitem__, default=None)
        if peak is not None:
            peaks.append(peak)
    flashes = [a for a,b in zip(cuts,cuts[1:]) if 0 < b-a < .13]
    still = values('freeze_start:')
    silent = values('silence_start:')
    peak = values('max_volume:')
    flags = [label for label, condition in [('长时间静止',still),('连续画面突变',flashes),
             ('长静音',silent),('音频接近满幅',peak and peak[0]>=-.1)] if condition]
    result = dict(status='measured', inspected_limit_seconds=60, flags=flags,
        transitions=cuts[:16], motion_peak_frames=peaks, possible_flashes=flashes[:16], freezes=still[:16],
        silence=silent[:16],peak_db=peak[0] if peak else None)
    if include_motion:
        # Reuse the existing decode. The shot sampler checks the 24 fps frame count.
        result['motion_deltas'] = changes[:60 * 24]
    return result
