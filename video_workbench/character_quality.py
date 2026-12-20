"""Project-owned visual references for independent reviews, never drawing inputs."""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
import os
import re

from PIL import Image
from agent_service.contracts import ServiceError
from .production_layers import require


CRAFT = """
Design for acting at the final small screen size. Pick a distinctive silhouette, age and
center of gravity. Make folds, hair masses and a deliberate light edge support the face.
Use broad value groups before accents. Preserve the readable gap between chin and wrists.
Plan how this specific character notices, thinks and reacts with gaze, brows and mouth.
Let a deliberate change of posture support each thought. Preserve consistent limb lengths
and widths and let the trunk hide the far upper arm in a three-quarter view.
"""

STANDARD = """
Test readability at two scales. In the small view check distinctive silhouette, balance,
legibility of the costume and limbs. In detail check separation of facial planes and hair,
gaze target and whether different thoughts can be read from brows, eyes and mouth together.
For action samples check that the far arm emerges from behind the torso plausibly, shoulder
to grip stays connected, contact and facial reactions read at the supplied beats.
Cite a specific panel or sampled beat for each failure and give the smallest useful repair.
A real loss of identity, legibility or emotional meaning requires an issue and passed=false.
Keep taste preferences advisory. No fixed ratio, palette, level of detail or facial shape.
"""

COMPARE = """
The top region is the only candidate. Below the horizontal divider is the project's
minimum craft reference (standing figure and facial beats), excluded from candidate samples.
Compare clarity of silhouette, modeling with light and expressiveness at comparable scales.
Evaluate the candidate's own intended emotions. It can surpass the reference in different
ways. Never require copying its appearance or repeat its anatomical flaws. Judge motion and
contact only from the candidate. If a required readability test falls short or cannot be
judged, report the visible consequence or missing view in issues and set passed=false.
For a pass, include concrete comparisons in the Chinese summary using the three headings
【轮廓】【光影】【表情】, each followed by an observation about the candidate versus the reference.
"""


NEGATIVE = """
The middle strip is the project's accepted minimum craft example. The LAST strip below
the second divider is a rejected sample. It has legible poses and emotions but too little
block construction, hair modeling and intentional cluster work. If the candidate resembles
that shortfall, do not pass it. Compare the candidate against both. Evaluate the candidate
alone for the requested role. Never transfer the examples' flaws or scores to it."""


@dataclass(frozen=True)
class Reference:
    commit: str
    sha256: str
    png: bytes
    rejected: bytes = b''

    def compare(self, poster):
        with Image.open(BytesIO(poster)) as sample, Image.open(BytesIO(self.png)) as ref:
            width = max(sample.width, ref.width)
            height = sample.height + 12 + ref.height
            sheet = Image.new('RGB', (width, height + (252 if self.rejected else 0)), '#faf5ee')
            sheet.paste(sample, (0, 0))
            sheet.paste('#352941', (0, sample.height, width, sample.height + 12))
            sheet.paste(ref, ((width - ref.width)//2, sample.height + 12))
            extra = {}
            if self.rejected:
                with Image.open(BytesIO(self.rejected)) as rejected:
                    sheet.paste('#8b3826', (0, height, width, height + 12))
                    sheet.paste(rejected, ((width - rejected.width)//2, height+12))
                extra['rejected_sha256'] = sha256(self.rejected).hexdigest()
            out = BytesIO()
            sheet.save(out, 'PNG')
            data = out.getvalue()
            return data, dict(commit=self.commit, sha256=self.sha256,
                              candidate_sha256=sha256(poster).hexdigest(),
                              sheet_sha256=sha256(data).hexdigest(), candidate_height=sample.height, **extra)


def load_reference(repository, pid):
    """Resolve an operator pin before paid work. No lookup outside this project's directory."""
    error = 'character_review_evidence_reference_invalid'
    try:
        entries = json.loads(os.environ.get('VIDEO_ART_REVIEW_REFERENCES', '{}'))
        require(type(entries) is dict, error, 503)
        if pid not in entries:
            return None
        pin = entries[pid]
        require(type(pin) is dict and set(pin) - {'rejected_sha256'} == {'commit', 'sha256'}
                and re.fullmatch('[a-f0-9]{40}', pin['commit'])
                and re.fullmatch('[a-f0-9]{64}', pin['sha256'])
                and re.fullmatch('[a-zA-Z0-9_-]+', pid), error, 503)
        require(repository is not None, 'series_art_repository_unavailable', 503)
        files = repository.git.read_files(pin['commit'], f'projects/{pid}/review-reference')
        def checked(name, expected):
            raw = files.get(name)
            require(bool(raw) and len(raw) <= 512 * 1024 and sha256(raw).hexdigest() == expected, error, 503)
            with Image.open(BytesIO(raw)) as img:
                require(img.format == 'PNG' and img.size == (1228, 240) and img.mode == 'RGB', error, 503)
                img.load()
            return raw
        return Reference(pin['commit'], pin['sha256'], checked('quality.png',pin['sha256']),
                         checked('rejected.png',pin['rejected_sha256']) if 'rejected_sha256' in pin else b'')
    except (ValueError, TypeError, OSError, Image.DecompressionBombError) as exc:
        raise ServiceError(error, 503) from exc


def check_comparison(value, evidence):
    if value.get('passed') is True:
        summary = value.get('summary')
        require(type(summary) is str and all(re.search('【' + key + '】[^【】]*[一-鿿]', summary)
                for key in ('轮廓', '光影', '表情')), 'character_review_evidence_incomplete', 409)
    return dict(value, comparison=evidence)
