# Encoding plausibility margin (provisional calibration).
ENCODING_TIE_MARGIN = 1.0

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

# Durability and retention (structural/design choices).
SQLITE_BUSY_TIMEOUT_MS = 5_000
BACKUP_INTERVAL_CHAPTERS = 50
BACKUP_RETENTION_COUNT = 3
MAX_FAILED_WORKER_LOGS = 20
PAUSE_POLL_INTERVAL_SECONDS = 5

SECTION_KINDS = ("chapter", "prologue", "epilogue", "extra", "logical_section")
ENTITY_TYPES = (
    "character", "place", "organization", "title", "ability", "item", "concept", "other",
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
    "structural", "alignment", "continuity", "surface", "repair_escalated", "diagnostic",
)
REVIEW_STATUSES = ("open", "resolved")
CALIBRATION_ROLES = ("draft", "edit")
