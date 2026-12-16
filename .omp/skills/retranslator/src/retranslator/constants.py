# Encoding plausibility scoring (provisional calibration).
ENCODING_TIE_MARGIN = 1.0
ENCODING_PLAUSIBILITY_CJK_WEIGHT = 8.0
ENCODING_PLAUSIBILITY_RUSSIAN_WEIGHT = 2.0
ENCODING_PLAUSIBILITY_LEXICAL_WEIGHT = 20.0
ENCODING_PLAUSIBILITY_PAIR_WEIGHT = 6.0
ENCODING_PLAUSIBILITY_HEADING_WEIGHT = 12.0
ENCODING_PLAUSIBILITY_FREQUENCY_CORRELATION_WEIGHT = 6.0
ENCODING_PLAUSIBILITY_WORD_SHAPE_WEIGHT = 6.0
ENCODING_PLAUSIBILITY_RARE_LETTER_PENALTY = 6.0
ENCODING_PLAUSIBILITY_BOX_DRAWING_PENALTY = 0.6
ENCODING_PLAUSIBILITY_NON_RUSSIAN_CYRILLIC_PENALTY = 1.5
ENCODING_PLAUSIBILITY_CONTROL_PENALTY = 2.0
ENCODING_PLAUSIBILITY_WORD_VALID_SCORE = 1.0
ENCODING_PLAUSIBILITY_WORD_UPPERCASE_SCORE = 0.5
ENCODING_PLAUSIBILITY_WORD_MIXED_CASE_SCORE = -1.0
ENCODING_PLAUSIBILITY_WORD_VOWELLESS_SCORE = -1.0
ENCODING_PLAUSIBILITY_MIN_LETTERS_FOR_FREQUENCY = 2
ENCODING_PLAUSIBILITY_MIN_WORD_LENGTH_FOR_VOWEL = 3

# Relative Russian letter frequencies used to rank single-byte Cyrillic decodes
# (provisional calibration).
RUSSIAN_LETTER_FREQUENCIES = {
    "а": 0.0801,
    "б": 0.0159,
    "в": 0.0454,
    "г": 0.0170,
    "д": 0.0298,
    "е": 0.0845,
    "ё": 0.0004,
    "ж": 0.0094,
    "з": 0.0165,
    "и": 0.0735,
    "й": 0.0121,
    "к": 0.0349,
    "л": 0.0440,
    "м": 0.0321,
    "н": 0.0670,
    "о": 0.1097,
    "п": 0.0281,
    "р": 0.0473,
    "с": 0.0547,
    "т": 0.0626,
    "у": 0.0262,
    "ф": 0.0026,
    "х": 0.0097,
    "ц": 0.0048,
    "ч": 0.0144,
    "ш": 0.0073,
    "щ": 0.0036,
    "ъ": 0.0004,
    "ы": 0.0190,
    "ь": 0.0174,
    "э": 0.0032,
    "ю": 0.0064,
    "я": 0.0201,
}

# Role working token budgets (provisional calibration).
DEFAULT_INPUT_BUDGET_TOKENS = 16_000
DEFAULT_OUTPUT_BUDGET_TOKENS = 16_000
EDITOR_INPUT_BUDGET_TOKENS = 24_000
EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS = 5
CHEAP_MODEL_INPUT_BUDGET_TOKENS = 32_000
REPAIR_MODEL_INPUT_BUDGET_TOKENS = 8_000

# Reserved context lane targets (provisional calibration).
LANE_GLOSSARY_MAX_TOKENS = 2_000
LANE_PREVIOUS_ENDING_MAX_TOKENS = 2_000
LANE_DIALOGUE_MAX_TOKENS = 1_000
LANE_SUMMARY_L0_MAX_TOKENS = 1_500
LANE_SUMMARY_L0_MAX_CHAPTERS = 6
DRAFT_PRECEDING_PARAGRAPHS = 5

# Offline script weights for token and CJK-equivalent unit estimation
# (provisional calibration).
CJK_SOURCE_UNIT_WEIGHT = 1.0
CYRILLIC_SOURCE_UNIT_WEIGHT = 0.5
LATIN_SOURCE_UNIT_WEIGHT = 0.25
CJK_TOKEN_WEIGHT = 1.0
CYRILLIC_TOKEN_WEIGHT = 0.5
LATIN_TOKEN_WEIGHT = 0.25
PROMPT_FRAMING_OVERHEAD_TOKENS = 500

# Sectioning and output headroom (provisional calibration).
DEFAULT_SECTION_TARGET_UNITS = 600
OUTPUT_SAFETY_FACTOR = 0.75
SCENE_BREAK_SNAP_PARAGRAPHS = 2
CALIBRATION_WINDOW_SAMPLES = 20
CALIBRATION_MIN_SAMPLES = 3

# Advisory diagnostics and Targeted repair bounds (provisional calibration).
CHAR_RATIO_WARN_LOW = 0.65
CHAR_RATIO_WARN_HIGH = 1.50
CHAR_RATIO_WINDOW_CHAPTERS = 20
CHAR_RATIO_MIN_CHAPTERS = 3
REPAIR_CONTEXT_PARAGRAPHS = 2
MAX_REPAIR_CALLS_PER_CHAPTER = 3

# Attempt limits include the initial call (provisional calibration).
MAX_TRANSIENT_ATTEMPTS = 5
MAX_STRUCTURAL_ATTEMPTS = 3
MAX_SCHEMA_ATTEMPTS = 3
WORKER_MAX_TIME_ARG = "10m"
WORKER_SUBPROCESS_TIMEOUT_SECONDS = 660

# Front-matter preamble detection bounds (provisional calibration).
FRONT_MATTER_MAX_LINE_LENGTH = 120
FRONT_MATTER_TITLE_MAX_LENGTH = 80

# Durability and retention (structural/design choices).
SQLITE_BUSY_TIMEOUT_MS = 5_000
BACKUP_INTERVAL_CHAPTERS = 50
BACKUP_RETENTION_COUNT = 3
MAX_FAILED_WORKER_LOGS = 20
PAUSE_POLL_INTERVAL_SECONDS = 5

SECTION_KINDS = ("chapter", "prologue", "epilogue", "extra", "logical_section")
ENTITY_TYPES = (
    "character",
    "place",
    "organization",
    "title",
    "ability",
    "item",
    "concept",
    "other",
)
RUN_STATES = ("idle", "running", "paused", "halted", "waiting_quota")
SAMPLE_STATUSES = ("none", "pending", "approved")
CHAPTER_ORIGINS = ("seed", "generated")
TRANSLATION_STATUSES = ("pending", "translated", "seeded")
PROOFREAD_STATUSES = ("pending", "completed", "exempt")
GLOSSARY_ORIGINS = ("auto", "seed")
DIALOGUE_REGISTERS = ("ty", "vy", "plural", "mixed", "unknown")
CONFLICT_STATUSES = ("open", "resolved")
REVIEW_SEVERITIES = ("blocking", "advisory")
REVIEW_STAGES = (
    "structural",
    "alignment",
    "continuity",
    "surface",
    "repair_escalated",
    "diagnostic",
)
REVIEW_STATUSES = ("open", "resolved")
CALIBRATION_ROLES = ("draft", "edit")
