from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from support.eval.evaluator import EvalCaseResult, summarize_eval_results
from support.eval.owner_report import (
    load_results_jsonl,
    render_owner_markdown_report,
    render_owner_review_html,
    write_results_jsonl,
)
from support.eval.runner import run_eval_suite


def _parse_csv_arg(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(',') if part.strip()]


class Command(BaseCommand):
    help = 'Run batch FAQ packs and 15-persona AI concierge evaluation (--mock or --live).'

    def add_arguments(self, parser) -> None:
        mode_group = parser.add_mutually_exclusive_group()
        mode_group.add_argument(
            '--live',
            action='store_true',
            help='Execute against real Gemini API configured in .env.',
        )
        mode_group.add_argument(
            '--mock',
            action='store_true',
            help='Execute offline using deterministic EvalMockGeminiClient.',
        )
        parser.add_argument(
            '--mode',
            choices=('all', 'packs', 'personas'),
            default='all',
            help='Evaluation scope: all, packs, or personas.',
        )
        parser.add_argument(
            '--packs',
            type=str,
            default='',
            help='Comma-separated list of pack_id values to run.',
        )
        parser.add_argument(
            '--personas',
            type=str,
            default='',
            help='Comma-separated list of persona_id values to run.',
        )
        parser.add_argument(
            '--delay-ms',
            type=int,
            default=600,
            help='Delay in milliseconds between live API calls.',
        )
        parser.add_argument(
            '--max-per-pack',
            type=int,
            default=None,
            help='Optional maximum number of cases per FAQ pack.',
        )
        parser.add_argument(
            '--output-dir',
            type=str,
            default='',
            help='Directory for results.jsonl, report_for_owner.md, and owner_review.html.',
        )
        parser.add_argument(
            '--before-results',
            type=str,
            default='',
            help='Optional path to a previous results.jsonl for before/after comparison.',
        )
        parser.add_argument(
            '--html-filename',
            type=str,
            default='owner_review.html',
            help='Output HTML filename inside output-dir (default: owner_review.html).',
        )

    def handle(self, *args, **options) -> None:
        live = bool(options['live'])
        mock = bool(options['mock'])
        if not live and not mock:
            mock = True

        mode = str(options['mode'])
        packs_filter = _parse_csv_arg(options.get('packs'))
        personas_filter = _parse_csv_arg(options.get('personas'))
        delay_ms = max(0, int(options.get('delay_ms') or 0))
        max_per_pack = options.get('max_per_pack')
        if max_per_pack is not None and int(max_per_pack) < 1:
            raise CommandError('--max-per-pack must be >= 1')

        started_dt = timezone.localtime(timezone.now())
        run_id = f'{started_dt.strftime("%Y%m%d_%H%M%S")}_{mode}_{"live" if live else "mock"}'
        started_str = started_dt.strftime('%Y-%m-%d %H:%M:%S %Z')

        raw_out = str(options.get('output_dir') or '').strip()
        if raw_out:
            out_dir = Path(raw_out).resolve()
        else:
            repo_root = Path(settings.BASE_DIR).resolve().parent
            out_dir = repo_root / 'logs' / 'ai_eval' / run_id
        out_dir.mkdir(parents=True, exist_ok=True)

        before_results: list[EvalCaseResult] | None = None
        raw_before = str(options.get('before_results') or '').strip()
        if raw_before:
            before_path = Path(raw_before).resolve()
            if not before_path.is_file():
                raise CommandError(f'--before-results file not found: {before_path}')
            before_results = load_results_jsonl(before_path)

        def on_progress(res: EvalCaseResult, idx: int, total: int) -> None:
            status = str(res.auto_checks.get('status') or 'fail').upper()
            self.stdout.write(
                f'[{idx}/{total}] [{status}] {res.case_id} '
                f'({res.sentence_count} sent, {len(res.tools_invoked)} tools, {res.latency_ms}ms)'
            )

        try:
            results = run_eval_suite(
                mode=mode,
                live=live,
                packs_filter=packs_filter or None,
                personas_filter=personas_filter or None,
                delay_ms=delay_ms if live else 0,
                max_per_pack=max_per_pack,
                progress_callback=on_progress,
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        if not results:
            raise CommandError('No evaluation cases or personas matched the provided filters.')

        summaries, overall = summarize_eval_results(results)

        results_path = out_dir / 'results.jsonl'
        report_md_path = out_dir / 'report_for_owner.md'
        html_filename = str(options.get('html_filename') or 'owner_review.html').strip()
        if before_results and html_filename == 'owner_review.html':
            html_filename = 'owner_review_after.html'
        review_html_path = out_dir / html_filename

        write_results_jsonl(results_path, results)
        report_md = render_owner_markdown_report(
            results,
            summaries,
            overall,
            run_id=run_id,
            mode=f'{mode} ({"live" if live else "mock"})',
            started_at=started_str,
            before_results=before_results,
        )
        report_md_path.write_text(report_md, encoding='utf-8')

        verdict_candidate = out_dir / 'agents_verdict.md'
        verdict_md = (
            verdict_candidate.read_text(encoding='utf-8')
            if verdict_candidate.is_file()
            else ''
        )
        review_html = render_owner_review_html(
            results,
            summaries,
            overall,
            run_id=run_id,
            mode=f'{mode} ({"live" if live else "mock"})',
            started_at=started_str,
            agents_verdict_md=verdict_md,
            before_results=before_results,
        )
        review_html_path.write_text(review_html, encoding='utf-8')

        self.stdout.write(
            self.style.SUCCESS(
                f'Eval finished ({run_id}): total={overall["total_cases"]}, '
                f'pass={overall["passed_cases"]}, warn={overall["warn_cases"]}, '
                f'fail={overall["failed_cases"]}, brevity={overall["brevity_pass_rate"]}%, '
                f'tools={overall["tool_match_rate"]}%.'
            )
        )
        self.stdout.write(f'Artifacts saved to: {out_dir}')
