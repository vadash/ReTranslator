import argparse
import json
import sys
from collections.abc import Sequence

from retranslator import sample
from retranslator.constants import (
    DEFAULT_INPUT_BUDGET_TOKENS,
    DEFAULT_OUTPUT_BUDGET_TOKENS,
    EDITOR_INPUT_BUDGET_TOKENS,
)
from retranslator.export import export_book, get_status
from retranslator.lifecycle import RunnerLockError
from retranslator.prepare import prepare_book
from retranslator.runner import pause_book, run_translation
from retranslator.sectioning import parse_token_budget
from retranslator.seed import seed_chapters, seed_glossary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="retranslator",
        description="Prepare, inspect, and export ReTranslator book workspaces.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare = subparsers.add_parser(
        "prepare", help="Prepare a source book into a per-book SQLite workspace."
    )
    prepare.add_argument("book", help="Path to the source book TXT.")
    prepare.add_argument(
        "--encoding",
        default=None,
        help="Manual source text encoding override.",
    )
    prepare.add_argument(
        "--to",
        default="ru",
        metavar="LANG",
        help="Target language code (default: ru).",
    )
    prepare.add_argument(
        "--auto",
        action="store_true",
        help="Retain ambiguous passages instead of requiring manual review.",
    )
    prepare.add_argument(
        "--translation-model",
        default=None,
        help="Primary drafting model selector.",
    )
    prepare.add_argument(
        "--editor-model",
        default=None,
        help="Proofreading and Targeted repair model selector.",
    )
    prepare.add_argument(
        "--cheap-model",
        default=None,
        help="Utility call model selector.",
    )
    prepare.add_argument("--title", default=None, help="Book title.")
    prepare.add_argument("--author", default=None, help="Book author.")
    prepare.add_argument(
        "--source-lang",
        default=None,
        help="Source language code.",
    )
    prepare.add_argument(
        "--input",
        default=None,
        metavar="TOKENS",
        help=f"Input token budget (default: {DEFAULT_INPUT_BUDGET_TOKENS}).",
    )
    prepare.add_argument(
        "--output",
        default=None,
        metavar="TOKENS",
        help=f"Output token budget (default: {DEFAULT_OUTPUT_BUDGET_TOKENS}).",
    )
    prepare.add_argument(
        "--editor-input",
        default=None,
        metavar="TOKENS",
        help=f"Editor input token budget (default: {EDITOR_INPUT_BUDGET_TOKENS}).",
    )
    prepare_review = prepare.add_mutually_exclusive_group()
    prepare_review.add_argument("--review", dest="no_review", action="store_false")
    prepare_review.add_argument("--no-review", dest="no_review", action="store_true")
    prepare.set_defaults(no_review=False)

    translate = subparsers.add_parser("translate", help="Translate pending book chapters.")
    translate.add_argument("book", help="Path to the source book TXT.")
    translate.add_argument("--translation-model", default=None)
    translate.add_argument("--editor-model", default=None)
    translate.add_argument("--cheap-model", default=None)
    translate.add_argument("--to", default=None, metavar="LANG")
    translate_review = translate.add_mutually_exclusive_group()
    translate_review.add_argument("--review", dest="no_review", action="store_false")
    translate_review.add_argument("--no-review", dest="no_review", action="store_true")
    translate.set_defaults(no_review=None)
    translate.add_argument(
        "--input",
        default=None,
        metavar="TOKENS",
        help="Input token budget override for this book.",
    )
    translate.add_argument(
        "--output",
        default=None,
        metavar="TOKENS",
        help="Output token budget override for this book.",
    )
    translate.add_argument(
        "--editor-input",
        default=None,
        metavar="TOKENS",
        help="Editor input token budget override for this book.",
    )
    translate.add_argument(
        "--chapters",
        default=None,
        metavar="RANGE",
        help="Chapter or inclusive chapter range to translate (for example 5 or 101-150).",
    )
    translate.add_argument(
        "--regenerate",
        action="store_true",
        help="Re-translate selected generated chapters (requires --chapters).",
    )
    translate.add_argument(
        "--seed",
        default=None,
        metavar="FILE",
        help="Import existing translated chapters verbatim and bootstrap story memory.",
    )
    translate.add_argument(
        "--seed-glossary",
        default=None,
        metavar="FILE",
        help="Import a validated UTF-8 glossary TSV into the seed glossary layer.",
    )
    translate.add_argument(
        "--auto",
        action="store_true",
        help=(
            "Bypass Sample approval and run unattended; ambiguous seed alignment "
            "still pauses."
        ),
    )

    sample_parser = subparsers.add_parser(
        "sample", help="Show, reject, or approve the disposable translation sample."
    )
    sample_actions = sample_parser.add_subparsers(dest="sample_action", required=True)
    sample_approve = sample_actions.add_parser(
        "approve", help="Approve the sample and allow production translation."
    )
    sample_approve.add_argument("book", help="Path to the source book TXT.")
    sample_reject = sample_actions.add_parser(
        "reject", help="Regenerate the saved sample chapters with current preferences."
    )
    sample_reject.add_argument("book", help="Path to the source book TXT.")
    sample_reject.add_argument("--translation-model", default=None)
    sample_reject.add_argument("--editor-model", default=None)
    sample_reject.add_argument("--cheap-model", default=None)
    sample_reject.add_argument("--to", default=None, metavar="LANG")
    sample_reject_review = sample_reject.add_mutually_exclusive_group()
    sample_reject_review.add_argument(
        "--review", dest="no_review", action="store_false"
    )
    sample_reject_review.add_argument(
        "--no-review", dest="no_review", action="store_true"
    )
    sample_reject.set_defaults(no_review=None)
    sample_reject.add_argument(
        "--input",
        default=None,
        metavar="TOKENS",
        help="Input token budget override for this book.",
    )
    sample_reject.add_argument(
        "--output",
        default=None,
        metavar="TOKENS",
        help="Output token budget override for this book.",
    )
    sample_reject.add_argument(
        "--editor-input",
        default=None,
        metavar="TOKENS",
        help="Editor input token budget override for this book.",
    )
    sample_show = sample_actions.add_parser(
        "show", help="Show the pending sample bundle and evaluation prompt."
    )
    sample_show.add_argument("book", help="Path to the source book TXT.")

    pause = subparsers.add_parser(
        "pause",
        help="Request a running runner to pause, or mark an idle book paused.",
    )
    pause.add_argument("book", help="Path to the source book TXT.")

    status = subparsers.add_parser(
        "status", help="Read workspace status directly without modifying book.db."
    )
    status.add_argument("book", help="Path to the source book TXT.")
    status.add_argument(
        "--json",
        action="store_true",
        help="Emit status as JSON.",
    )

    export = subparsers.add_parser(
        "export",
        help="Atomically publish the readable translation and glossary.",
    )
    export.add_argument("book", help="Path to the source book TXT.")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            prepare_summary = prepare_book(
                args.book,
                target_lang=args.to,
                manual_encoding=args.encoding,
                auto=args.auto,
                title=args.title,
                author=args.author,
                source_lang=args.source_lang,
                translation_model=args.translation_model,
                editor_model=args.editor_model,
                cheap_model=args.cheap_model,
                no_review=args.no_review,
                input_budget=(
                    parse_token_budget(args.input)
                    if args.input is not None
                    else DEFAULT_INPUT_BUDGET_TOKENS
                ),
                output_budget=(
                    parse_token_budget(args.output)
                    if args.output is not None
                    else DEFAULT_OUTPUT_BUDGET_TOKENS
                ),
                editor_input_budget=(
                    parse_token_budget(args.editor_input)
                    if args.editor_input is not None
                    else EDITOR_INPUT_BUDGET_TOKENS
                ),
            )
            print(prepare_summary.format_summary())
            return 0
        if args.command == "translate":
            if args.regenerate:
                if args.seed is not None or args.seed_glossary is not None:
                    raise ValueError(
                        "--regenerate cannot be combined with --seed or --seed-glossary"
                    )
                if args.chapters is None:
                    raise ValueError("--regenerate requires --chapters <range>")
            if args.seed_glossary is not None or args.seed is not None:
                if args.seed_glossary is not None:
                    glossary_result = seed_glossary(args.book, args.seed_glossary)
                    print(glossary_result.format_summary())
                if args.seed is not None:
                    seed_result = seed_chapters(
                        args.book,
                        args.seed,
                        cheap_model=args.cheap_model,
                        auto=args.auto,
                        target_lang=args.to,
                    )
                    print(seed_result.format_summary())
                return 0
            run_summary = run_translation(
                args.book,
                translation_model=args.translation_model,
                editor_model=args.editor_model,
                cheap_model=args.cheap_model,
                target_lang=args.to,
                no_review=args.no_review,
                input_budget=(parse_token_budget(args.input) if args.input is not None else None),
                output_budget=(
                    parse_token_budget(args.output) if args.output is not None else None
                ),
                editor_input_budget=(
                    parse_token_budget(args.editor_input) if args.editor_input is not None else None
                ),
                chapters_range=args.chapters,
                regenerate=args.regenerate,
                auto=args.auto,
            )
            print(run_summary.format_summary())
            return 0
        if args.command == "sample":
            if args.sample_action == "approve":
                approval_result = sample.approve_sample(args.book)
                print(approval_result.format_summary())
                return 0
            if args.sample_action == "reject":
                presentation = sample.reject_sample(
                    args.book,
                    translation_model=args.translation_model,
                    editor_model=args.editor_model,
                    cheap_model=args.cheap_model,
                    target_lang=args.to,
                    no_review=args.no_review,
                    input_budget=(
                        parse_token_budget(args.input) if args.input is not None else None
                    ),
                    output_budget=(
                        parse_token_budget(args.output) if args.output is not None else None
                    ),
                    editor_input_budget=(
                        parse_token_budget(args.editor_input)
                        if args.editor_input is not None
                        else None
                    ),
                )
                print(presentation.format_presentation())
                return 0
            if args.sample_action == "show":
                presentation = sample.show_sample(args.book)
                print(presentation.format_presentation())
                return 0
            parser.error(f"Unknown sample action: {args.sample_action}")
        if args.command == "pause":
            pause_result = pause_book(args.book)
            if pause_result.mode == "sentinel":
                active = pause_result.active_status
                if active is not None:
                    print(
                        f"Pause requested for active runner pid={active.pid} "
                        f"stage={active.stage} chapter={active.chapter_num}"
                    )
                else:
                    print("Pause requested for active runner (status unavailable).")
                if pause_result.pause_request_path is not None:
                    print(f"Pause request: {pause_result.pause_request_path}")
            else:
                print(f"Runner paused (run_state={pause_result.run_state}).")
            return 0
        if args.command == "status":
            status = get_status(args.book)
            if args.json:
                print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
            else:
                print(status.format_status())
            return 0
        if args.command == "export":
            result = export_book(args.book)
            print(f"Exported {result.chapter_count} chapters to {result.txt_path}")
            print(f"Wrote {result.glossary_entry_count} glossary entries to {result.glossary_path}")
            return 0
        parser.error(f"Unknown command: {args.command}")
    except RunnerLockError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    # CLI boundary converts any command failure into a clear non-zero exit.
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
