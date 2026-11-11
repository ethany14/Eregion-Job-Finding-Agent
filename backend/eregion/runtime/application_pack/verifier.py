"""Conservative verifier shared by resume, cover letter and answer artifacts."""
from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import RLock

from eregion.runtime.application_pack.types import (
    ApplicationAnswer, ArtifactVerification, ClaimIssue, CoverLetter,
    EvidenceSnapshotItem, GroundedBlock,
)
from eregion.domain.domain import normalize_text
from eregion.domain.schemas import TailoredResume


def _blocks(content: dict, artifact_type: str) -> list[GroundedBlock]:
    if artifact_type == "cover_letter":
        return CoverLetter.model_validate(content).blocks
    if artifact_type == "application_answer":
        return ApplicationAnswer.model_validate(content).answer_blocks
    resume = TailoredResume.model_validate(content)
    return [GroundedBlock(block_id=f"resume-{index}", text=claim.text,
                          block_type="factual", evidence_ids=claim.evidence_ids,
                          evidence_version_ids=claim.evidence_ids)
            for index, claim in enumerate(resume.claims())]


def _directly_supported(claim: str, evidence: EvidenceSnapshotItem) -> bool:
    target = normalize_text(claim)
    for source in (evidence.claim_text, evidence.exact_quote or ""):
        normalized = normalize_text(source)
        start = normalized.find(target)
        if start < 0:
            continue
        preceding = re.split(r"\b(?:but|however|while)\b|[.;]", normalized[:start])[-1]
        following = re.split(r"\b(?:but|however|while)\b|[.;]", normalized[start + len(target):])[0]
        nearby = " ".join(preceding.split()[-3:] + following.split()[:3])
        if not re.search(r"\b(?:no|not|never|without|lack(?:s|ed|ing)?|didn't|haven't)\b", nearby):
            return True
    return False


def _contains_supported_text(claim: str, evidence: EvidenceSnapshotItem) -> bool:
    """Allow neutral framing around an intact quote, never additional facts."""
    target = normalize_text(claim)
    prefix = (
        r"(?:one relevant example(?: from my background)? is(?: that i)?\s*:?\s*|"
        r"my relevant experience includes(?: the following)?\s*:?\s*)?"
    )
    suffix = (
        r"(?:\s*this (?:work|experience|example) (?:aligns with|is relevant to) "
        r"(?:the|this) role(?:'s (?:backend |technical )?(?:focus|priorities|requirements))?\.?)?"
    )
    for source in (evidence.claim_text, evidence.exact_quote or ""):
        quote = normalize_text(source)
        if quote and re.fullmatch(prefix + re.escape(quote) + suffix, target):
            return True
    return False


def _listed_skill(claim: str, evidence: EvidenceSnapshotItem) -> bool:
    """A Skills bullet that is exactly one skill listed in its cited Skills text.

    These items are restored by code from the resume's own list, so there is no
    paraphrase to judge. Negated or uncertain clauses are never listed items.
    """
    from eregion.domain.quality import affirmative_skill_clauses
    target = normalize_text(claim)
    return bool(target) and any(target == normalize_text(item) for source in
        (evidence.claim_text, evidence.exact_quote or '') if source
        for item in affirmative_skill_clauses(source))


_FACT_WORDS = re.compile(
    r"\b(years?|built|led|managed|developed|used|deployed|have|has|bring|possess|"
    r"increased|reduced|experienced|skilled|expert|proficient|proven|"
    r"delivered|achieved|contributed|background|familiar|certified)\b|\d|"
    # "Experience" is a candidate claim only as someone's experience; "customer
    # experience" in an employer goal is not.
    r"\b(?:my|of|with|in|hands-on|prior|previous|professional|relevant)\s+experience\b|"
    r"\bexperience\s+(?:in|with|building|using|as|on|across|developing)\b", re.I)
_CANDIDATE = re.compile(r"\b(?:i|i'm|i've|i'd|me|my|mine|myself)\b", re.I)


def _mentions_role(text: str, role: str) -> bool:
    """The full posting title, or its main title before a team/location/start suffix."""
    written = normalize_text(text)
    main = re.split(r"\s+[-–—|:]\s+|,|\(", role, maxsplit=1)[0]
    return any(normalize_text(title) and normalize_text(title) in written for title in (role, main))


def _fact_subjects(text: str) -> tuple[bool, bool]:
    """(states a fact about the candidate, states a fact about someone else).

    A sentence with fact words is about the candidate when it is in the first
    person; otherwise it describes the employer, team or role.
    """
    candidate = employer = False
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        # "The role requires ..." left here was not stated exactly by the posting
        # (stated ones were removed before); it is an unverified claim, not context.
        if _EMPLOYER_ATTRIBUTION.match(_PERCEPTION_LEAD.sub("", sentence)):
            candidate = True
            continue
        if not _FACT_WORDS.search(sentence):
            continue
        if _CANDIDATE.search(sentence):
            candidate = True
        else:
            employer = True
    return candidate, employer


# Claims judged together in one request; chunks run in parallel.
JUDGE_CHUNK = 6
# Two at a time: more parallel requests slowed material writing on one provider key.
JUDGE_WORKERS = 2


def _judge_key(candidate: dict) -> str:
    return hashlib.sha256(json.dumps(candidate, sort_keys=True, ensure_ascii=False,
                                     default=str).encode()).hexdigest()


def _resume_quote_unchanged(claim: str, evidence: EvidenceSnapshotItem) -> bool:
    # With a single factual pass, substring matching cannot replace entailment:
    # "Python" inside "Learning Python" or "degree" inside "degree in progress"
    # has removed a material qualifier. Only an entire unchanged quote skips it.
    target = normalize_text(claim)
    return any(target == normalize_text(source) for source in
               (evidence.claim_text, evidence.exact_quote or '') if source)


_PERCEPTION_LEAD = re.compile(r"^\s*I\s+(?:understand|see|note|noticed|read)\s+(?:that\s+)?", re.I)
_EMPLOYER_ATTRIBUTION = re.compile(
    r"^\s*(?:the|this)\s+(?:[\w\s/&-]{0,60}?\s)?(?:role|position|team|job|posting|opening)\s+"
    r"(?P<verb>requires?|seeks?|needs?|calls\s+for|asks\s+for|looks\s+for|is\s+looking\s+for|"
    r"emphasi[sz]es|focuses\s+on|centers\s+on)\s+(?P<requirement>.+?)\s*[.!]?\s*$", re.I)
_FIRST_PERSON = re.compile(r"\b(?:i|i'm|i've|i'd|me|my|mine|myself)\b", re.I)
_NEGATION = frozenset("not no never without neither nor none isn't aren't doesn't don't won't "
                      "cannot can't n't".split())
_SOFT_QUALIFIERS = frozenset("preferred prefer preferably nice plus bonus optional desirable desired "
                             "ideally advantage advantageous helpful".split())
# Positive evidence that the job text states a requirement (not merely mentions a skill).
_HARD_CUES = frozenset("require requires required requirement requirements must need needs needed "
                       "minimum mandatory essential".split())
_LEADING_ARTICLES = frozenset({"a", "an", "the"})
_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "＇": "'"})


def _tokens(text: str) -> list[str]:
    # Keeps digits, "+" and word order: "3+ years" and "5 years" stay different.
    return re.findall(r"[a-z0-9+#]+(?:'[a-z]+)?", text.translate(_APOSTROPHES).lower())


def _negated(tokens) -> bool:
    return any(token in _NEGATION or token.endswith("n't") for token in tokens)


def _job_statements(employer_context: str):
    """(sentence tokens, heading tokens) pairs; a heading's qualifier applies to the
    lines below it until the next heading ('Preferred qualifications:' + bullets)."""
    heading: list[str] = []
    for raw in employer_context.translate(_APOSTROPHES).splitlines():
        line = raw.strip().lstrip("-*• ").strip()
        if not line:
            continue
        if ":" in line:
            head, line = line.split(":", 1)
            heading = _tokens(head)
            if not line.strip():
                continue
        elif len(_tokens(line)) <= 4 and not re.search(r"[.!?;]$", line) and (
                set(_tokens(line)) & (_SOFT_QUALIFIERS | _HARD_CUES | _NEGATION | {"qualifications"})):
            heading = _tokens(line)  # a bare heading line such as "Nice to have"
            continue
        for sentence in re.split(r"[.!?;]+", line):
            yield _tokens(sentence), heading


def _job_states_requirement(requirement: str, verb: str, employer_context: str) -> bool:
    """True only with positive evidence: one job sentence contains the requirement as a
    contiguous span; neither it nor its heading negates it; a hard verb also needs a
    requirement cue and no preferred/optional qualifier there. Anything else: False."""
    wanted = _tokens(requirement)
    while wanted and wanted[0] in _LEADING_ARTICLES:
        wanted = wanted[1:]
    if not wanted or _negated(wanted):
        return False
    hard = not re.match(r"(?:seeks?|looks\s+for|is\s+looking\s+for|emphasi[sz]es|focuses\s+on|centers\s+on)$",
                        verb.strip(), re.I)
    for tokens, heading in _job_statements(employer_context):
        if not any(tokens[i:i + len(wanted)] == wanted for i in range(len(tokens) - len(wanted) + 1)):
            continue
        scope = set(tokens) | set(heading)
        if _negated(tokens) or _negated(heading):
            continue
        if hard and (scope & _SOFT_QUALIFIERS or not scope & _HARD_CUES):
            continue
        if not hard and not scope & (_HARD_CUES | _SOFT_QUALIFIERS):
            continue
        return True
    return False


def _without_employer_requirements(text: str, employer_context: str | None) -> str:
    """Drop sentences that only restate a requirement the job text itself states.

    "I understand the role requires Python API experience." is employer context, not a
    candidate claim, when one job-text sentence contains that exact requirement span
    without negation or a weaker qualifier. Anything uncertain (no job text, a changed
    number, reordered or scattered words, negation, preferred vs required, any
    first-person claim) stays subject to the candidate-evidence checks.
    """
    if not employer_context:
        return text
    kept = []
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        body = _PERCEPTION_LEAD.sub("", sentence, count=1)
        match = _EMPLOYER_ATTRIBUTION.match(body)
        if (match and not _FIRST_PERSON.search(body)
                and _job_states_requirement(match.group("requirement"), match.group("verb"), employer_context)):
            continue
        kept.append(sentence)
    return " ".join(kept)

class ArtifactVerifier:
    """Check immutable citations first, then meaning through an injectable judge."""

    def __init__(self, semantic_judge=None):
        self._semantic_judge = semantic_judge
        # Verdicts for an identical claim, evidence and context are reused, so
        # re-checking a draft after a bullet is removed judges nothing again.
        self._verdicts: OrderedDict[str, tuple[bool, str]] = OrderedDict()
        self._lock = RLock()

    def _judge(self, candidates: list[dict]):
        """Judge in small parallel chunks; a failed chunk fails closed for its claims only."""
        supported, reasons, unavailable, pending = set(), {}, set(), []
        for candidate in candidates:
            key = _judge_key({k: v for k, v in candidate.items() if k != 'claim_id'})
            with self._lock:
                cached = self._verdicts.get(key)
            if cached is None:
                pending.append((key, candidate))
            elif cached[0]:
                supported.add(candidate['claim_id'])
            elif cached[1]:
                reasons[candidate['claim_id']] = cached[1]
        chunks = [pending[i:i + JUDGE_CHUNK] for i in range(0, len(pending), JUDGE_CHUNK)]

        def run(chunk):
            return self._semantic_judge([candidate for _, candidate in chunk])
        if len(chunks) == 1:
            outcomes = [self._outcome(run, chunks[0])]
        elif chunks:
            with ThreadPoolExecutor(max_workers=min(JUDGE_WORKERS, len(chunks)),
                                    thread_name_prefix='claim-judge') as pool:
                # Each request keeps the caller's accounting/usage context.
                futures = [pool.submit(copy_context().run, self._outcome, run, chunk) for chunk in chunks]
                outcomes = [future.result() for future in futures]
        else:
            outcomes = []
        for chunk, (result, failed) in zip(chunks, outcomes):
            for key, candidate in chunk:
                claim_id = candidate['claim_id']
                if failed:
                    unavailable.add(claim_id)
                    continue
                ok = claim_id in result
                reason = str(getattr(result, 'reasons', {}).get(claim_id, '') or '')
                with self._lock:
                    self._verdicts[key] = (ok, reason)
                    while len(self._verdicts) > 5000:
                        self._verdicts.popitem(last=False)
                if ok:
                    supported.add(claim_id)
                elif reason:
                    reasons[claim_id] = reason
        return supported, reasons, unavailable

    @staticmethod
    def _outcome(run, chunk):
        try:
            return run(chunk), False
        except Exception:
            return None, True

    def verify(self, content: dict, artifact_type: str,
               evidence: list[EvidenceSnapshotItem], *, max_length: int | None = None,
               expected_question: str | None = None,
               preferences: list[dict] | None = None,
               expected_role: str | None = None,
               employer_context: str | None = None,
               resume_sentences: list[str] | None = None) -> ArtifactVerification:
        by_id = {item.evidence_id: item for item in evidence}
        by_version = {item.evidence_version_id: item for item in evidence}
        issues: list[ClaimIssue] = []
        blocks = _blocks(content, artifact_type)
        if artifact_type == "tailored_resume":
            for preference in preferences or []:
                if preference.get("memory_key") != "resume.summary.max_sentences":
                    continue
                configured = (preference.get("content") or {}).get("max_sentences")
                if configured is None:
                    match = re.search(r"no more than (\d+|one|two|three|four) sentences?",
                                      preference.get("display_text", ""), re.I)
                    if match:
                        configured = {"one": 1, "two": 2, "three": 3, "four": 4}.get(
                            match.group(1).lower(), match.group(1))
                if configured is None:
                    continue
                try: maximum = int(configured)
                except (TypeError, ValueError): continue
                if maximum < 1: continue
                resume = TailoredResume.model_validate(content)
                summary = " ".join(block.text for block in resume.professional_summary)
                count = len([part for part in re.split(r"(?<=[.!?])\s+", summary.strip()) if part])
                if count > maximum:
                    issues.append(ClaimIssue(block_id="professional_summary", unsupported_text=summary,
                        reason="Confirmed summary sentence preference was exceeded.", cited_evidence_ids=[],
                        revision_instruction=f"Use at most {maximum} summary sentences."))
        if artifact_type == "application_answer" and expected_question is not None:
            answer = ApplicationAnswer.model_validate(content)
            if answer.question != expected_question:
                issues.append(ClaimIssue(block_id="question", unsupported_text="",
                    reason="The answer changed the user's application question.",
                    cited_evidence_ids=[], revision_instruction="Answer the original question."))
            for block in answer.answer_blocks:
                cited = [by_id.get(identifier) or by_version.get(identifier)
                         for identifier in block.evidence_ids + block.evidence_version_ids]
                cited = [item for item in cited if item is not None]
                normalized = normalize_text(block.text)
                if cited and any(normalized == normalize_text(source)
                    for item in cited for source in (item.claim_text, item.exact_quote or "")
                    if normalize_text(source)):
                    issues.append(ClaimIssue(block_id=block.block_id,
                        unsupported_text=block.text,
                        reason="Application answer merely copies a resume evidence sentence.",
                        cited_evidence_ids=block.evidence_ids,
                        revision_instruction=(
                            "Answer the question directly and integrate the supported evidence into natural prose.")))
        if artifact_type == "cover_letter":
            letter = CoverLetter.model_validate(content)
            if expected_role and len(letter.paragraphs) < 3:
                issues.append(ClaimIssue(block_id="structure", unsupported_text="",
                    reason="Cover letter needs at least three coherent paragraphs.",
                    cited_evidence_ids=[], revision_instruction=(
                        "Write an opening, one or two evidence-based fit paragraphs, and a concise closing paragraph.")))
            if expected_role and letter.paragraphs and letter.paragraphs[0].paragraph_type != "opening":
                issues.append(ClaimIssue(block_id="opening",
                    unsupported_text=letter.paragraphs[0].text,
                    reason="Cover letter does not begin with a role-specific opening.",
                    cited_evidence_ids=letter.paragraphs[0].evidence_ids,
                    revision_instruction="Begin with a concise opening for the verified target role."))
            if letter.greeting and letter.greeting.strip().casefold() not in {
                "dear hiring manager", "dear hiring manager,", "dear hiring team",
                "dear hiring team,", "hello", "hello,",
            }:
                issues.append(ClaimIssue(block_id="greeting", unsupported_text=letter.greeting,
                    reason="Greeting may invent a hiring-manager name.", cited_evidence_ids=[],
                    revision_instruction="Use a generic greeting or leave it blank."))
            if letter.closing and _FACT_WORDS.search(letter.closing):
                issues.append(ClaimIssue(block_id="closing", unsupported_text=letter.closing,
                    reason="Closing contains an unverified candidate claim.", cited_evidence_ids=[],
                    revision_instruction="Use a neutral closing."))
            seen_paragraphs: dict[str, str] = {}
            for index, paragraph in enumerate(letter.paragraphs, start=1):
                normalized = normalize_text(paragraph.text)
                if normalized in seen_paragraphs:
                    issues.append(ClaimIssue(block_id=f"paragraph-{index}",
                        unsupported_text=paragraph.text, reason="Cover letter repeats a paragraph.",
                        cited_evidence_ids=paragraph.evidence_ids,
                        revision_instruction="Remove the repeated paragraph."))
                seen_paragraphs[normalized] = paragraph.text
                cited = [by_id.get(identifier) or by_version.get(identifier)
                         for identifier in paragraph.evidence_ids + paragraph.evidence_version_ids]
                cited = [item for item in cited if item is not None]
                if cited and any(normalized == normalize_text(source)
                    for item in cited for source in (item.claim_text, item.exact_quote or "")
                    if normalize_text(source)):
                    issues.append(ClaimIssue(block_id=f"paragraph-{index}",
                        unsupported_text=paragraph.text,
                        reason="Cover letter paragraph merely copies a resume evidence sentence.",
                        cited_evidence_ids=paragraph.evidence_ids,
                        revision_instruction=(
                            "Integrate the evidence into natural prose and explain its relevance to the role.")))
                for sentence in resume_sentences or []:
                    if normalized and normalized == normalize_text(sentence):
                        issues.append(ClaimIssue(block_id=f"paragraph-{index}",
                            unsupported_text=paragraph.text,
                            reason="Cover letter repeats a resume sentence verbatim.",
                            cited_evidence_ids=paragraph.evidence_ids,
                            revision_instruction="Connect the evidence to the employer need without copying the resume sentence."))
            generic_phrases = (
                "i am writing to express my interest", "i believe i am the ideal candidate",
                "please find my resume attached",
            )
            generic_count = sum(normalize_text(phrase) in normalize_text(paragraph.text)
                                for phrase in generic_phrases for paragraph in letter.paragraphs)
            if generic_count > 0:
                issues.append(ClaimIssue(block_id="template-language", unsupported_text="",
                    reason="Cover letter contains generic template language.", cited_evidence_ids=[],
                    revision_instruction="Replace generic phrases with role-specific, evidence-backed fit."))
            if len(letter.paragraphs) >= 3 and expected_role and not _mentions_role(
                    " ".join(paragraph.text for paragraph in letter.paragraphs[:2]), expected_role):
                issues.append(ClaimIssue(block_id="opening", unsupported_text=letter.paragraphs[0].text,
                    reason="Opening does not reference the target role.", cited_evidence_ids=[],
                    revision_instruction="Reference the verified target role in the opening."))
        full_text = " ".join(block.text for block in blocks)
        if artifact_type == "cover_letter":
            letter = CoverLetter.model_validate(content)
            full_text = " ".join(filter(None, [letter.greeting, full_text, letter.closing]))
        effective_max_length = max_length if max_length is not None else (
            4_000 if artifact_type == "cover_letter" else None
        )
        if effective_max_length is not None and len(full_text) > effective_max_length:
            issues.append(ClaimIssue(block_id="length", unsupported_text="",
                reason="Character limit exceeded.", cited_evidence_ids=[],
                revision_instruction=f"Shorten to at most {effective_max_length} characters."))
        semantic_candidates = []
        for block in blocks:
            citations = [by_id.get(identifier) or by_version.get(identifier)
                         for identifier in block.evidence_ids + block.evidence_version_ids]
            citations = [item for item in citations if item is not None]
            valid_ids = bool(block.evidence_ids or block.evidence_version_ids) and all(
                identifier in by_id or identifier in by_version
                for identifier in block.evidence_ids + block.evidence_version_ids)
            if valid_ids and block.evidence_ids and block.evidence_version_ids:
                resolved = [by_id.get(value) or by_version.get(value) for value in block.evidence_ids]
                valid_ids = {value.evidence_version_id for value in resolved} == set(block.evidence_version_ids)
            # A verified role title (e.g. Intern 2027) is employer context, not a candidate metric.
            candidate_text = (_without_employer_requirements(block.text, employer_context)
                              if artifact_type == "cover_letter" else block.text)
            candidate_text = candidate_text.replace(expected_role, "") if expected_role else candidate_text
            cited_block = bool(block.evidence_ids or block.evidence_version_ids)
            if artifact_type == "tailored_resume":
                factual = block.block_type.value == "factual" or bool(_FACT_WORDS.search(candidate_text))
                candidate_fact = employer_fact = False
            else:
                # Who a sentence is about decides what can support it: a first-person
                # fact needs the candidate's evidence; a fact about the employer is
                # checked against the posting. The model's paragraph label does not.
                candidate_fact, employer_fact = _fact_subjects(candidate_text)
                factual = candidate_fact or (cited_block and (
                    employer_fact or block.block_type.value == "factual"))
            if cited_block and not valid_ids:
                reason = "Citation does not resolve to a matching confirmed evidence version."
            elif (artifact_type != "tailored_resume" and not cited_block and not candidate_fact
                    and employer_fact):
                if self._semantic_judge is not None and employer_context:
                    semantic_candidates.append({"claim_id": block.block_id, "claim": block.text,
                        "employer_context": employer_context, "evidence": []})
                    reason = None
                else:
                    reason = "A statement about the employer could not be checked against the posting."
            elif factual and artifact_type != "tailored_resume" and not block.evidence_version_ids:
                reason = "Factual claim must cite a confirmed evidence version."
            elif factual and (not valid_ids or not citations):
                reason = "Factual claim lacks a confirmed evidence version in this generation snapshot."
            elif factual and not any(
                    ((_resume_quote_unchanged(block.text, item) or _listed_skill(block.text, item))
                     if artifact_type == 'tailored_resume' else _directly_supported(block.text, item))
                    or (artifact_type in {"cover_letter", "application_answer"}
                        and _contains_supported_text(block.text, item))
                    for item in citations):
                if self._semantic_judge is not None:
                    # A resume bullet is a candidate fact; the posting can never
                    # support it, so it is not sent (or repeated per chunk) there.
                    context = None if artifact_type == 'tailored_resume' else employer_context
                    semantic_candidates.append({"claim_id": block.block_id,
                        "claim": block.text, **({"employer_context": context} if context else {}), "evidence": [
                            {"claim": item.claim_text, "quote": item.exact_quote,
                             "source_section": item.source_section,
                             "category": item.category,
                             "employer_or_project": item.employer_or_project,
                             "role": item.role, "start_date": item.start_date,
                             "end_date": item.end_date}
                            for item in citations]})
                    reason = None
                else:
                    reason = "The cited evidence does not directly support the complete claim."
            else:
                reason = None
            if reason:
                issues.append(ClaimIssue(block_id=block.block_id,
                    unsupported_text=block.text, reason=reason,
                    cited_evidence_ids=block.evidence_ids,
                    revision_instruction=("Preserve the meaning of supported evidence in natural prose without "
                        "adding facts, or remove the unsupported claim.")))
        # Reject the current draft before spending tokens judging its paraphrases.
        # A revised draft must go through every check again before approval.
        if semantic_candidates and not issues:
            supported, reasons, unavailable = self._judge(semantic_candidates)
            for candidate in semantic_candidates:
                if candidate["claim_id"] in supported:
                    continue
                block = next(b for b in blocks if b.block_id == candidate["claim_id"])
                reason = reasons.get(candidate["claim_id"])
                issues.append(ClaimIssue(block_id=block.block_id, unsupported_text=block.text,
                    reason=("Semantic verification is temporarily unavailable."
                            if candidate["claim_id"] in unavailable else
                            "The cited evidence does not entail the complete claim." + (
                                " " + reason[:800] if reason else "")),
                    cited_evidence_ids=block.evidence_ids,
                    revision_instruction="Verify against the cited evidence; remove any added facts."))
        return ArtifactVerification(passed=not issues, issues=issues)
