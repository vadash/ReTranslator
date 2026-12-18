# ReTranslator

ReTranslator translates long-form books chapter by chapter with `omp` model workers while keeping the whole translation in a resumable local workspace. It handles sectioning, per-chapter drafting, independent Proofreading, continuity checks, Targeted repair, glossary/memory extraction, and readable export without dumping a whole novel into one prompt

The main package lives in `.omp/skills/retranslator/`

## Install

Requires 1) Python 3.12+, 2) uv and 3) an authenticated `omp` CLI

```bash
cd .omp/skills/retranslator
uv sync
uv run python -m retranslator --help
```

## Example run

After creating the book workspace once with `prepare` (same `--to` and model flags):

```bash
uv run python -m retranslator translate tmp/book.txt \
  --to ru \
  --translation-model opencode-go/deepseek-v4.1-flash:high \
  --editor-model opencode-go/muse-ember-1.1:max \
  --cheap-model opencode-go/muse-ember-1.1:max \
  --auto
```

The runner creates `<book>.retranslator/book.db`, stage logs, and the readable export `<book>.<lang>.txt`. Use `status`, `pause`, and `export` for inspection and control; see `.omp/skills/retranslator/SKILL.md` for the full workflow

## Model comparison: 3 blind runs

Tested on the same 3-chapter Chinese excerpt with external blind evaluation of accuracy, Russian quality, and consistency (scores out of 10):

| Run | Draft model | Proofreading model | Accuracy | Russian | Consistency | Overall |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| A — highest quality | DeepSeek v4.1 Flash `:high` | Muse Ember `:max` | 9.0 | 9.0 | 9.0 | **9.0** |
| C — free translation + proofreading | Qwen4-35B `:high` | Qwen4-35B `:high` | 7.5 | 6.5 | 6.5 | **7.0** |

Findings:
- **DeepSeek + Muse Ember max** is the clear quality winner and the safest production choice
- **Qwen + Qwen** (free translation + proofreading) fixes those proofreading regressions and beats the Muse-low variant, but still trails DeepSeek: it introduces its own naming inconsistency and a few literal/grammar errors
