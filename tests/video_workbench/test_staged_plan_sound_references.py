from hashlib import sha256
import json

from agent_service.contracts import digest
from video_workbench.sound_learning_service import SoundLearningService
from video_workbench.staged_plan_sound_references import freeze_staged_sound_references


class SoundEngine:
    def study(self, url, targets, *, evidence_dir, deadline_at):
        (evidence_dir / 'reference.wav').write_bytes(b'reference clip')
        return dict(title='Source', results={
            target: dict(state='completed', evidence=[
                dict(label='Source clip', start_seconds=1, end_seconds=4, filename='reference.wav'),
            ], candidates=[
                dict(title=title, description='Use with care. https://example.test/private',
                     start_seconds=2, end_seconds=3)
                for title in ['Soft introduction', 'Reveal before impact', 'Quiet ending', 'Voice transition']
            ])
            for target in targets
        })


class PauseStudies:
    def __init__(self, source):
        self.source = source

    def list_studies(self, owner):
        if owner != 'owner':
            return []
        study = dict(id='a' * 32, source_id=self.source['source_id'], candidate_index=self.source['candidate_index'],
            source_start_seconds=2.1, source_end_seconds=2.75, state='ready',
            source_observation={'evidence': self.source['evidence'], 'url': self.source['source_url']},
            decision=dict(decision='approve', decided_at=123, primary_trial_ids=['private trial'],
                          listener='private listener'),
            confirmation=dict(recipe_total_ms=650, boundary_type='Reveal', before_anchor='private input'),
            measurements=dict(recipe=dict(wav_sha256='b' * 64)),
            synthesis=dict(model='test', voice='test voice', input_sha256='c' * 64, wav_sha256='d' * 64))
        return [dict(study, decision=dict(study['decision'], decision='reject')), study]


def test_sound_references_are_owner_scoped_bounded_and_bound_to_evidence(tmp_path):
    library = SoundLearningService(tmp_path / 'library.db', SoundEngine())
    for owner, video in [('owner', 'BV1xx411c7mD'), ('other', 'BV1W5411m7Br')]:
        library.submit_source(owner, 'reference', f'https://www.bilibili.com/video/{video}/',
                              ['narration', 'music', 'sound_effects'])
        assert library.advance()
    sound_ids = {row['source_id'] for row in library.list_skills('owner')}
    narration = next(row for row in library.list_skills('owner')
                     if row['target'] == 'narration' and row['title'] == 'Reveal before impact')
    planning = {'project': {'title': 'Reveal before impact'}, 'brief': {'goal': 'Reveal before impact'}}
    pause = PauseStudies(narration)

    rows = freeze_staged_sound_references('owner', library, pause, planning)

    assert rows == freeze_staged_sound_references('owner', library, pause, planning)
    assert len(rows) == 6
    assert rows[0]['id'] == 'pause-' + 'a' * 32
    assert rows[0]['evidence']['state'] == 'approved_pause_study'
    assert rows[0]['evidence']['recipe_wav_sha256'] == 'b' * 64
    assert rows[0]['evidence']['end_seconds'] == 2.75
    assert {row['library'] for row in rows} == {'sound_narration', 'sound_music', 'sound_effects'}
    assert {row['evidence']['source_id'] for row in rows} == sound_ids
    assert all(row['evidence']['clip']['sha256'] == sha256(b'reference clip').hexdigest() for row in rows)
    assert all(row['sha256'] == digest({key: value for key, value in row.items() if key != 'sha256'})
               for row in rows)
    output = json.dumps(rows)
    assert all(secret not in output for secret in ('https://', '/api/v1/', 'private trial', 'private listener',
                                                   'private input', 'reference.wav'))
    assert freeze_staged_sound_references('missing', library, pause, planning) == []
    other = freeze_staged_sound_references('other', library, pause, planning)
    assert other and sound_ids.isdisjoint(row['evidence']['source_id'] for row in other)
    assert all(row['evidence']['state'] == 'source_observation' for row in other)
