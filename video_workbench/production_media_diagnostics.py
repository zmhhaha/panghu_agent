"""Local indicators for review, never automatic aesthetic vetoes."""
import re
import subprocess


def analyze(raw):
    # Only inspect the final rendered clip. No media leaves the process host.
    try:
        p = subprocess.run(['ffmpeg','-nostdin','-hide_banner','-protocol_whitelist','pipe',
            '-f','mov','-i','pipe:0','-t','60','-vf',
            'scale=128:72,freezedetect=n=-45dB:d=1.5,select=gt(scene\\,0.4),showinfo',
            '-af','silencedetect=n=-45dB:d=1,volumedetect','-f','null','-'],
            input=raw,capture_output=True,timeout=20)
    except (OSError,subprocess.TimeoutExpired):
        return dict(status='unavailable',flags=[])
    if p.returncode:
        return dict(status='unavailable',flags=[])
    log = p.stderr.decode('utf8','replace')
    def values(key):
        return [float(x) for x in re.findall(key+r'\s*(-?\d+(?:\.\d+)?)',log)]
    cuts = values('pts_time:')
    flashes = [a for a,b in zip(cuts,cuts[1:]) if 0 < b-a < .13]
    still = values('freeze_start:')
    silent = values('silence_start:')
    peak = values('max_volume:')
    flags = [label for label, condition in [('长时间静止',still),('连续画面突变',flashes),
             ('长静音',silent),('音频接近满幅',peak and peak[0]>=-.1)] if condition]
    return dict(status='measured', inspected_limit_seconds=60, flags=flags,
        transitions=cuts[:16], possible_flashes=flashes[:16], freezes=still[:16],
        silence=silent[:16],peak_db=peak[0] if peak else None)
