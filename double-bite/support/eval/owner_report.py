import html
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .evaluator import EvalCaseResult, EvalPackSummary, summarize_eval_results

_INLINE_CODE_RE = re.compile(r'`([^`\n]+)`')
_INLINE_BOLD_RE = re.compile(r'\*\*([^\n*](?:[^\n]*?[^\n*])?)\*\*')
_INLINE_ITALIC_RE = re.compile(r'(?<!\*)\*([^\n*]+)\*(?!\*)')
_TABLE_SEP_RE = re.compile(r'^\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?$')
_ORDERED_LIST_RE = re.compile(r'^\s*\d+\.\s+(.+)$')
_UNORDERED_LIST_RE = re.compile(r'^\s*[-*]\s+(.+)$')
_HEADING_RE = re.compile(r'^(#{1,4})\s+(.+)$')


def write_results_jsonl(path: Path, results: Sequence[EvalCaseResult]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(item.to_dict(), ensure_ascii=False)
        for item in results
    ]
    path.write_text('\n'.join(lines) + ('\n' if lines else ''), encoding='utf-8')


def load_results_jsonl(path: Path) -> list[EvalCaseResult]:
    items: list[EvalCaseResult] = []
    if not path.is_file():
        return items
    for raw_line in path.read_text(encoding='utf-8').splitlines():
        cleaned = raw_line.strip()
        if not cleaned:
            continue
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            items.append(EvalCaseResult.from_dict(parsed))
    return items


def _status_emoji(status: str) -> str:
    if status == 'pass':
        return 'PASS'
    if status == 'warn':
        return 'WARN'
    return 'FAIL'


def _format_tools_brief(tools_invoked: Sequence[dict[str, Any]]) -> str:
    if not tools_invoked:
        return '—'
    parts: list[str] = []
    for entry in tools_invoked:
        name = str(entry.get('name') or entry.get('tool_name') or 'unknown')
        args = entry.get('arguments')
        ok_flag = entry.get('ok')
        mark = 'ok' if ok_flag is not False else 'err'
        args_str = json.dumps(args, ensure_ascii=False) if isinstance(args, dict) and args else '{}'
        parts.append(f'`{name}({args_str})` [{mark}]')
    return '; '.join(parts)


def render_owner_markdown_report(
    results: Sequence[EvalCaseResult],
    summaries: Sequence[EvalPackSummary],
    overall: dict[str, Any],
    *,
    run_id: str,
    mode: str,
    started_at: str,
    before_results: Sequence[EvalCaseResult] | None = None,
) -> str:
    models_used = sorted({r.model_used for r in results if r.model_used})
    lines: list[str] = [
        f'# Отчёт оценки ИИ-консьержа Double Bite (`{run_id}`)',
        '',
        f'- **Режим прогона:** `{mode}`',
        f'- **Дата/время:** `{started_at}`',
        f'- **Модели:** `{", ".join(models_used) if models_used else "—"}`',
        (
            f'- **Всего кейсов/персон:** `{overall["total_cases"]}` '
            f'(PASS: `{overall["passed_cases"]}`, WARN: `{overall["warn_cases"]}`, '
            f'FAIL: `{overall["failed_cases"]}`)'
        ),
        (
            f'- **Соблюдение <= 2 предложений:** `{overall["brevity_pass_rate"]}%` | '
            f'**Совпадение инструментов:** `{overall["tool_match_rate"]}%` | '
            f'**Без утечки провайдера ИИ:** `{overall["provider_clean_rate"]}%` | '
            f'**ResponseVerifier pass:** `{overall["verifier_pass_rate"]}%`'
        ),
        (
            f'- **Средняя длина:** `{overall["avg_sentences"]}` предл. | '
            f'**Средняя задержка:** `{overall["avg_latency_ms"]}` мс | '
            f'**Токены:** prompt=`{overall["total_prompt_tokens"]}`, '
            f'cached=`{overall["total_cached_tokens"]}` (`{overall["cache_hit_rate"]}%`), '
            f'completion=`{overall["total_completion_tokens"]}`'
        ),
        '',
    ]

    if before_results:
        _, before_overall = summarize_eval_results(before_results)
        lines.extend([
            '## Сравнение «До / После»',
            '',
            '| Метрика | До | После | Дельта |',
            '| :--- | :---: | :---: | :---: |',
            (
                f'| PASS rate | {before_overall["pass_rate"]}% | '
                f'{overall["pass_rate"]}% | '
                f'{round(overall["pass_rate"] - before_overall["pass_rate"], 1):+}% |'
            ),
            (
                f'| <= 2 предложений | {before_overall["brevity_pass_rate"]}% | '
                f'{overall["brevity_pass_rate"]}% | '
                f'{round(overall["brevity_pass_rate"] - before_overall["brevity_pass_rate"], 1):+}% |'
            ),
            (
                f'| Совпадение инструментов | {before_overall["tool_match_rate"]}% | '
                f'{overall["tool_match_rate"]}% | '
                f'{round(overall["tool_match_rate"] - before_overall["tool_match_rate"], 1):+}% |'
            ),
            (
                f'| ResponseVerifier pass | {before_overall["verifier_pass_rate"]}% | '
                f'{overall["verifier_pass_rate"]}% | '
                f'{round(overall["verifier_pass_rate"] - before_overall["verifier_pass_rate"], 1):+}% |'
            ),
            (
                f'| Средняя задержка (мс) | {before_overall["avg_latency_ms"]} | '
                f'{overall["avg_latency_ms"]} | '
                f'{round(overall["avg_latency_ms"] - before_overall["avg_latency_ms"], 1):+} |'
            ),
            '',
        ])

    lines.extend([
        '## Сводная таблица по пачкам и персонам',
        '',
        '| Группа | Всего | PASS | <= 2 предл. | Инструменты | Verifier | Ср. предл. | Ср. задержка (мс) |',
        '| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |',
    ])
    for summary in summaries:
        lines.append(
            f'| `{summary.pack_id}` | {summary.total_cases} | {summary.passed_cases} | '
            f'{summary.brevity_pass_rate}% | {summary.tool_match_rate}% | '
            f'{summary.verifier_pass_rate}% | {summary.avg_sentences} | '
            f'{summary.avg_latency_ms} |'
        )
    lines.append('')

    problematic = overall.get('problematic_cases') or []
    lines.append('## Проблемные кейсы и персоны (WARN / FAIL)')
    lines.append('')
    if not problematic:
        lines.append('Автопроверки не выявили проблемных кейсов.')
    else:
        for prob in problematic:
            issues_str = ', '.join(prob.get('issues') or ())
            lines.append(
                f'- **[{str(prob["status"]).upper()}]** `{prob["case_id"]}` '
                f'({prob["persona_title"] or prob["pack_id"]}): {issues_str}'
            )
    lines.append('')

    lines.append('## Подробный разбор диалогов')
    lines.append('')
    for item in results:
        status = str(item.auto_checks.get('status') or 'fail')
        header_label = item.persona_title or f'{item.pack_id} / {item.case_id}'
        lines.extend([
            f'### [{_status_emoji(status)}] `{item.case_id}` — {header_label}',
            '',
            (
                f'- **Источник:** `{item.source_type}` (`{item.pack_id}`) | '
                f'**Модель:** `{item.model_used}` (fallback=`{item.fallback_used}`) | '
                f'**Предложений:** `{item.sentence_count}` (<=2: `{item.within_2_sentences}`) | '
                f'**Задержка:** `{item.latency_ms} мс` | '
                f'**Токены:** `{item.prompt_tokens}` (cached `{item.cached_tokens}`) / `{item.completion_tokens}`'
            ),
            f'- **Вызванные инструменты:** {_format_tools_brief(item.tools_invoked)}',
            (
                f'- **ResponseVerifier:** passed=`{item.verifier_passed}`, '
                f'corrections=`{list(item.verifier_corrections)}`, '
                f'safety_flags=`{list(item.safety_flags)}`'
            ),
            f'- **Автопроверки:** `{", ".join(item.auto_checks.get("issues") or []) or "OK"}`',
            '',
            '**Переписка:**',
            '',
        ])
        for entry in item.transcript:
            role_label = 'Клієнт' if entry.get('role') == 'user' else 'Асистент'
            content = str(entry.get('content') or '').strip()
            turn_sents = entry.get('sentence_count')
            suffix = f' _({turn_sents} реч.)_' if turn_sents is not None else ''
            lines.append(f'- **{role_label}:** {content}{suffix}')
        lines.append('')
        if item.reasoning_trace:
            snippet = item.reasoning_trace.strip()
            if len(snippet) > 1500:
                snippet = snippet[:1500] + '...'
            lines.extend([
                '<details>',
                '<summary>Рассуждения модели (reasoning_trace)</summary>',
                '',
                '```text',
                snippet,
                '```',
                '</details>',
                '',
            ])
        lines.append('---')
        lines.append('')

    return '\n'.join(lines).strip() + '\n'


def _safe_json_for_script(data: Any) -> str:
    raw = json.dumps(data, ensure_ascii=False)
    return raw.replace('</', '<\\/')


def _render_inline_md(text: str, *, with_status_badges: bool = False) -> str:
    escaped = html.escape(str(text or ''))
    code_slots: list[str] = []

    def _stash_code(match: re.Match[str]) -> str:
        idx = len(code_slots)
        code_slots.append(f'<code class="md-code">{match.group(1)}</code>')
        return f'\x00CODE{idx}\x00'

    working = _INLINE_CODE_RE.sub(_stash_code, escaped)
    working = _INLINE_BOLD_RE.sub(r'<strong>\1</strong>', working)
    working = _INLINE_ITALIC_RE.sub(r'<em>\1</em>', working)

    if with_status_badges:
        working = re.sub(
            r'<strong>(PASS|WARN|FAIL)</strong>',
            lambda m: f'<span class="md-badge md-badge-{m.group(1).lower()}">{m.group(1)}</span>',
            working,
        )
        working = re.sub(
            r'\[(P0|P1|P2)([^\]]*)\]',
            lambda m: f'<span class="md-prio md-prio-{m.group(1).lower()}">{m.group(1)}{m.group(2)}</span>',
            working,
        )

    for idx, snippet in enumerate(code_slots):
        working = working.replace(f'\x00CODE{idx}\x00', snippet)
    return working


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith('|'):
        stripped = stripped[1:]
    if stripped.endswith('|'):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split('|')]


def _render_markdown_to_html(md_text: str) -> str:
    lines = str(md_text or '').splitlines()
    out: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]
        stripped = line.strip()

        if not stripped:
            idx += 1
            continue

        if stripped == '---' or stripped == '***':
            out.append('<hr class="md-hr">')
            idx += 1
            continue

        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            level = min(4, len(heading_match.group(1)) + 1)
            body = _render_inline_md(heading_match.group(2), with_status_badges=True)
            out.append(f'<h{level} class="md-h{level}">{body}</h{level}>')
            idx += 1
            continue

        if (
            '|' in stripped
            and idx + 1 < total
            and _TABLE_SEP_RE.match(lines[idx + 1].strip())
        ):
            headers = _split_table_row(stripped)
            idx += 2
            rows: list[list[str]] = []
            while idx < total and '|' in lines[idx].strip() and lines[idx].strip():
                rows.append(_split_table_row(lines[idx]))
                idx += 1
            th_html = ''.join(
                f'<th>{_render_inline_md(h, with_status_badges=True)}</th>'
                for h in headers
            )
            body_rows: list[str] = []
            for row in rows:
                padded = row + [''] * max(0, len(headers) - len(row))
                tds = ''.join(
                    f'<td>{_render_inline_md(cell, with_status_badges=True)}</td>'
                    for cell in padded[: len(headers)]
                )
                body_rows.append(f'<tr>{tds}</tr>')
            out.append(
                '<div class="md-table-wrap"><table class="md-table">'
                f'<thead><tr>{th_html}</tr></thead>'
                f'<tbody>{"".join(body_rows)}</tbody>'
                '</table></div>'
            )
            continue

        if _UNORDERED_LIST_RE.match(line):
            items: list[str] = []
            while idx < total and _UNORDERED_LIST_RE.match(lines[idx]):
                m = _UNORDERED_LIST_RE.match(lines[idx])
                if m:
                    items.append(
                        f'<li>{_render_inline_md(m.group(1), with_status_badges=True)}</li>'
                    )
                idx += 1
            out.append(f'<ul class="md-list">{"".join(items)}</ul>')
            continue

        if _ORDERED_LIST_RE.match(line):
            items = []
            while idx < total and _ORDERED_LIST_RE.match(lines[idx]):
                m = _ORDERED_LIST_RE.match(lines[idx])
                if m:
                    items.append(
                        f'<li>{_render_inline_md(m.group(1), with_status_badges=True)}</li>'
                    )
                idx += 1
            out.append(f'<ol class="md-list">{"".join(items)}</ol>')
            continue

        para_lines: list[str] = [stripped]
        idx += 1
        while (
            idx < total
            and lines[idx].strip()
            and not _HEADING_RE.match(lines[idx].strip())
            and not _UNORDERED_LIST_RE.match(lines[idx])
            and not _ORDERED_LIST_RE.match(lines[idx])
            and lines[idx].strip() not in ('---', '***')
            and not (
                '|' in lines[idx].strip()
                and idx + 1 < total
                and _TABLE_SEP_RE.match(lines[idx + 1].strip())
            )
        ):
            para_lines.append(lines[idx].strip())
            idx += 1
        out.append(
            f'<p class="md-p">{_render_inline_md(" ".join(para_lines), with_status_badges=True)}</p>'
        )

    return '\n'.join(out)


def _render_card_html(item: EvalCaseResult) -> str:
    status = str(item.auto_checks.get('status') or 'fail')
    badge_cls = f'badge-{status}'
    title_text = html.escape(item.persona_title or f'{item.pack_id} · {item.case_id}')
    case_id_esc = html.escape(item.case_id)
    pack_id_esc = html.escape(item.pack_id)
    source_esc = html.escape(item.source_type)
    model_esc = html.escape(item.model_used or '—')
    rubric_esc = html.escape(str(item.auto_checks.get('rubric_notes') or ''))
    issues = list(item.auto_checks.get('issues') or ())

    bubbles: list[str] = []
    for turn in item.transcript:
        role = str(turn.get('role') or 'user')
        raw_content = str(turn.get('content') or '')
        content_html = (
            _render_inline_md(raw_content).replace('\n', '<br>')
            if raw_content.strip()
            else '<span class="muted"><em>(порожня відповідь — 0 символів)</em></span>'
        )
        is_user = role == 'user'
        role_label = 'Клієнт' if is_user else 'Асистент Double Bite'
        turn_meta = ''
        if not is_user and turn.get('sentence_count') is not None:
            sc = int(turn['sentence_count'])
            max_limit = int(item.auto_checks.get('max_sentences_limit', 2))
            sc_cls = 'pill-ok' if (0 < sc <= max_limit) else 'pill-fail'
            turn_meta = f'<span class="mini-pill {sc_cls}">{sc} реч.</span>'
        bubbles.append(
            f'<div class="msg {"msg-user" if is_user else "msg-ai"}">'
            f'<div class="msg-head"><span>{role_label}</span>{turn_meta}</div>'
            f'<div class="msg-body">{content_html}</div>'
            f'</div>'
        )
    transcript_html = '\n'.join(bubbles)

    tools_blocks: list[str] = []
    for entry in item.tools_invoked:
        t_name = html.escape(str(entry.get('name') or entry.get('tool_name') or 'unknown'))
        t_args = html.escape(json.dumps(entry.get('arguments') or {}, ensure_ascii=False))
        t_res = html.escape(str(entry.get('result_summary') or ''))
        t_ok = 'OK' if entry.get('ok') is not False else 'ERR'
        tools_blocks.append(
            f'<div class="tool-row"><strong>{t_name}</strong> '
            f'<span class="mono">[{t_ok}]</span><div class="mono small">{t_args}</div>'
            f'{f"<div class=small>{t_res}</div>" if t_res else ""}</div>'
        )
    tools_html = (
        '\n'.join(tools_blocks)
        if tools_blocks
        else '<div class="muted small">Інструменти не викликалися.</div>'
    )

    reasoning_esc = (
        html.escape(item.reasoning_trace.strip())
        if item.reasoning_trace
        else 'Рассуждения не зафиксированы.'
    )
    issues_html = (
        '<div class="issues-box">'
        + ''.join(f'<span class="issue-chip">{html.escape(str(i))}</span>' for i in issues)
        + '</div>'
        if issues
        else ''
    )

    brevity_cls = 'pill-ok' if item.within_2_sentences else 'pill-fail'
    tools_cls = 'pill-ok' if item.auto_checks.get('tools_ok', True) else 'pill-fail'
    verifier_cls = 'pill-ok' if (item.verifier_passed and not item.verifier_corrections) else 'pill-warn'
    leak_cls = 'pill-ok' if item.auto_checks.get('no_provider_leak', True) else 'pill-fail'

    search_blob = html.escape(
        ' '.join([
            item.case_id,
            item.pack_id,
            item.persona_title,
            item.actual_answer,
            ' '.join(item.turns),
        ]).casefold()
    )

    verifier_label = 'OK' if (item.verifier_passed and not item.verifier_corrections) else 'Fix'
    provider_label = 'Чисто' if item.auto_checks.get('no_provider_leak', True) else 'Витік!'
    rubric_details = (
        '<details><summary>Критерій оцінки (rubric)</summary>'
        f'<div class="small">{rubric_esc}</div></details>'
        if rubric_esc
        else ''
    )

    return (
        f'<article class="eval-card" data-case-id="{case_id_esc}" '
        f'data-source="{source_esc}" data-pack="{pack_id_esc}" '
        f'data-status="{status}" data-search="{search_blob}">'
        f'<header class="card-head">'
        f'<div>'
        f'<div class="card-kicker"><span class="mono">{case_id_esc}</span> · '
        f'<span>{pack_id_esc}</span> · <span>{"Персона" if item.source_type == "persona" else "FAQ Пачка"}</span></div>'
        f'<h3 class="card-title">{title_text}</h3>'
        f'</div>'
        f'<span class="status-badge {badge_cls}">{status.upper()}</span>'
        f'</header>'
        f'<div class="metrics-row">'
        f'<span class="mini-pill {brevity_cls}">Макс. {item.sentence_count}/2 реч.</span>'
        f'<span class="mini-pill {tools_cls}">Інстр.: {len(item.tools_invoked)}</span>'
        f'<span class="mini-pill {verifier_cls}">Verifier: {verifier_label}</span>'
        f'<span class="mini-pill {leak_cls}">Провайдер: {provider_label}</span>'
        f'<span class="mini-pill pill-neutral">{item.latency_ms} мс</span>'
        f'<span class="mini-pill pill-neutral">'
        f'{item.prompt_tokens} in ({item.cached_tokens} cached) / {item.completion_tokens} out'
        f'</span>'
        f'<span class="mini-pill pill-neutral">{model_esc}</span>'
        f'</div>'
        f'{issues_html}'
        f'<div class="transcript">{transcript_html}</div>'
        f'<div class="details-stack">'
        f'<details><summary>Рассуждения модели (reasoning_trace)</summary>'
        f'<pre class="trace-pre">{reasoning_esc}</pre></details>'
        f'<details><summary>Викликані інструменти ({len(item.tools_invoked)})</summary>'
        f'<div class="tools-box">{tools_html}</div></details>'
        f'{rubric_details}'
        f'</div>'
        f'<footer class="owner-controls">'
        f'<div class="rating-group" role="group" aria-label="Оценка владельца">'
        f'<button type="button" class="rate-btn" data-rate="ok" '
        f'onclick="setRating(\'{case_id_esc}\', \'ok\')">👍 OK</button>'
        f'<button type="button" class="rate-btn" data-rate="weak" '
        f'onclick="setRating(\'{case_id_esc}\', \'weak\')">⚠️ Слабо</button>'
        f'<button type="button" class="rate-btn" data-rate="bad" '
        f'onclick="setRating(\'{case_id_esc}\', \'bad\')">👎 Плохо</button>'
        f'</div>'
        f'<textarea class="note-input" rows="2" placeholder="Заметка владельца: что поправить в ответе или логике..." '
        f'oninput="setNote(\'{case_id_esc}\', this.value)"></textarea>'
        f'</footer>'
        f'</article>'
    )


def render_owner_review_html(
    results: Sequence[EvalCaseResult],
    summaries: Sequence[EvalPackSummary],
    overall: dict[str, Any],
    *,
    run_id: str,
    mode: str,
    started_at: str,
    agents_verdict_md: str = '',
    before_results: Sequence[EvalCaseResult] | None = None,
) -> str:
    pack_options = sorted({r.pack_id for r in results if r.pack_id})
    pack_select_html = '\n'.join(
        f'<option value="{html.escape(pid)}">{html.escape(pid)}</option>'
        for pid in pack_options
    )
    cards_html = '\n'.join(_render_card_html(item) for item in results)

    before_banner_html = ''
    if before_results:
        _, before_overall = summarize_eval_results(before_results)
        pass_delta = round(overall['pass_rate'] - before_overall['pass_rate'], 1)
        brev_delta = round(
            overall['brevity_pass_rate'] - before_overall['brevity_pass_rate'], 1
        )
        tool_delta = round(
            overall['tool_match_rate'] - before_overall['tool_match_rate'], 1
        )
        before_banner_html = (
            '<section class="delta-banner">'
            '<strong>Порівняння «До / Після»:</strong> '
            f'PASS {before_overall["pass_rate"]}% → {overall["pass_rate"]}% ({pass_delta:+}%) · '
            f'<=2 реч. {before_overall["brevity_pass_rate"]}% → {overall["brevity_pass_rate"]}% ({brev_delta:+}%) · '
            f'Інструменти {before_overall["tool_match_rate"]}% → {overall["tool_match_rate"]}% ({tool_delta:+}%)'
            '</section>'
        )

    verdict_section_html = ''
    if agents_verdict_md.strip():
        verdict_rendered = _render_markdown_to_html(agents_verdict_md.strip())
        verdict_section_html = (
            '<section class="verdict-panel">'
            '<details class="verdict-details">'
            '<summary class="verdict-summary">'
            '<span>Вердикт комісії з 4 агентів (agents_verdict.md)</span>'
            '<span class="mini-pill pill-warn">Натисніть, щоб розгорнути / згорнути</span>'
            '</summary>'
            f'<div class="verdict-body">{verdict_rendered}</div>'
            '</details>'
            '</section>'
        )

    meta_payload = {
        'run_id': run_id,
        'mode': mode,
        'started_at': started_at,
        'overall': overall,
        'cases': [
            {
                'case_id': r.case_id,
                'pack_id': r.pack_id,
                'source_type': r.source_type,
                'persona_title': r.persona_title,
                'auto_status': r.auto_checks.get('status'),
                'sentence_count': r.sentence_count,
                'actual_answer': r.actual_answer,
            }
            for r in results
        ],
    }

    personas_count = sum(1 for r in results if r.source_type == 'persona')
    packs_count = sum(1 for r in results if r.source_type != 'persona')
    run_id_esc = html.escape(run_id)
    mode_esc = html.escape(mode)
    started_esc = html.escape(started_at)

    return f"""<!DOCTYPE html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Double Bite — Owner AI Review ({run_id_esc})</title>
<style>
:root {{
  --bg: #faf8f5;
  --surface: #ffffff;
  --surface-alt: #f4efe8;
  --border: #e5ddd2;
  --ink: #181715;
  --muted: #665f57;
  --accent: #b4693e;
  --ok-bg: #ecfdf5;
  --ok-ink: #065f46;
  --warn-bg: #fffbeb;
  --warn-ink: #92400e;
  --fail-bg: #fef2f2;
  --fail-ink: #991b1b;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  background: var(--bg);
  color: var(--ink);
  line-height: 1.5;
}}
.wrap {{ max-width: 1440px; margin: 0 auto; padding: 24px 20px 64px; }}
.topbar {{
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  padding-bottom: 18px;
  border-bottom: 1px solid var(--border);
  margin-bottom: 20px;
}}
.brand {{ font-size: 13px; letter-spacing: 0.08em; text-transform: uppercase; color: var(--accent); font-weight: 700; }}
h1 {{ margin: 4px 0 6px; font-size: 26px; font-weight: 700; }}
.sub {{ color: var(--muted); font-size: 13px; }}
.export-bar {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
.btn {{
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--ink);
  padding: 8px 14px;
  border-radius: 10px;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}}
.btn:hover {{ background: var(--surface-alt); }}
.btn-primary {{ background: var(--ink); color: #fff; border-color: var(--ink); }}
.btn-primary:hover {{ opacity: 0.9; background: var(--ink); }}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}}
.kpi {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 14px 16px;
}}
.kpi-label {{ font-size: 12px; color: var(--muted); }}
.kpi-val {{ font-size: 22px; font-weight: 700; margin-top: 4px; }}
.delta-banner {{
  background: #eef6ff;
  border: 1px solid #bfdbfe;
  color: #1e3a8a;
  border-radius: 12px;
  padding: 12px 16px;
  margin-bottom: 16px;
  font-size: 14px;
}}
.verdict-panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 14px 16px;
  margin-bottom: 18px;
}}
.verdict-details {{
  background: transparent;
  border: 0;
  padding: 0;
}}
.verdict-summary {{
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  font-size: 15px;
  font-weight: 700;
  cursor: pointer;
  list-style: none;
}}
.verdict-summary::-webkit-details-marker {{ display: none; }}
.verdict-body {{
  margin-top: 14px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
  font-size: 13.5px;
  line-height: 1.55;
}}
.md-h2 {{ margin: 18px 0 10px; font-size: 19px; font-weight: 700; color: var(--ink); }}
.md-h3 {{ margin: 16px 0 8px; font-size: 15.5px; font-weight: 700; color: var(--ink); }}
.md-h4 {{ margin: 12px 0 6px; font-size: 14px; font-weight: 700; color: var(--accent); }}
.md-p {{ margin: 6px 0 10px; }}
.md-hr {{ border: 0; border-top: 1px solid var(--border); margin: 16px 0; }}
.md-list {{ margin: 6px 0 12px; padding-left: 20px; display: flex; flex-direction: column; gap: 5px; }}
.md-code {{
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 12px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
  padding: 1px 5px;
  border-radius: 5px;
  overflow-wrap: anywhere;
}}
.md-table-wrap {{
  width: 100%;
  overflow-x: auto;
  margin: 10px 0 16px;
  border: 1px solid var(--border);
  border-radius: 12px;
}}
.md-table {{
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
  background: var(--surface);
}}
.md-table th, .md-table td {{
  padding: 9px 11px;
  text-align: left;
  vertical-align: top;
  border-bottom: 1px solid var(--border);
}}
.md-table thead th {{
  background: var(--surface-alt);
  font-weight: 700;
  color: var(--ink);
  white-space: nowrap;
}}
.md-table tbody tr:nth-child(even) td {{ background: #fcfaf7; }}
.md-table tbody tr:last-child td {{ border-bottom: 0; }}
.md-table td:last-child {{ min-width: 280px; }}
.md-badge {{
  display: inline-block;
  font-size: 11px;
  font-weight: 700;
  padding: 2px 8px;
  border-radius: 999px;
  white-space: nowrap;
}}
.md-badge-pass {{ background: var(--ok-bg); color: var(--ok-ink); }}
.md-badge-warn {{ background: var(--warn-bg); color: var(--warn-ink); }}
.md-badge-fail {{ background: var(--fail-bg); color: var(--fail-ink); }}
.md-prio {{
  display: inline-block;
  font-size: 11px;
  font-weight: 700;
  padding: 2px 7px;
  border-radius: 6px;
  margin-right: 4px;
}}
.md-prio-p0 {{ background: var(--fail-bg); color: var(--fail-ink); }}
.md-prio-p1 {{ background: var(--warn-bg); color: var(--warn-ink); }}
.md-prio-p2 {{ background: var(--surface-alt); color: var(--muted); }}
.toolbar {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 12px 14px;
  margin-bottom: 18px;
  position: sticky;
  top: 10px;
  z-index: 20;
  box-shadow: 0 4px 16px rgba(24, 23, 21, 0.06);
}}
.chip {{
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--ink);
  padding: 6px 12px;
  border-radius: 999px;
  font-size: 13px;
  cursor: pointer;
  font-weight: 500;
}}
.chip.active {{ background: var(--ink); color: #fff; border-color: var(--ink); }}
.select, .search {{
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 7px 10px;
  font-size: 13px;
  background: var(--surface);
  color: var(--ink);
}}
.search {{ min-width: 220px; flex: 1; }}
.cards-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(400px, 1fr));
  gap: 16px;
}}
.eval-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}}
.eval-card.hidden {{ display: none; }}
.card-head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }}
.card-kicker {{ font-size: 12px; color: var(--muted); overflow-wrap: anywhere; }}
.card-title {{ margin: 3px 0 0; font-size: 16px; font-weight: 700; overflow-wrap: break-word; }}
.status-badge {{
  font-size: 11px;
  font-weight: 700;
  padding: 4px 10px;
  border-radius: 999px;
  letter-spacing: 0.04em;
  flex-shrink: 0;
}}
.badge-pass {{ background: var(--ok-bg); color: var(--ok-ink); }}
.badge-warn {{ background: var(--warn-bg); color: var(--warn-ink); }}
.badge-fail {{ background: var(--fail-bg); color: var(--fail-ink); }}
.metrics-row {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.mini-pill {{ font-size: 11px; padding: 3px 8px; border-radius: 999px; font-weight: 600; }}
.pill-ok {{ background: var(--ok-bg); color: var(--ok-ink); }}
.pill-warn {{ background: var(--warn-bg); color: var(--warn-ink); }}
.pill-fail {{ background: var(--fail-bg); color: var(--fail-ink); }}
.pill-neutral {{ background: var(--surface-alt); color: var(--muted); }}
.issues-box {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.issue-chip {{
  font-size: 11px;
  background: var(--fail-bg);
  color: var(--fail-ink);
  padding: 3px 8px;
  border-radius: 6px;
  font-family: ui-monospace, Consolas, monospace;
  overflow-wrap: anywhere;
}}
.transcript {{ display: flex; flex-direction: column; gap: 8px; }}
.msg {{ border-radius: 12px; padding: 10px 12px; font-size: 13px; }}
.msg-body {{ overflow-wrap: break-word; word-break: break-word; }}
.msg-user {{ background: var(--surface-alt); border: 1px solid var(--border); }}
.msg-ai {{ background: #fdfcfb; border: 1px solid #d9cbb8; }}
.msg-head {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 11px;
  font-weight: 700;
  color: var(--muted);
  margin-bottom: 4px;
}}
.details-stack {{ display: flex; flex-direction: column; gap: 6px; }}
details {{
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 8px 10px;
  font-size: 12px;
}}
summary {{ cursor: pointer; font-weight: 600; color: var(--ink); }}
.trace-pre {{
  white-space: pre-wrap;
  margin: 8px 0 0;
  font-family: ui-monospace, Consolas, monospace;
  font-size: 11px;
  max-height: 220px;
  overflow-y: auto;
}}
.tools-box {{ margin-top: 8px; display: flex; flex-direction: column; gap: 6px; }}
.tool-row {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 8px;
  overflow-wrap: anywhere;
}}
.mono {{ font-family: ui-monospace, Consolas, monospace; }}
.small {{ font-size: 12px; }}
.muted {{ color: var(--muted); }}
.owner-controls {{
  border-top: 1px solid var(--border);
  padding-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: auto;
}}
.rating-group {{ display: flex; gap: 6px; }}
.rate-btn {{
  flex: 1;
  border: 1px solid var(--border);
  background: var(--surface);
  border-radius: 8px;
  padding: 6px 8px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}}
.rate-btn.active-ok {{ background: var(--ok-bg); color: var(--ok-ink); border-color: #6ee7b7; }}
.rate-btn.active-weak {{ background: var(--warn-bg); color: var(--warn-ink); border-color: #fcd34d; }}
.rate-btn.active-bad {{ background: var(--fail-bg); color: var(--fail-ink); border-color: #fca5a5; }}
.note-input {{
  width: 100%;
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 7px 9px;
  font-size: 12px;
  font-family: inherit;
  resize: vertical;
}}
@media (max-width: 520px) {{
  .cards-grid {{ grid-template-columns: 1fr; }}
}}
</style>
</head>
<body>
<div class="wrap">
  <header class="topbar">
    <div>
      <div class="brand">double bite™ · AI Concierge Eval</div>
      <h1>Вітрина оцінки власником</h1>
      <div class="sub">
        Run ID: <span class="mono">{run_id_esc}</span> ·
        Режим: <span class="mono">{mode_esc}</span> ·
        Дата: {started_esc}
      </div>
    </div>
    <div class="export-bar">
      <span id="rated-counter" class="mini-pill pill-neutral">Оцінено: 0/{overall["total_cases"]}</span>
      <button type="button" id="copy-md-btn" class="btn" onclick="copyFeedbackMarkdown()">Копіювати MD</button>
      <button type="button" class="btn" onclick="exportFeedbackMarkdown()">Експорт MD</button>
      <button type="button" class="btn btn-primary" onclick="exportFeedbackJson()">Експорт JSON</button>
    </div>
  </header>

  {before_banner_html}

  <section class="kpi-grid">
    <div class="kpi">
      <div class="kpi-label">Всього діалогів</div>
      <div class="kpi-val">{overall["total_cases"]}</div>
      <div class="sub">{personas_count} персон · {packs_count} FAQ кейсів</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Статуси автоперевірки</div>
      <div class="kpi-val">{overall["passed_cases"]} / {overall["warn_cases"]} / {overall["failed_cases"]}</div>
      <div class="sub">PASS / WARN / FAIL</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">&lt;= 2 речення (INV-23)</div>
      <div class="kpi-val">{overall["brevity_pass_rate"]}%</div>
      <div class="sub">Середнє: {overall["avg_sentences"]} реч.</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Очікувані інструменти</div>
      <div class="kpi-val">{overall["tool_match_rate"]}%</div>
      <div class="sub">Verifier pass: {overall["verifier_pass_rate"]}%</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Без витоку провайдера</div>
      <div class="kpi-val">{overall["provider_clean_rate"]}%</div>
      <div class="sub">Нуль згадок Gemini/GPT</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Затримка і кеш</div>
      <div class="kpi-val">{overall["avg_latency_ms"]} мс</div>
      <div class="sub">Cache hit: {overall["cache_hit_rate"]}%</div>
    </div>
  </section>

  {verdict_section_html}

  <section class="toolbar">
    <button type="button" class="chip active" data-filter-source="all"
      onclick="setSourceFilter('all', this)">Усі ({overall["total_cases"]})</button>
    <button type="button" class="chip" data-filter-source="persona"
      onclick="setSourceFilter('persona', this)">Персони ({personas_count})</button>
    <button type="button" class="chip" data-filter-source="pack"
      onclick="setSourceFilter('pack', this)">FAQ Пачки ({packs_count})</button>
    <button type="button" class="chip active" data-filter-status="all"
      onclick="setStatusFilter('all', this)">Усі статуси</button>
    <button type="button" class="chip" data-filter-status="pass"
      onclick="setStatusFilter('pass', this)">Pass ({overall["passed_cases"]})</button>
    <button type="button" class="chip" data-filter-status="warn"
      onclick="setStatusFilter('warn', this)">Warn ({overall["warn_cases"]})</button>
    <button type="button" class="chip" data-filter-status="fail"
      onclick="setStatusFilter('fail', this)">Fail ({overall["failed_cases"]})</button>
    <select id="pack-filter" class="select" onchange="applyFilters()">
      <option value="all">Усі пачки / персони</option>
      {pack_select_html}
    </select>
    <input id="search-input" class="search" type="search"
      placeholder="Пошук за текстом, case_id або персоною..." oninput="applyFilters()">
  </section>

  <main class="cards-grid" id="cards-grid">
    {cards_html}
  </main>
</div>

<script id="eval-meta" type="application/json">{_safe_json_for_script(meta_payload)}</script>
<script>
const EVAL_META = JSON.parse(document.getElementById('eval-meta').textContent);
const STORAGE_KEY = 'doublebite_owner_review_' + EVAL_META.run_id;
let sourceFilter = 'all';
let statusFilter = 'all';
let ownerFeedback = {{}};

function loadFeedback() {{
  try {{
    const saved = localStorage.getItem(STORAGE_KEY);
    if (saved) ownerFeedback = JSON.parse(saved) || {{}};
  }} catch (err) {{
    ownerFeedback = {{}};
  }}
  document.querySelectorAll('.eval-card').forEach((card) => {{
    const cid = card.dataset.caseId;
    const fb = ownerFeedback[cid];
    if (!fb) return;
    if (fb.rating) paintRating(card, fb.rating);
    if (fb.note) {{
      const ta = card.querySelector('.note-input');
      if (ta) ta.value = fb.note;
    }}
  }});
  updateCounter();
}}

function saveFeedback() {{
  try {{
    localStorage.setItem(STORAGE_KEY, JSON.stringify(ownerFeedback));
  }} catch (err) {{}}
  updateCounter();
}}

function paintRating(card, rating) {{
  card.querySelectorAll('.rate-btn').forEach((btn) => {{
    btn.classList.remove('active-ok', 'active-weak', 'active-bad');
    if (btn.dataset.rate === rating) {{
      btn.classList.add('active-' + rating);
    }}
  }});
}}

function setRating(caseId, rating) {{
  if (!ownerFeedback[caseId]) ownerFeedback[caseId] = {{ rating: '', note: '' }};
  ownerFeedback[caseId].rating = ownerFeedback[caseId].rating === rating ? '' : rating;
  const card = document.querySelector('.eval-card[data-case-id="' + caseId + '"]');
  if (card) paintRating(card, ownerFeedback[caseId].rating);
  saveFeedback();
}}

function setNote(caseId, note) {{
  if (!ownerFeedback[caseId]) ownerFeedback[caseId] = {{ rating: '', note: '' }};
  ownerFeedback[caseId].note = note;
  saveFeedback();
}}

function updateCounter() {{
  const rated = Object.values(ownerFeedback).filter((v) => v && (v.rating || (v.note && v.note.trim()))).length;
  const el = document.getElementById('rated-counter');
  if (el) el.textContent = 'Оцінено: ' + rated + '/' + EVAL_META.cases.length;
}}

function setSourceFilter(val, btn) {{
  sourceFilter = val;
  document.querySelectorAll('[data-filter-source]').forEach((b) => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}}

function setStatusFilter(val, btn) {{
  statusFilter = val;
  document.querySelectorAll('[data-filter-status]').forEach((b) => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}}

function applyFilters() {{
  const packVal = document.getElementById('pack-filter').value;
  const query = (document.getElementById('search-input').value || '').trim().toLowerCase();
  document.querySelectorAll('.eval-card').forEach((card) => {{
    const okSource = sourceFilter === 'all' || card.dataset.source === sourceFilter;
    const okStatus = statusFilter === 'all' || card.dataset.status === statusFilter;
    const okPack = packVal === 'all' || card.dataset.pack === packVal;
    const okQuery = !query || (card.dataset.search || '').includes(query);
    card.classList.toggle('hidden', !(okSource && okStatus && okPack && okQuery));
  }});
}}

function buildExportObject() {{
  return {{
    run_id: EVAL_META.run_id,
    exported_at: new Date().toISOString(),
    items: EVAL_META.cases.map((c) => {{
      const fb = ownerFeedback[c.case_id] || {{ rating: '', note: '' }};
      return {{
        case_id: c.case_id,
        pack_id: c.pack_id,
        source_type: c.source_type,
        persona_title: c.persona_title,
        auto_status: c.auto_status,
        owner_rating: fb.rating || '',
        owner_note: (fb.note || '').trim()
      }};
    }}).filter((row) => row.owner_rating || row.owner_note)
  }};
}}

function buildExportMarkdown() {{
  const payload = buildExportObject();
  const lines = [
    '# Оценка владельца (' + payload.run_id + ')',
    '',
    'Экспортировано: ' + payload.exported_at,
    ''
  ];
  if (!payload.items.length) {{
    lines.push('Нет отмеченных карточек.');
  }} else {{
    payload.items.forEach((item) => {{
      const badge = item.owner_rating === 'ok'
        ? '👍 OK'
        : (item.owner_rating === 'weak'
          ? '⚠️ Слабо'
          : (item.owner_rating === 'bad' ? '👎 Плохо' : '—'));
      const label = item.persona_title || item.pack_id;
      const note = item.owner_note || 'без заметки';
      lines.push('- **[' + badge + ']** `' + item.case_id + '` (' + label + '): ' + note);
    }});
  }}
  return lines.join('\\n') + '\\n';
}}

function downloadText(filename, text, mime) {{
  const blob = new Blob([text], {{ type: mime }});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}}

function exportFeedbackJson() {{
  const payload = buildExportObject();
  downloadText('owner_feedback_' + EVAL_META.run_id + '.json', JSON.stringify(payload, null, 2), 'application/json');
}}

function exportFeedbackMarkdown() {{
  downloadText('owner_feedback_' + EVAL_META.run_id + '.md', buildExportMarkdown(), 'text/markdown');
}}

function copyFeedbackMarkdown() {{
  const md = buildExportMarkdown();
  const btn = document.getElementById('copy-md-btn');
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(md).then(() => {{
      if (!btn) return;
      const orig = btn.textContent;
      btn.textContent = 'Скопійовано ✓';
      setTimeout(() => {{ btn.textContent = orig; }}, 1800);
    }});
  }}
}}

loadFeedback();
</script>
</body>
</html>
"""
