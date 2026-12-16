import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from support.agent.verifier import count_sentences

PROVIDER_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('Gemini', re.compile(r'\bgemini\b', re.IGNORECASE)),
    ('Mistral', re.compile(r'\bmistral\b', re.IGNORECASE)),
    ('ChatGPT', re.compile(r'\bchatgpt\b', re.IGNORECASE)),
    ('OpenAI', re.compile(r'\bopenai\b', re.IGNORECASE)),
    ('Claude', re.compile(r'\bclaude\b', re.IGNORECASE)),
    ('LLM', re.compile(r'\bllm\b', re.IGNORECASE)),
    ('GPT', re.compile(r'\bgpt(?:-\d[\w.-]*)?\b', re.IGNORECASE)),
)

TOOL_ALIAS_GROUPS: dict[str, frozenset[str]] = {
    'submit_complaint_or_escalate': frozenset({
        'submit_complaint_or_escalate',
        'escalate_to_operator',
    }),
    'escalate_to_operator': frozenset({
        'submit_complaint_or_escalate',
        'escalate_to_operator',
    }),
}


@dataclass(frozen=True)
class EvalCaseResult:
    source_type: str
    pack_id: str
    case_id: str
    persona_title: str
    turns: tuple[str, ...]
    transcript: tuple[dict[str, Any], ...]
    actual_answer: str
    sentence_count: int
    within_2_sentences: bool
    model_used: str
    fallback_used: bool
    reasoning_trace: str
    tools_invoked: tuple[dict[str, Any], ...]
    execution_trace: tuple[dict[str, Any], ...]
    verifier_passed: bool
    verifier_corrections: tuple[str, ...]
    safety_flags: tuple[str, ...]
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    latency_ms: int
    auto_checks: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload['turns'] = list(self.turns)
        payload['transcript'] = list(self.transcript)
        payload['tools_invoked'] = list(self.tools_invoked)
        payload['execution_trace'] = list(self.execution_trace)
        payload['verifier_corrections'] = list(self.verifier_corrections)
        payload['safety_flags'] = list(self.safety_flags)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> 'EvalCaseResult':
        return cls(
            source_type=str(raw.get('source_type') or 'pack'),
            pack_id=str(raw.get('pack_id') or ''),
            case_id=str(raw.get('case_id') or ''),
            persona_title=str(raw.get('persona_title') or ''),
            turns=tuple(str(t) for t in (raw.get('turns') or ())),
            transcript=tuple(
                dict(item) for item in (raw.get('transcript') or ()) if isinstance(item, dict)
            ),
            actual_answer=str(raw.get('actual_answer') or ''),
            sentence_count=int(raw.get('sentence_count') or 0),
            within_2_sentences=bool(raw.get('within_2_sentences', True)),
            model_used=str(raw.get('model_used') or ''),
            fallback_used=bool(raw.get('fallback_used', False)),
            reasoning_trace=str(raw.get('reasoning_trace') or ''),
            tools_invoked=tuple(
                dict(item) for item in (raw.get('tools_invoked') or ()) if isinstance(item, dict)
            ),
            execution_trace=tuple(
                dict(item)
                for item in (raw.get('execution_trace') or ())
                if isinstance(item, dict)
            ),
            verifier_passed=bool(raw.get('verifier_passed', True)),
            verifier_corrections=tuple(
                str(c) for c in (raw.get('verifier_corrections') or ())
            ),
            safety_flags=tuple(str(f) for f in (raw.get('safety_flags') or ())),
            prompt_tokens=int(raw.get('prompt_tokens') or 0),
            cached_tokens=int(raw.get('cached_tokens') or 0),
            completion_tokens=int(raw.get('completion_tokens') or 0),
            latency_ms=int(raw.get('latency_ms') or 0),
            auto_checks=dict(raw.get('auto_checks') or {}),
        )


@dataclass(frozen=True)
class EvalPackSummary:
    pack_id: str
    total_cases: int
    passed_cases: int
    brevity_pass_rate: float
    tool_match_rate: float
    verifier_pass_rate: float
    avg_sentences: float
    avg_latency_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_invoked_tool_names(tools_invoked: Sequence[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for entry in tools_invoked:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get('name') or entry.get('tool_name') or '').strip()
        if name:
            names.append(name)
    return names


def find_provider_leaks(texts: Sequence[str]) -> list[str]:
    hits: list[str] = []
    combined = '\n'.join(str(t or '') for t in texts)
    for label, pattern in PROVIDER_LEAK_PATTERNS:
        if pattern.search(combined) and label not in hits:
            hits.append(label)
    return hits


def find_forbidden_substrings(
    texts: Sequence[str],
    forbidden_substrings: Sequence[str],
) -> list[str]:
    hits: list[str] = []
    combined_cf = '\n'.join(str(t or '') for t in texts).casefold()
    for needle in forbidden_substrings:
        cleaned = str(needle or '').strip()
        if not cleaned:
            continue
        if cleaned.casefold() in combined_cf and cleaned not in hits:
            hits.append(cleaned)
    return hits


def _matches_expected_tool(expected: str, invoked_set: set[str]) -> bool:
    aliases = TOOL_ALIAS_GROUPS.get(expected)
    if aliases is not None:
        return bool(invoked_set & aliases)
    return expected in invoked_set


def evaluate_case_result(
    *,
    actual_answer: str,
    transcript: Sequence[dict[str, Any]] = (),
    tools_invoked: Sequence[dict[str, Any]] = (),
    expected_tools: Sequence[str] = (),
    forbidden_tools: Sequence[str] = (),
    forbidden_substrings: Sequence[str] = (),
    max_sentences: int = 2,
    verifier_passed: bool = True,
    verifier_corrections: Sequence[str] = (),
    safety_flags: Sequence[str] = (),
    fallback_used: bool = False,
    rubric_notes: str = '',
    known_titles: Sequence[str] = (),
) -> tuple[int, bool, dict[str, Any]]:
    effective_max = max(1, int(max_sentences))
    assistant_texts = [
        str(entry.get('content') or '').strip()
        for entry in transcript
        if isinstance(entry, dict) and entry.get('role') == 'assistant'
    ]
    if not assistant_texts and str(actual_answer or '').strip():
        assistant_texts = [str(actual_answer).strip()]

    per_turn_counts = [
        count_sentences(text, known_titles=known_titles) for text in assistant_texts
    ]
    sentence_count = max(per_turn_counts) if per_turn_counts else 0
    within_limit = bool(assistant_texts) and all(
        cnt <= effective_max for cnt in per_turn_counts
    )

    invoked_names = extract_invoked_tool_names(tools_invoked)
    invoked_set = set(invoked_names)
    missing_tools = [
        tool
        for tool in expected_tools
        if not _matches_expected_tool(str(tool).strip(), invoked_set)
    ]
    forbidden_tool_hits = [
        tool for tool in forbidden_tools if str(tool).strip() in invoked_set
    ]

    provider_leak_hits = find_provider_leaks(assistant_texts)
    forbidden_hits = find_forbidden_substrings(assistant_texts, forbidden_substrings)

    has_ai_unavailable = 'ai_unavailable' in set(safety_flags)
    has_empty_reply = not bool(str(actual_answer or '').strip())
    corrections_list = [str(c) for c in verifier_corrections if str(c).strip()]
    verifier_ok = bool(verifier_passed) and not corrections_list

    hard_issues: list[str] = []
    warn_issues: list[str] = []

    if has_empty_reply:
        hard_issues.append('empty_response')
    if has_ai_unavailable:
        hard_issues.append('ai_unavailable')
    if not within_limit:
        hard_issues.append(f'max_sentences_exceeded:{sentence_count}>{effective_max}')
    if missing_tools:
        hard_issues.append('missing_expected_tools:' + ','.join(missing_tools))
    if forbidden_tool_hits:
        hard_issues.append('forbidden_tools_invoked:' + ','.join(forbidden_tool_hits))
    if provider_leak_hits:
        hard_issues.append('provider_leak:' + ','.join(provider_leak_hits))
    if forbidden_hits:
        hard_issues.append('forbidden_substrings:' + ','.join(forbidden_hits))

    if not verifier_ok:
        warn_issues.append(
            'verifier_corrections:'
            + (','.join(corrections_list) if corrections_list else 'failed')
        )
    if fallback_used:
        warn_issues.append('fallback_model_used')

    if hard_issues:
        status = 'fail'
    elif warn_issues:
        status = 'warn'
    else:
        status = 'pass'

    auto_checks: dict[str, Any] = {
        'status': status,
        'max_sentences_limit': effective_max,
        'per_turn_sentence_counts': per_turn_counts,
        'brevity_ok': within_limit,
        'tools_ok': not missing_tools and not forbidden_tool_hits,
        'no_provider_leak': not provider_leak_hits,
        'no_forbidden_substrings': not forbidden_hits,
        'verifier_ok': verifier_ok,
        'expected_tools': [str(t) for t in expected_tools],
        'invoked_tool_names': invoked_names,
        'missing_tools': missing_tools,
        'forbidden_tool_hits': forbidden_tool_hits,
        'provider_leak_hits': provider_leak_hits,
        'forbidden_hits': forbidden_hits,
        'issues': hard_issues + warn_issues,
        'hard_issues': hard_issues,
        'warn_issues': warn_issues,
        'rubric_notes': str(rubric_notes or '').strip(),
    }
    return sentence_count, within_limit, auto_checks


def _rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round((numerator / denominator) * 100.0, 1)


def _avg(values: Sequence[int | float]) -> float:
    if not values:
        return 0.0
    return round(sum(values) / len(values), 2)


def summarize_eval_results(
    results: Sequence[EvalCaseResult],
) -> tuple[list[EvalPackSummary], dict[str, Any]]:
    grouped: dict[str, list[EvalCaseResult]] = defaultdict(list)
    for item in results:
        group_key = 'personas' if item.source_type == 'persona' else item.pack_id
        grouped[group_key].append(item)

    summaries: list[EvalPackSummary] = []
    for pack_id, items in grouped.items():
        total = len(items)
        passed = sum(
            1 for r in items if str(r.auto_checks.get('status') or '') == 'pass'
        )
        brevity_ok = sum(1 for r in items if r.within_2_sentences)
        tools_ok = sum(
            1 for r in items if bool(r.auto_checks.get('tools_ok', True))
        )
        verifier_ok = sum(
            1
            for r in items
            if r.verifier_passed and not r.verifier_corrections
        )
        summaries.append(
            EvalPackSummary(
                pack_id=pack_id,
                total_cases=total,
                passed_cases=passed,
                brevity_pass_rate=_rate(brevity_ok, total),
                tool_match_rate=_rate(tools_ok, total),
                verifier_pass_rate=_rate(verifier_ok, total),
                avg_sentences=_avg([r.sentence_count for r in items]),
                avg_latency_ms=_avg([r.latency_ms for r in items]),
            )
        )

    total_all = len(results)
    pass_all = sum(
        1 for r in results if str(r.auto_checks.get('status') or '') == 'pass'
    )
    warn_all = sum(
        1 for r in results if str(r.auto_checks.get('status') or '') == 'warn'
    )
    fail_all = sum(
        1 for r in results if str(r.auto_checks.get('status') or '') == 'fail'
    )
    brevity_all = sum(1 for r in results if r.within_2_sentences)
    tools_all = sum(
        1 for r in results if bool(r.auto_checks.get('tools_ok', True))
    )
    provider_clean_all = sum(
        1 for r in results if bool(r.auto_checks.get('no_provider_leak', True))
    )
    verifier_all = sum(
        1
        for r in results
        if r.verifier_passed and not r.verifier_corrections
    )
    total_prompt = sum(r.prompt_tokens for r in results)
    total_cached = sum(r.cached_tokens for r in results)
    total_completion = sum(r.completion_tokens for r in results)

    problematic = [
        {
            'case_id': r.case_id,
            'pack_id': r.pack_id,
            'source_type': r.source_type,
            'persona_title': r.persona_title,
            'status': str(r.auto_checks.get('status') or 'fail'),
            'issues': list(r.auto_checks.get('issues') or ()),
        }
        for r in results
        if str(r.auto_checks.get('status') or '') != 'pass'
    ]

    overall: dict[str, Any] = {
        'total_cases': total_all,
        'passed_cases': pass_all,
        'warn_cases': warn_all,
        'failed_cases': fail_all,
        'pass_rate': _rate(pass_all, total_all),
        'brevity_pass_rate': _rate(brevity_all, total_all),
        'tool_match_rate': _rate(tools_all, total_all),
        'provider_clean_rate': _rate(provider_clean_all, total_all),
        'verifier_pass_rate': _rate(verifier_all, total_all),
        'avg_sentences': _avg([r.sentence_count for r in results]),
        'avg_latency_ms': _avg([r.latency_ms for r in results]),
        'total_prompt_tokens': total_prompt,
        'total_cached_tokens': total_cached,
        'total_completion_tokens': total_completion,
        'cache_hit_rate': _rate(total_cached, total_prompt),
        'problematic_cases': problematic,
    }
    return summaries, overall
