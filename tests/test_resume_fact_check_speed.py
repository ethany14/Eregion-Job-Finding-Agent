"""The resume fact-check judges less, in parallel, and never twice. All data is fictional."""
import threading
import time

from eregion.runtime.application_pack.types import EvidenceSnapshotItem
from eregion.runtime.application_pack.verifier import JUDGE_CHUNK, ArtifactVerifier
from eregion.runtime.application_pack.workflow import _only_removed_claims
from eregion.domain.schemas import ResumeEntry, ResumeSection, SupportedClaim, TailoredResume


def evidence(key, text, category='experience'):
    return EvidenceSnapshotItem(evidence_id=key, evidence_version_id=key, content_hash='h', source_type='resume',
        selection_reason='test', associated_requirement_ids=[], claim_text=text, exact_quote=text, category=category)


SKILLS = evidence('E-skills', 'Languages: Python, SQL, Java', 'skill')
JOBS = [evidence(f'E-job{i}', f'Built reporting service number {i} in Python for the finance team.') for i in range(14)]


def resume(job_bullets, skills=('Python', 'SQL', 'Java')):
    def claim(text, key):
        return SupportedClaim(text=text, evidence_ids=[key], source_entry_id='SRC')
    return TailoredResume(sections=[
        ResumeSection(section_type='experience', title='Experience', entries=[
            ResumeEntry(entry_id='SRC', bullets=[claim(text, key) for text, key in job_bullets])]),
        ResumeSection(section_type='skills', title='Skills', entries=[
            ResumeEntry(entry_id='SRC-skills', bullets=[claim(s, 'E-skills') for s in skills])]),
    ]).model_dump(mode='json')


class Judge:
    """Records each request; claims containing 'AI' are unsupported."""
    def __init__(self, delay=0.0, fail_on=None):
        self.requests, self.delay, self.fail_on, self.lock = [], delay, fail_on, threading.Lock()
        self.active = self.peak = 0

    def __call__(self, candidates):
        with self.lock:
            self.requests.append([c['claim'] for c in candidates])
            self.posting_sent = getattr(self, 'posting_sent', False) or any('employer_context' in c for c in candidates)
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(self.delay)
            if self.fail_on and any(self.fail_on in c['claim'] for c in candidates):
                raise ConnectionError('synthetic provider failure')
            return {c['claim_id'] for c in candidates if 'AI' not in c['claim']}
        finally:
            with self.lock:
                self.active -= 1


def paraphrases(count, ai_index=None):
    return [((f'Built an {"AI " if i == ai_index else ""}reporting service ({i}) in Python for finance.'), f'E-job{i}')
            for i in range(count)]


def test_listed_skills_are_checked_in_code_not_by_the_judge():
    judge = Judge()
    verdict = ArtifactVerifier(judge).verify(resume(paraphrases(2)), 'tailored_resume', [SKILLS, *JOBS])
    assert verdict.passed
    judged = [claim for request in judge.requests for claim in request]
    assert 'Python' not in judged and len(judged) == 2


def test_claims_are_judged_in_parallel_chunks_without_the_posting():
    judge = Judge(delay=0.2)
    verifier = ArtifactVerifier(judge)
    content = resume(paraphrases(14, ai_index=3))
    verdict = verifier.verify(content, 'tailored_resume', [SKILLS, *JOBS], employer_context='Example posting text')
    assert not verdict.passed and [i.unsupported_text for i in verdict.issues] == [paraphrases(14, 3)[3][0]]
    assert len(judge.requests) == 3 and max(map(len, judge.requests)) <= JUDGE_CHUNK
    assert judge.peak > 1  # Chunks overlapped in time.
    assert not judge.posting_sent  # A resume bullet is never supported by the posting.


def test_rechecking_after_a_bullet_is_removed_judges_nothing_again():
    judge = Judge()
    verifier = ArtifactVerifier(judge)
    bullets = paraphrases(8, ai_index=2)
    assert not verifier.verify(resume(bullets), 'tailored_resume', [SKILLS, *JOBS]).passed
    calls = len(judge.requests)
    repaired = [b for i, b in enumerate(bullets) if i != 2]
    assert verifier.verify(resume(repaired), 'tailored_resume', [SKILLS, *JOBS]).passed
    assert len(judge.requests) == calls


def test_a_failed_chunk_fails_closed_only_for_its_own_claims():
    judge = Judge(fail_on='(7)')
    verdict = ArtifactVerifier(judge).verify(resume(paraphrases(12)), 'tailored_resume', [SKILLS, *JOBS])
    unavailable = [i for i in verdict.issues if 'temporarily unavailable' in i.reason]
    assert not verdict.passed and len(unavailable) == JUDGE_CHUNK


def test_only_a_removal_is_recognized_as_a_code_repair():
    before = resume(paraphrases(3))
    assert _only_removed_claims(before, resume(paraphrases(3)[:2]))
    assert not _only_removed_claims(before, before)
    reworded = paraphrases(3)[:1] + [('A new bullet written by the model.', 'E-job1')]
    assert not _only_removed_claims(before, resume(reworded))


def cover_letter(paragraph_type, text, cited=False):
    from eregion.runtime.application_pack.types import CoverLetter, CoverLetterParagraph
    ids = {'evidence_ids': ['E-job0'], 'evidence_version_ids': ['E-job0']} if cited else {}
    return CoverLetter(paragraphs=[
        CoverLetterParagraph(paragraph_type='opening', text='I am applying for the Analyst role at Example Corp.'),
        CoverLetterParagraph(paragraph_type=paragraph_type, text=text, **ids)]).model_dump(mode='json')


def test_a_future_intent_paragraph_labelled_fit_is_not_an_uncited_fact():
    text = ('I would welcome the opportunity to work on review systems that balance loss, '
            'implementation cost, and customer experience.')
    assert ArtifactVerifier().verify(cover_letter('fit', text), 'cover_letter', JOBS).passed


def test_uncited_candidate_facts_in_a_cover_letter_still_fail():
    for text in ('I would welcome the chance to bring 5 years of Python experience.',
                 'I would welcome the chance to apply my experience building APIs.',
                 'I built a reporting dashboard. I would welcome the chance to do more.'):
        verdict = ArtifactVerifier().verify(cover_letter('fit', text), 'cover_letter', JOBS)
        assert not verdict.passed and 'must cite' in verdict.issues[0].reason, text


def test_a_sentence_about_the_employer_is_checked_against_the_posting():
    seen = []
    def judge(candidates):
        seen.extend(candidates)
        return {c['claim_id'] for c in candidates}
    opening = ('I am applying for the Android Engineer role at Example Co. The Guest team builds '
               'experiences that bring new guests in and keep them coming back.')
    content = cover_letter('opening', opening)
    verdict = ArtifactVerifier(judge).verify(content, 'cover_letter', JOBS, employer_context='Example posting')
    assert verdict.passed
    assert [c['evidence'] for c in seen] == [[]] and seen[0]['employer_context'] == 'Example posting'
    # Without a posting to check against, the employer statement is not accepted.
    assert not ArtifactVerifier(judge).verify(content, 'cover_letter', JOBS).passed


def test_the_main_title_is_enough_to_name_the_role():
    from eregion.runtime.application_pack.verifier import _mentions_role
    assert _mentions_role('I am applying for the Associate Analyst role.', 'Associate Analyst - 2027 Start Dates')
    assert _mentions_role('I am applying for the Analyst role.', 'Analyst, Payments Team')
    assert not _mentions_role('I am applying for this role.', 'Analyst, Payments Team')


def test_greeting_and_sign_off_are_repaired_not_failed():
    from eregion.runtime.application_pack.workflow import normalize_letter_frame
    content = {**cover_letter('motivation', 'I would welcome the opportunity to join the team.'),
               'greeting': 'Dear Jordan Example,', 'closing': 'With 5 years of Python, Sincerely,'}
    fixed = normalize_letter_frame(content)
    assert fixed['greeting'] == 'Dear Hiring Team,' and fixed['closing'] == 'Sincerely,'
    kept = normalize_letter_frame({**content, 'greeting': 'Dear Hiring Manager,', 'closing': 'Best regards,'})
    assert kept['greeting'] == 'Dear Hiring Manager,' and kept['closing'] == 'Best regards,'
    # A first-person sign-off without a claim is not rejected.
    letter = {**cover_letter('motivation', 'I would welcome the opportunity to join the team.'),
              'closing': 'I look forward to hearing from you. Sincerely,'}
    assert ArtifactVerifier().verify(letter, 'cover_letter', JOBS).passed
