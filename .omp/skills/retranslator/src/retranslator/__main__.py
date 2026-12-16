import argparse
import json
import sys
from collections.abc import Sequence

from retranslator.constants import (
    DEFAULT_INPUT_BUDGET_TOKENS,
    DEFAULT_OUTPUT_BUDGET_TOKENS,
)
from retranslator.export import export_book, get_status
from retranslator.prepare import prepare_book
from retranslator.runner import run_translation
from retranslator.sectioning import parse_token_budget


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

    prepare.add_argument("--no-review", action="store_true")

    translate = subparsers.add_parser("translate", help="Translate pending book chapters.")
    translate.add_argument("book", help="Path to the source book TXT.")
    translate.add_argument("--translation-model", default=None)
    translate.add_argument("--cheap-model", default=None)
    translate.add_argument("--to", default=None, metavar="LANG")
    translate.add_argument("--no-review", action="store_true", default=None)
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
            summary = prepare_book(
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

            )
            print(summary.format_summary())
            return 0
        if args.command == "translate":
            summary = run_translation(
                args.book, translation_model=args.translation_model,
                cheap_model=args.cheap_model, target_lang=args.to,
                no_review=args.no_review,
                input_budget=(
                    parse_token_budget(args.input) if args.input is not None else None
                ),
                output_budget=(
                    parse_token_budget(args.output) if args.output is not None else None
                ),
            )
            print(summary.format_summary())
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
            print(
                f"Exported {result.chapter_count} chapters to {result.txt_path}"
            )
            print(
                f"Wrote {result.glossary_entry_count} glossary entries "
                f"to {result.glossary_path}"
            )
            return 0
        parser.error(f"Unknown command: {args.command}")
    # CLI boundary converts any command failure into a clear non-zero exit.
    except Exception as exc:  # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
