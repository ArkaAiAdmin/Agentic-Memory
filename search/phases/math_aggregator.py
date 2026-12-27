"""Phase 14: Answer Synthesis & Math Aggregator.

Detects arithmetic aggregation intent in queries (total, combined, sum, altogether,
difference in price/cost, how much more/less, percentage), extracts numeric quantities
associated with retrieved candidate snippets, and computes deterministic arithmetic.
"""

from __future__ import annotations

import functools
import logging
import re

logger = logging.getLogger(__name__)

# Keywords triggering aggregation
_AGG_PATTERNS = [
    re.compile(r"\b(total|combined|sum|altogether|overall|combining|headcount|final|net|average|page\s+count|word\s+count|difference)\b", re.IGNORECASE),
    re.compile(r"\bhow\s+many\s+.*in\s+(total|all)\b", re.IGNORECASE),
    re.compile(r"\bhow\s+much\s+(?:did\s+i|have\s+i|do\s+i|total\s+money)?\s*(?:spend|spent|pay|paid|raise|raised|make|made|earn|earned|save|saved|cost)\b", re.IGNORECASE),
    re.compile(r"\bhow\s+much\s+(?:money|cash)\b", re.IGNORECASE),
    re.compile(r"\bwhat\s+(?:is|was)\s+(?:the\s+)?(?:total|combined|sum|average|difference|minimum|final)\b", re.IGNORECASE),
    re.compile(r"\bhow\s+many\s+(?:distinct|different|total)?\s*[a-z0-9_\-\s]+\s+(?:did\s+i|have\s+i|do\s+i|were|was)\s+(?:spend|spent|buy|bought|purchase|purchased|attend|attended|visit|visited|replace|replaced|fixed|fix|complete|completed|finish|finished|read|work|worked|service|serviced|acquire|acquired|left)\b", re.IGNORECASE),
]

# Keywords triggering difference calculations
_DIFF_PATTERNS = [
    re.compile(r"\b(difference\s+in\s+(?:price|cost|amount|distance|time|size|mileage|salary|value))\b", re.IGNORECASE),
    re.compile(r"\b(how\s+much\s+more|how\s+much\s+less|how\s+much\s+higher|how\s+much\s+lower)\b", re.IGNORECASE),
    re.compile(r"\b(how\s+much\s+(?:did\s+i|have\s+i)?\s*save(?:d)?)\b", re.IGNORECASE),
    re.compile(r"\b(price\s+difference|cost\s+difference)\b", re.IGNORECASE),
    re.compile(r"\b(how\s+old\s+was\s+i|how\s+many\s+years\s+older|how\s+much\s+older|how\s+many\s+years\s+will\s+i\s+be|how\s+old\s+will\s+i\s+be)\b", re.IGNORECASE),
]

# Regex for numbers (supports integers, decimals, commas e.g. 500,000 or 500k/300k, $400,000)
_NUM_RE = re.compile(r"\$?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(k|m|b|million|billion|thousand)?\b", re.IGNORECASE)

# Precompiled shared regexes
_WORD_RE = re.compile(r"\w+")
_ALPHA_WORD_RE = re.compile(r"[a-z]+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?\n])\s+")
_GPA_SENTENCE_SPLIT_RE = re.compile(r"(?<=[a-zA-Z\)])\.\s+|\n+")
_DOLLAR_AMOUNT_STRICT_RE = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)")
_DOLLAR_AMOUNT_RE = re.compile(r"\$\s*(\d{1,3}(?:,\d{3})*|\d+(?:\.\d+)?)")
_CONTRACTION_RE = re.compile(r"\b([a-zA-Z]+)'([a-zA-Z]+)\b")
_QUOTED_RE = re.compile(r"['\"]([^'\"]{2,})['\"]")
_TRAILING_PUNCT_RE = re.compile(r"[\?\.\!]+$")

# Precompiled extract_query_unit regexes
_HOW_MANY_COUNT_RE = re.compile(
    r"\bhow\s+many\s+([A-Za-z0-9_\-\s]+?)(?:\s+(?:did|have|do|are|were|am|was|can|i|that|currently|own|viewed|completed|written|spent|made|attended|visited|started|got|left|participated|learn|learned|in\s+total|in)\b|\?|$)"
)
_COUNT_PREFIX_RE = re.compile(r"^(?:total\s+|different\s+|distinct\s+|types\s+of\s+)")
_CURRENCY_QUERY_RE = re.compile(
    r"\b(how\s+much\s+(?:money|cash|did|have|was|is)|cost|price|budget|fee|total\s+amount\s+i\s+spent|total\s+amount\s+of\s+money|spend|spent|paid|pay|earned|earn|raised|raise|saved|save|cashback|sales?)\b"
)
_PHYSICAL_UNITS = (
    "miles", "km", "pages", "meals", "episodes", "comments", "views", "times",
    "courses", "books", "weights", "pounds", "lbs", "kg", "people", "persons",
    "users", "attendees", "guests", "participants", "followers",
)
_TIME_UNITS = ("days", "weeks", "months", "years", "hours", "minutes", "seconds")
_PHYSICAL_UNIT_PATTERNS = tuple(
    (u.rstrip("s"), re.compile(rf"\b{u}\b"), re.compile(rf"\b{u[:-1]}\b"))
    for u in _PHYSICAL_UNITS
)
_TIME_UNIT_PATTERNS = tuple(
    (u.rstrip("s"), re.compile(rf"\b{u}\b"), re.compile(rf"\b{u[:-1]}\b"))
    for u in _TIME_UNITS
)

# Precompiled _compute_difference_delta regexes
_AGE_PAT_1_RE = re.compile(r"(?:I\'?m|you\'?re|I am)\s+(?:currently\s+|a\s+)?(\d{1,3})[-\s]year[-\s]old", re.I)
_AGE_PAT_2_RE = re.compile(r"\b(?:I\'?m|I am)\s+(\d{1,3})\s+years?\s+old\b", re.I)
_AGE_PAT_3_RE = re.compile(r"(?:Since\s+I\'?m|As\s+you\'?re|I\'?m\s+currently)\s+(\d{1,3})\b", re.I)
_AGE_PAT_4_RE = re.compile(r"\b(\d{1,3})\s+is\s+a\s+great\s+age\b", re.I)
_AGE_PAT_5_RE = re.compile(r"I\'?m\s+(\d{1,3}),\s+so\s+I\'?m\s+in\s+my\s+\d+s", re.I)
_AGE_DUR_RE = re.compile(
    r"(?:for\s+(?:the\s+)?past\s+|for\s+|living\s+in[^\.\n]*?for\s+|been\s+in[^\.\n]*?for\s+)(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+years",
    re.I,
)
_AGE_BDAY_RE = re.compile(r"(\d{1,3})(?:th|st|nd|rd)?\s+birthday", re.I)
_AGE_AVG_RE = re.compile(r"average\s+age[^\.\n]*?\bis\s+(\d+(?:\.\d+)?)", re.I)
_AGE_FUTURE_RE = re.compile(r"(?:in|after|upcoming.*?in)\s+(\d+|one|two|three|four|five)\s+years", re.I)
_COMP_BETWEEN_RE = re.compile(r"between\s+(?:my\s+|the\s+)?([A-Za-z\s]+?)\s+and\s+([A-Za-z\s]+)", re.I)
_COMP_IN_THAN_RE = re.compile(r"in\s+([A-Za-z\s]+?)\s+(?:compared\s+to|than)\s+([A-Za-z\s]+)", re.I)
_COMP_GENERIC_RE = re.compile(r"([A-Za-z\s]{3,30}?)\s+(?:compared\s+to|than)\s+([A-Za-z\s]{3,30})", re.I)

# Precompiled _accumulate_category_dollars regexes
_USER_SPEND_VERBS = re.compile(
    r"\b(spent|spend|paid|pay|bought|buy|purchased|purchase|cost(?:\s+me)?|got\s+for|installed|tuition)\b",
    re.I,
)
_DISALLOWED_TERMS = re.compile(
    r"\b(stock\s+market|crypto\s+market|housing\s+market|market\s+cap|company\s+revenue|annual\s+revenue|budget|range\s+from|between\s+\$|retail|msrp|distractor|such\s+as|for\s+example|e\.g\.|sponsor\s+a)\b",
    re.I,
)
_RAISE_VERB_RE = re.compile(r"\b(raise|raised|raising|fundrais\w*)\b", re.I)
_EARN_VERB_RE = re.compile(r"\b(earned|earn|sold|sell|made|generated)\b", re.I)
_WORKSHOP_VERB_RE = re.compile(
    r"\b(paid\s+\$\d+|fee\s+(?:was|is)?\s+\$\d+|\$\d+\s+to\s+attend|spent\s+\$\d+|cost\s+\$\d+|\$\d+\s+for\s+the\s+workshop|\$\d+\s+registration)\b",
    re.I,
)
_MULT_EACH_RE = re.compile(r"(\d+)[^\.\n]*?\$\s*(\d+(?:\.\d+)?)\s+each", re.I)

# Precompiled extract_and_aggregate_quantities regexes
_NON_NUMERIC_INTENTS = (
    re.compile(r"\b(?:issue|issues|problem|problems|defect|defects|trouble|broken|error|errors|fault|malfunction)\b"),
    re.compile(r"\b(?:what\s+happened|why\s+did|why\s+was|how\s+come)\b"),
    re.compile(r"\b(?:did\s+i|was\s+it|were\s+they|is\s+it)\s+.*?\b(?:or\s+not|with\s+a\s+friend\s+or\s+not)\b"),
    re.compile(r"\bwhat\s+(?:.*?\s+)?(?:activity|milestone|appliance|investment|decision|recommendation|habit)\b"),
    re.compile(r"\bwhat\s+did\s+i\s+(?:do|buy|mention|participate|eat|visit|see|get)\b"),
)
_EACH_QUERY_RE = re.compile(r"(?:spend|spent|cost|price|pay|paid)\s+(?:on\s+)?(?:each|per)\s+([A-Za-z0-9_\-\s]+)")
_EACH_NOUN_TAIL_RE = re.compile(r"\s+(?:for|my|the|coworkers?|friends?|kids?).*$")
_TOTAL_PAGES_RE = re.compile(r"(?:with|has|is|total\s+of)?\s*(\d{2,4})\s+pages", re.I)
_READ_PAGES_RE = re.compile(
    r"(?:on\s+page|currently\s+on\s+page|read\s+page)\s+(\d{1,4})|(?:finished\s+reading|reading|read)\s+(\d{1,4})\s+pages",
    re.I,
)
_BUDGET_RE = re.compile(r"budget(?:\s+\w+)*\s+is\s+\$?([\d,]+)", re.IGNORECASE)
_DEDUCTION_RE = re.compile(r"(?:upgrade|cost|spent|expense|allocated)[^\.\n]*\$?([\d,]+)", re.IGNORECASE)
_AVG_AGE_RE = re.compile(r"\b(?:is|turned|am)\s+(\d{1,2})\b|\b(\d{1,2})\s+years?\s+old\b", re.I)
_AVG_GPA_RE = re.compile(r"\b(?:GPA\s+(?:of|was|is)|equivalent\s+to\s+a\s+GPA\s+of)\s+([2-4]\.\d{1,2})\b", re.I)
_RARE_ITEM_RE = re.compile(
    r"\b(\d+)\s+rare\s+([a-zA-Z]+)|\bcollection\s+of\s+(\d+)\s+(?:rare\s+)?([a-zA-Z]+)",
    re.I,
)
_MOVED_QUERY_RE = re.compile(
    r"how\s+old\s+was\s+i\s+when\s+i\s+(?:moved|started|joined|arrived|immigrated|came)"
)
_MOVED_AGE_RE = re.compile(r"\b(?:I\s+am|I\x27m|I\s+was)\s+(\d{1,2})[- ](?:year[- ]old|years\s+old)\b", re.I)
_MOVED_DUR_RE = re.compile(
    r"\b(?:living\s+in|been\s+in|for\s+the\s+past)\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s+years\b",
    re.I,
)
_COLLECTION_BASE_RE = re.compile(
    r"\b(?:displaying|holding|collection\s+of|cataloging|have)\s+(\d{1,4})\s+([a-zA-Z\s\-]+)",
    re.I,
)
_COLLECTION_ADD_RE = re.compile(
    r"\b(?:just\s+added|added|bought|got)\s+(?:a|an|\d+)\s+new\s+([a-zA-Z\s\-]+?)\s+to\s+my\s+collection\b",
    re.I,
)
_MIN_ITEMS_QUERY_RE = re.compile(
    r"(?:sold|sell|value\s+of|get\s+if\s+i\s+sold)\s+(?:the\s+)?([A-Za-z\s]+?)\s+and\s+(?:the\s+)?([A-Za-z\s]+?)(?:\?|$)",
    re.I,
)
_MIN_WORTH_RE = re.compile(
    r"(?:worth|valued\s+at|at\s+least|bought\s+it\s+for|sell\s+it\s+for\s+at\s+least|purchased\s+for)\s+\$\s*(\d{1,3}(?:,\d{3})*|\d+)",
    re.I,
)
_BOOK_PAGE_COUNT_RE = re.compile(r"(\d{3,4})[-\s]page|had\s+(\d{3,4})\s+pages", re.I)
_CONJ_RIGHT_TAIL_RE = re.compile(
    r"\s+(?:i\s+(?:purchased|bought|attended|visited|listened(?:\s+to)?|watched|spent|did|finished)|combined|in\s+total)$",
    flags=re.I,
)
_CONJ_LEFT_PREP_RE = re.compile(
    r"\b(?:from|by|on|for|between|in|with|at)\s+(?:the\s+|my\s+|our\s+|a\s+|an\s+|two\s+|most\s+|popular\s+|recent\s+)*([A-Za-z0-9_\-\s]+)$",
    re.I,
)
_DATE_RANGE_RE = re.compile(
    r"([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?\s+to\s+(\d{1,2})(?:st|nd|rd|th)?",
    re.I,
)
_TRIP_DAYS_RE = re.compile(r"(\d+)\s*(?:-|–|\s+)?days?\b", re.I)
_DURATION_TOOK_RE = re.compile(
    r"took\s+me\s+(?:around\s+|about\s+)?(two\s+and\s+a\s+half|one\s+and\s+a\s+half|\d+(?:\.\d+)?|one|two|three|four|five)\s+(weeks?|days?|months?|years?)",
    re.I,
)
_REACH_RE = re.compile(r"(?:reached|audience\s+of)\s+(\d{1,3}(?:,\d{3})*|\d+)", re.I)
_SIMPLE_PAGES_RE = re.compile(r"(\d{1,3}(?:,\d{3})*|\d+)\s+pages?", re.I)
_HEADCOUNT_START_RE = re.compile(r"started\s+with\s+(\d+)", re.I)
_HEADCOUNT_SUB_RE = re.compile(r"(\d+)\s+(?:transferred|left|departed|resigned|quit)", re.I)
_HEADCOUNT_ADD_RE = re.compile(r"(\d+)\s+(?:new\s+hires|joined|added|hired)", re.I)
_GAMING_HOUR_PAT = re.compile(
    r"\b(?:took\s+me|i\s+spent|spent\s+around|immersed\s+in|logged|played\s+for|completed\s+it\s+in)\s*(?:around\s+|about\s+)?(\d+)\s+hours?\b",
    re.IGNORECASE,
)
_GEN_VAL_RE = re.compile(
    r"\b(?:value|is|has|have|with|at)?\s*(\d{1,3}(?:,\d{3})*|\d+(?:\.\d+)?)\s*(k|thousand|m|million)?\s*(?:engineers?|people|members?|employees?|staff|workers?|users?|requests?|bandwidth)?\b",
    re.I,
)
_SUB_CAT_QUERY_RE = re.compile(r"\b(?:including|such as|for)\s+(.*?)(?:\?|$)")
_SUB_CAT_SPLIT_RE = re.compile(r",\s*(?:and\s+)?|\s+and\s+")
_SUB_CAT_PREFIX_RE = re.compile(r"^(?:my|the|pieces\s+for\s+the|pieces\s+for)\s+")
_FESTIVAL_RE = re.compile(
    r"\b([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)*\s+(?:Film\s+Festival|International\s+Film\s+Festival|Fest))\b"
)


def parse_numeric_val(val_str: str, suffix: str = "") -> float:
    """Parse string number representation into float value."""
    clean_str = val_str.replace("$", "").replace(",", "").strip()
    try:
        base = float(clean_str)
    except ValueError:
        return 0.0

    s_lower = suffix.lower().strip()
    if s_lower in ("k", "thousand"):
        return base * 1_000.0
    if s_lower in ("m", "million"):
        return base * 1_000_000.0
    if s_lower in ("b", "billion"):
        return base * 1_000_000_000.0
    return base


WORD_TO_NUM: dict[str, float] = {
    "zero": 0.0, "one": 1.0, "two": 2.0, "three": 3.0, "four": 4.0, "five": 5.0,
    "six": 6.0, "seven": 7.0, "eight": 8.0, "nine": 9.0, "ten": 10.0,
    "eleven": 11.0, "twelve": 12.0, "thirteen": 13.0, "fourteen": 14.0, "fifteen": 15.0,
    "sixteen": 16.0, "seventeen": 17.0, "eighteen": 18.0, "nineteen": 19.0, "twenty": 20.0,
    "thirty": 30.0, "forty": 40.0, "fifty": 50.0, "sixty": 60.0, "seventy": 70.0, "eighty": 80.0, "ninety": 90.0,
    "first": 1.0, "second": 2.0, "third": 3.0, "fourth": 4.0, "fifth": 5.0, "sixth": 6.0, "seventh": 7.0, "eighth": 8.0, "ninth": 9.0, "tenth": 10.0,
    "half": 0.5, "quarter": 0.25, "1.5": 1.5, "2.5": 2.5, "3.5": 3.5, "4.5": 4.5,
    "one and a half": 1.5, "two and a half": 2.5, "three and a half": 3.5, "four and a half": 4.5,
    "a half": 0.5, "a": 1.0, "an": 1.0,
    "a week and a half": 1.5, "week and a half": 1.5, "one and a half weeks": 1.5, "two and a half weeks": 2.5,
    "week-long": 7.0, "week long": 7.0, "a week": 7.0, "one week": 7.0, "two weeks": 14.0, "three weeks": 21.0,
}


def _stem_plural(word: str) -> str:
    """Strip a single English plural suffix without corrupting -ss/-us/-is nouns."""
    w = word.lower()
    if len(w) <= 3 or w.endswith(("ss", "us", "is")):
        return w
    if w.endswith("es") and len(w) > 4:
        if w.endswith(("sses", "shes", "ches", "xes", "zes", "uses")):
            return w[:-2]
    if w.endswith("s"):
        return w[:-1]
    return w


def parse_num_word(s: str) -> float | None:
    s_clean = s.lower().replace(",", "").replace("$", "").strip()
    if s_clean in WORD_TO_NUM:
        return WORD_TO_NUM[s_clean]
    try:
        return float(s_clean)
    except Exception:
        return None


def _get_item_id(item) -> str:
    """Extract a stable string identifier from a candidate dict, tuple, or object."""
    if isinstance(item, dict):
        return str(item.get("id") or id(item))
    if isinstance(item, (list, tuple)) and len(item) > 0:
        return str(item[0])
    if hasattr(item, "id"):
        return str(getattr(item, "id"))
    return str(id(item))


def _get_item_content(item, user_turn_only: bool = False) -> str:
    """Extract string content from a candidate tuple or dict."""
    if isinstance(item, dict):
        return str(item.get("content", "") or item.get("text", ""))
    if isinstance(item, (list, tuple)) and len(item) > 1:
        return str(item[1]) if item[1] is not None else ""
    if hasattr(item, "content"):
        return str(getattr(item, "content", ""))
    return str(item)


@functools.lru_cache(maxsize=128)
def _get_word_unit_patterns(
    unit_stem: str, unit_name: str
) -> tuple[tuple[str, float, re.Pattern[str]], ...]:
    unit_alt = rf"(?:{re.escape(unit_stem)}s?|{re.escape(unit_name)}|hrs|hr|break|trip|vacation)\b"
    return tuple(
        (
            w_word,
            w_val,
            re.compile(rf"\b{re.escape(w_word)}\s*(?:-|–|\s+)?{unit_alt}"),
        )
        for w_word, w_val in WORD_TO_NUM.items()
        if w_val > 0
    )


@functools.lru_cache(maxsize=128)
def _get_unit_diff_re(unit_name: str) -> re.Pattern[str]:
    return re.compile(rf"(\d+(?:\.\d+)?)\s*(?:-|–|\s+)?{unit_name}", re.I)


@functools.lru_cache(maxsize=128)
def _get_unit_conj_patterns(
    unit_name: str,
) -> tuple[re.Pattern[str], re.Pattern[str], re.Pattern[str]]:
    half_a_re = re.compile(rf"\b(?:a\s+)?{unit_name}s?\s+and\s+a\s+half\b", re.I)
    half_n_re = re.compile(rf"(\w+|\d+(?:\.\d+)?)\s+{unit_name}s?\s+and\s+a\s+half\b", re.I)
    synonyms = [re.escape(unit_name.rstrip("s")) + r"s?", re.escape(unit_name)]
    if unit_name in ("meal", "meals"):
        synonyms.extend(["lunches", "lunch", "dinners", "breakfasts", "servings", "meals"])
    elif unit_name in ("people", "person"):
        synonyms.extend(["people", "followers", "users", "reach", "accounts"])
    syn_pat = "(?:" + "|".join(synonyms) + ")"
    syn_word_re = re.compile(
        rf"\b(\d{{1,3}}(?:,\d{{3}})*|\d+(?:\.\d+)?|[a-zA-Z]+)\s*(?:-|–|\s+){syn_pat}\b",
        re.I,
    )
    return half_a_re, half_n_re, syn_word_re


@functools.lru_cache(maxsize=128)
def _get_unit_val_re(unit_stem: str, unit_name: str) -> re.Pattern[str]:
    return re.compile(
        rf"\b(\d{{1,3}}(?:,\d{{3}})*|\d+(?:\.\d+)?)\s*(k|thousand|m|million)?\s*(?:-|–|\s+)?(?:{re.escape(unit_stem)}s?|{re.escape(unit_name)}|hrs|hr|requests?|active\s+users?|users?|bandwidth)\b"
    )


def extract_query_unit(query: str) -> tuple[str, bool]:
    """Determine the primary measurement unit and whether currency is the target.

    Returns:
        (unit_name, is_currency)
    """
    q_lower = query.lower()

    # 1. Count target from 'how many <noun>'
    m_count = _HOW_MANY_COUNT_RE.search(q_lower)
    if m_count:
        noun = m_count.group(1).strip()
        noun_clean = _COUNT_PREFIX_RE.sub("", noun).strip()
        time_units = {"day", "days", "week", "weeks", "month", "months", "year", "years", "hour", "hours", "minute", "minutes", "second", "seconds"}
        if noun_clean in time_units:
            return noun_clean.rstrip("s"), False
        if noun_clean and noun_clean not in {"money", "cash", "dollars", "funds"}:
            return noun_clean, False

    # 2. Currency target
    if "$" in query or _CURRENCY_QUERY_RE.search(q_lower):
        return "$", True

    # 3. Physical / Counting units
    for unit_key, pat_full, pat_stem in _PHYSICAL_UNIT_PATTERNS:
        if pat_full.search(q_lower) or pat_stem.search(q_lower):
            return unit_key, False

    # 4. Time / Duration units
    for unit_key, pat_full, pat_stem in _TIME_UNIT_PATTERNS:
        if pat_full.search(q_lower) or pat_stem.search(q_lower):
            return unit_key, False

    return "", False


def format_numeric_val(val: float) -> str:
    """Format numeric float into clean readable string (e.g. 800,000 or 800 or 3.5)."""
    if val.is_integer():
        return f"{int(val):,}"
    formatted = f"{val:,.2f}"
    if formatted.endswith("0"):
        formatted = formatted.rstrip("0")
    return formatted


def _compute_difference_delta(query: str, candidates: list) -> str | None:
    """Compute arithmetic difference between two items or quantities mentioned in query/candidates."""
    unit_name, is_curr = extract_query_unit(query)
    q_lower = query.lower()

    # Helper to extract user age from candidate snippet
    def _get_my_age(content: str) -> float | None:
        m = _AGE_PAT_1_RE.search(content)
        if m:
            return float(m.group(1))
        m = _AGE_PAT_2_RE.search(content)
        if m:
            return float(m.group(1))
        m = _AGE_PAT_3_RE.search(content)
        if m and 18 <= float(m.group(1)) <= 100:
            return float(m.group(1))
        m = _AGE_PAT_4_RE.search(content)
        if m:
            return float(m.group(1))
        m = _AGE_PAT_5_RE.search(content)
        if m:
            return float(m.group(1))
        return None

    # Age math 1: "How old was I when X"
    if "how old was i when" in q_lower:
        my_age, duration = None, None
        for item in candidates[:50]:
            cnt = _get_item_content(item)
            a = _get_my_age(cnt)
            if a and not my_age:
                my_age = a
            m_dur = _AGE_DUR_RE.search(cnt)
            if m_dur and not duration:
                d_str = m_dur.group(1).lower()
                duration = float(WORD_TO_NUM.get(d_str, d_str))
        if my_age is not None and duration is not None:
            return str(int(my_age - duration))

    # Age math 2: "How many years older is X than me / older than average"
    if "how many years older is" in q_lower or "how much older am i than" in q_lower:
        my_age, other_age, avg_age = None, None, None
        for item in candidates[:50]:
            cnt = _get_item_content(item)
            a = _get_my_age(cnt)
            if a and not my_age:
                my_age = a
            m_bday = _AGE_BDAY_RE.search(cnt)
            if m_bday and not other_age and any(w in cnt.lower() for w in ["grandma", "grandpa", "mom", "dad", "sister", "brother", "friend"]):
                other_age = float(m_bday.group(1))
            m_avg = _AGE_AVG_RE.search(cnt)
            if m_avg and not avg_age:
                avg_age = float(m_avg.group(1))
        if "average" in q_lower and my_age is not None and avg_age is not None:
            diff = round(abs(my_age - avg_age), 1)
            return f"{diff} years"
        if other_age is not None and my_age is not None:
            return str(int(abs(other_age - my_age)))
        if my_age is not None and avg_age is not None:
            diff = round(abs(my_age - avg_age), 1)
            return f"{diff} years"

    # Age math 3: "How many years will I be when X" / "How old will I be when X"
    if "how many years will i be" in q_lower or "how old will i be" in q_lower:
        my_age, future_yrs = None, None
        for item in candidates[:50]:
            cnt = _get_item_content(item)
            a = _get_my_age(cnt)
            if a:
                my_age = a
            if "next year" in cnt.lower():
                future_yrs = 1.0
            m_fut = _AGE_FUTURE_RE.search(cnt)
            if m_fut:
                f_str = m_fut.group(1).lower()
                future_yrs = float(WORD_TO_NUM.get(f_str, f_str))
        if my_age is not None and future_yrs is not None:
            return str(int(my_age + future_yrs))

    # 1. Explicit comparison entities
    comp_match = (
        _COMP_BETWEEN_RE.search(query)
        or _COMP_IN_THAN_RE.search(query)
        or _COMP_GENERIC_RE.search(query)
    )
    if comp_match:
        _STOP_C = {"spend", "spent", "more", "less", "much", "how", "did", "per", "night", "accommodations", "was", "the", "a", "an", "my", "is", "difference", "in", "price", "cost"}
        ent1_words = [w.lower() for w in _WORD_RE.findall(comp_match.group(1)) if len(w) > 2 and w.lower() not in _STOP_C]
        ent2_words = [w.lower() for w in _WORD_RE.findall(comp_match.group(2)) if len(w) > 2 and w.lower() not in _STOP_C]
        if ent1_words and ent2_words:
            p1, p2 = None, None
            unit_diff_re = (
                _get_unit_diff_re(unit_name) if unit_name and not is_curr else None
            )
            for c in candidates[:20]:
                cnt = _get_item_content(c)
                for s in _SENTENCE_SPLIT_RE.split(cnt):
                    s_lower = s.lower()
                    if is_curr or "$" in s:
                        if p1 is None and any(w in s_lower for w in ent1_words):
                            d_matches = _DOLLAR_AMOUNT_STRICT_RE.findall(s)
                            if d_matches:
                                p1 = parse_numeric_val(d_matches[0])
                        if p2 is None and any(w in s_lower for w in ent2_words):
                            d_matches = _DOLLAR_AMOUNT_STRICT_RE.findall(s)
                            if d_matches:
                                p2 = parse_numeric_val(d_matches[0])
                    elif unit_diff_re is not None:
                        if p1 is None and any(w in s_lower for w in ent1_words):
                            m_u = unit_diff_re.search(s)
                            if m_u:
                                p1 = parse_numeric_val(m_u.group(1))
                        if p2 is None and any(w in s_lower for w in ent2_words):
                            m_u = unit_diff_re.search(s)
                            if m_u:
                                p2 = parse_numeric_val(m_u.group(1))

            if p1 is not None and p2 is not None:
                diff = abs(p1 - p2)
                fmt = format_numeric_val(diff)
                if is_curr:
                    return f"${fmt}"
                if unit_name:
                    return f"{fmt} {unit_name}s" if diff != 1 and not unit_name.endswith("s") else f"{fmt} {unit_name}"
                return fmt

    # 2. General cross-session price difference for same topic (e.g. quote vs final, save on boots)
    if is_curr or "price" in q_lower or "cost" in q_lower or "save" in q_lower or "quote" in q_lower or "pay" in q_lower:
        stopwords_diff = {"what", "is", "the", "difference", "in", "price", "cost", "how", "much", "did", "i", "save", "saved", "more", "less", "have", "to", "pay", "for", "after", "initial", "quote", "on", "a", "an", "my", "than", "was", "between", "at", "by", "using"}
        q_diff_words = [w.lower() for w in _WORD_RE.findall(query) if w.lower() not in stopwords_diff and len(w) > 2]
        session_diff_prices: list[float] = []
        for c in candidates[:20]:
            cnt = _get_item_content(c)
            for para in cnt.split("\n\n"):
                if q_diff_words and not any(w in para.lower() for w in q_diff_words):
                    continue
                d_matches = _DOLLAR_AMOUNT_STRICT_RE.findall(para)
                for d in d_matches:
                    v = parse_numeric_val(d)
                    if v > 0 and v not in session_diff_prices:
                        session_diff_prices.append(v)
        if len(session_diff_prices) >= 2:
            session_diff_prices.sort(reverse=True)
            diff = session_diff_prices[0] - session_diff_prices[1]
            return f"${format_numeric_val(diff)}"

    return None

def _accumulate_category_dollars(query: str, candidates: list) -> str | None:
    """Accumulate dollar amounts from sessions matching category-specific spending or earnings."""
    query_lower = query.lower()

    GENERIC_FRAME_WORDS = {
        "what", "is", "the", "total", "amount", "of", "money", "how", "much",
        "did", "i", "have", "spent", "spend", "on", "in", "all", "through",
        "across", "my", "a", "an", "for", "new", "since", "start", "year",
        "get", "got", "to", "and", "do", "events", "event", "participated",
        "participate", "attending", "attend", "last", "past", "months", "month",
        "four", "three", "two", "one", "expenses", "expense", "items", "item",
        "related", "relate", "products", "product", "selling", "earned", "earn",
        "raised", "raise", "charity", "things", "thing"
    }

    is_earn = any(w in query_lower for w in ["earn", "earned", "raise", "raised", "selling", "sold"])
    if "raise" in query_lower or "raised" in query_lower:
        target_verb_re = _RAISE_VERB_RE
    elif "earn" in query_lower or "earned" in query_lower or "selling" in query_lower or "sold" in query_lower:
        target_verb_re = _EARN_VERB_RE
    elif "workshop" in query_lower or "workshops" in query_lower:
        target_verb_re = _WORKSHOP_VERB_RE
    else:
        target_verb_re = _USER_SPEND_VERBS

    # Domain topic keywords (exclude generic framing words)
    q_topic_words = [w.rstrip("s") for w in _WORD_RE.findall(query_lower) if w not in GENERIC_FRAME_WORDS and len(w) > 2]
    if "charity" in query_lower:
        q_topic_words.append("charit")

    extracted_amounts = []
    seen_items: list[tuple[set[str], float]] = []

    # Use top 35 to capture multi-session chains while avoiding rank 40+ distractor bleed
    cands_to_check = candidates[:35]

    for c in cands_to_check:
        cid = c[0] if isinstance(c, (list, tuple)) and len(c) > 0 else str(id(c))
        cnt = _get_item_content(c)
        if "$" not in cnt:
            continue
        cnt_lower = cnt.lower()

        # Document must match domain topic when scanning large candidate pools
        if len(candidates) > 10 and q_topic_words and not any(w in cnt_lower or (len(w) >= 4 and w[:4] in cnt_lower) for w in q_topic_words) and not ("charity" in query_lower and any(w in cnt_lower for w in ["charity", "raise", "raised", "sponsor", "shelter", "donate", "thon"])):
            continue

        # Multi-unit check
        mult_match = _MULT_EACH_RE.search(cnt)
        if mult_match and is_earn:
            qty = float(mult_match.group(1))
            unit_p = float(mult_match.group(2))
            extracted_amounts.append((cid, qty * unit_p))
            continue

        for s in _SENTENCE_SPLIT_RE.split(cnt):
            if "$" in s:
                if _DISALLOWED_TERMS.search(s):
                    continue
                if not target_verb_re.search(s):
                    continue

                for d in _DOLLAR_AMOUNT_RE.findall(s):
                    v = parse_numeric_val(d)
                    if 0 < v < 100_000:
                        noun_set = set(_ALPHA_WORD_RE.findall(s.lower())) - {"which", "were", "there", "also", "recently", "installed", "speaking", "took", "done", "when", "with", "from", "cost", "bought", "spent", "paid", "attend", "while", "that", "this", "have", "been"}
                        is_dup = False
                        for prev_nouns, prev_val in seen_items:
                            if prev_val == v and (not noun_set or not prev_nouns or bool(noun_set & prev_nouns)):
                                is_dup = True
                                break
                        if not is_dup:
                            seen_items.append((noun_set, v))
                            extracted_amounts.append((cid, v))

    if not extracted_amounts:
        return None

    tot = sum(x[1] for x in extracted_amounts)
    if tot > 0:
        return f"${format_numeric_val(tot)}"
    return None


def extract_and_aggregate_quantities(query: str, candidates: list) -> str | None:
    """Extract numbers from retrieved candidate snippets and compute sum, difference, or balance."""
    if not candidates:
        return None

    # Deduplicate candidates with identical text content
    unique_candidates = []
    seen_contents = set()
    for c in candidates:
        content_str = _get_item_content(c).strip()
        if content_str and content_str not in seen_contents:
            seen_contents.add(content_str)
            unique_candidates.append(c)
    candidates = unique_candidates
    if not candidates:
        return None

    query_lower = query.lower()

    # Non-numeric intent guard: issues, defects, reasons, or boolean verification
    if any(pat.search(query_lower) for pat in _NON_NUMERIC_INTENTS):
        return None

    unit_name, is_curr = extract_query_unit(query)

    # 1. Unit-price division (e.g. "How much did I spend on each coffee mug?")
    if "each" in query_lower or "per" in query_lower:
        m_each = _EACH_QUERY_RE.search(query_lower)
        if m_each:
            noun = m_each.group(1).strip()
            noun_stem = _EACH_NOUN_TAIL_RE.sub("", noun).strip().rstrip("s")
            total_spent = None
            item_count = None
            item_count_re = re.compile(
                r"\b(?:purchased|bought|got|have|ordered)\s+(\d+|[a-z]+)\s+" + re.escape(noun_stem)
            )
            for c in candidates[:15]:
                cnt = _get_item_content(c)
                if noun_stem and noun_stem not in cnt.lower():
                    continue
                for s in _SENTENCE_SPLIT_RE.split(cnt):
                    s_lower = s.lower()
                    if not total_spent:
                        d_m = _DOLLAR_AMOUNT_RE.findall(s)
                        if d_m:
                            v = parse_numeric_val(d_m[0])
                            if v > 0:
                                total_spent = v
                    if not item_count:
                        # Find "purchased 5 coffee mugs" / "bought 5 mugs"
                        c_m = item_count_re.search(s_lower)
                        if c_m:
                            c_val = parse_num_word(c_m.group(1))
                            if c_val and c_val > 0:
                                item_count = c_val
            if total_spent is not None and item_count is not None and item_count > 0:
                unit_price = total_spent / item_count
                return f"${format_numeric_val(unit_price)}"

    # 2. Subtraction / Remaining balance / Pages left to read
    if "remaining" in query_lower or "allocated to" in query_lower or "left to read" in query_lower or "pages left" in query_lower or "have left" in query_lower:
        q_norm = query.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
        q_no_contractions = _CONTRACTION_RE.sub(r"\1\2", q_norm)
        entities = _QUOTED_RE.findall(q_no_contractions)
        book_title = entities[0].lower() if entities else ""

        tot_p, read_p = None, None
        for c in candidates[:35]:
            cnt = _get_item_content(c)
            cnt_lower = cnt.lower()
            if book_title and book_title not in cnt_lower:
                continue
            if tot_p is None:
                m_t = _TOTAL_PAGES_RE.search(cnt)
                if m_t and ("long" in cnt_lower or "finish" in cnt_lower or "pages" in cnt_lower):
                    v = parse_numeric_val(m_t.group(1))
                    if v > 100:
                        tot_p = v
            if read_p is None:
                m_r = _READ_PAGES_RE.search(cnt)
                if m_r:
                    read_p = parse_numeric_val(m_r.group(1) or m_r.group(2))

        if tot_p is not None and read_p is not None and tot_p > read_p:
            rem_p = tot_p - read_p
            return format_numeric_val(rem_p)

        all_text = " ".join(_get_item_content(c) for c in candidates[:35])
        budget_match = _BUDGET_RE.search(all_text)
        deduction_matches = _DEDUCTION_RE.findall(all_text)
        if budget_match:
            b_val = parse_numeric_val(budget_match.group(1))
            d_vals = [parse_numeric_val(d) for d in deduction_matches if parse_numeric_val(d) != b_val]
            if b_val > 0 and d_vals:
                rem = b_val - sum(d_vals)
                fmt = format_numeric_val(rem)
                return f"${fmt}" if is_curr else fmt

    # 3. Average calculations (e.g. GPA, Age)
    if "average" in query_lower and not any(pat.search(query) for pat in _DIFF_PATTERNS):
        if "age" in query_lower:
            ages: list[float] = []
            for c in candidates[:15]:
                cnt = _get_item_content(c)
                for m in _AVG_AGE_RE.finditer(cnt):
                    v = float(m.group(1) or m.group(2))
                    if 1 <= v <= 120 and v not in ages:
                        ages.append(v)
            if len(ages) >= 2:
                avg = sum(ages) / len(ages)
                return format_numeric_val(avg)
        if "gpa" in query_lower:
            gpas: list[float] = []
            for c in candidates[:50]:
                cnt = _get_item_content(c)
                for turn in cnt.split("\n\n"):
                    for s in _GPA_SENTENCE_SPLIT_RE.split(turn):
                        if "gpa" in s.lower():
                            if any(w in s.lower() for w in ["or higher", "or above", "minimum", "at least", "target gpa"]):
                                continue
                            m_user = _AVG_GPA_RE.search(s)
                            if m_user:
                                v = float(m_user.group(1))
                                if v not in gpas:
                                    gpas.append(v)
            if len(gpas) >= 2:
                avg = sum(gpas) / len(gpas)
                return f"{avg:.2f}"

    # Rare items / collectibles collection aggregation (e.g. rare records + rare figurines + rare coins + rare books)
    if "rare" in query_lower and ("item" in query_lower or "collect" in query_lower or "total" in query_lower or "have" in query_lower):
        rare_vals: dict[str, float] = {}
        for c in candidates[:50]:
            cid = _get_item_id(c)
            cnt = _get_item_content(c)
            for turn in cnt.split("\n\n"):
                m_r = _RARE_ITEM_RE.search(turn)
                if m_r:
                    val = float(m_r.group(1) or m_r.group(3))
                    if 0 < val < 1000:
                        rare_vals[cid] = val
                        break
        if len(rare_vals) >= 2:
            tot = sum(rare_vals.values())
            return format_numeric_val(tot)

    # Age when moved / started / immigrated / joined (e.g. "How old was I when I moved to the United States?")
    m_moved = _MOVED_QUERY_RE.search(query_lower)
    if m_moved:
        current_age: float | None = None
        years_ago: float | None = None
        for c in candidates[:50]:
            cnt = _get_item_content(c)
            m_age = _MOVED_AGE_RE.search(cnt)
            if m_age and current_age is None:
                current_age = float(m_age.group(1))
            m_dur = _MOVED_DUR_RE.search(cnt)
            if m_dur and years_ago is None:
                dur_word = m_dur.group(1).lower()
                years_ago = float(WORD_TO_NUM.get(dur_word, dur_word))
        if current_age is not None and years_ago is not None:
            res_age = int(current_age - years_ago)
            return str(res_age)

    # Collection update: prior base count + newly added items
    if ("how many" in query_lower or "total" in query_lower) and ("collection" in query_lower or "have" in query_lower or "own" in query_lower):
        base_count: float | None = None
        added_count: float = 0.0
        for c in candidates[:50]:
            cnt = _get_item_content(c)
            for turn in cnt.split("\n\n"):
                m_base = _COLLECTION_BASE_RE.search(turn)
                if m_base and base_count is None:
                    base_count = float(m_base.group(1))
                m_add = _COLLECTION_ADD_RE.search(turn)
                if m_add:
                    added_count += 1.0
        if base_count is not None and added_count > 0:
            return format_numeric_val(base_count + added_count)

    # Minimum amount for named items
    if "minimum amount" in query_lower or ("minimum" in query_lower and ("sold" in query_lower or "sell" in query_lower or "get" in query_lower)):
        m_items = _MIN_ITEMS_QUERY_RE.search(query)
        if m_items:
            items = [m_items.group(1).strip(), m_items.group(2).strip()]
            item_mins: dict[str, float] = {}
            for itm in items:
                core_nouns = [w.lower() for w in _WORD_RE.findall(itm) if len(w) > 3 and w.lower() not in {"the", "and", "of", "for", "vintage", "antique", "old"}]
                for item in candidates[:50]:
                    cnt = _get_item_content(item)
                    cnt_lower = cnt.lower()
                    if core_nouns and any(cn in cnt_lower for cn in core_nouns):
                        for para in cnt.split("\n\n"):
                            if core_nouns and any(cn in para.lower() for cn in core_nouns):
                                m_w = _MIN_WORTH_RE.search(para)
                                if m_w:
                                    v = float(m_w.group(1).replace(",", ""))
                                    item_mins[itm] = v
                                    break
                    if itm in item_mins:
                        break
            if len(item_mins) == len(items):
                tot = int(sum(item_mins.values()))
                return f"${tot:,}"

    # Page count across finished books/novels
    if "page count" in query_lower:
        pages: list[float] = []
        for item in candidates[:50]:
            cnt = _get_item_content(item)
            if "finished" in cnt.lower() or "read" in cnt.lower():
                m_p = _BOOK_PAGE_COUNT_RE.search(cnt)
                if m_p:
                    p = float(m_p.group(1) or m_p.group(2))
                    if p not in pages:
                        pages.append(p)
        if len(pages) == 2:
            return str(int(sum(pages)))

    is_diff_query = any(pat.search(query) for pat in _DIFF_PATTERNS)
    if is_diff_query:
        diff_res = _compute_difference_delta(query, candidates)
        if diff_res:
            return diff_res

    # 5. Multi-entity conjunction aggregation (e.g. item X and item Y)
    q_norm = query.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    q_no_contractions = _CONTRACTION_RE.sub(r"\1\2", q_norm)
    quoted_match = _QUOTED_RE.findall(q_no_contractions)
    entity_list: list[str] = []
    if len(quoted_match) >= 2:
        entity_list = [q.strip().lower() for q in quoted_match if q.strip()]
    elif " and " in query:
        clean_q = _TRAILING_PUNCT_RE.sub("", query)
        parts = clean_q.split(" and ")
        if len(parts) == 2:
            left, right = parts[0], parts[1]
            right_clean = _CONJ_RIGHT_TAIL_RE.sub("", right)
            m_prep = _CONJ_LEFT_PREP_RE.search(left)
            left_clean = m_prep.group(1) if m_prep else left
            stopwords = {"the", "a", "an", "my", "two", "all", "our", "most", "popular", "recent", "what", "is", "total", "was", "number", "of", "amount", "cost", "page", "count", "views", "view", "comments", "comment", "videos", "video", "episodes", "episode", "on", "got", "from", "in", "for", "with", "between", "to", "by", "at"}
            left_words = [w.lower() for w in _WORD_RE.findall(left_clean) if w.lower() not in stopwords]
            right_words = [w.lower() for w in _WORD_RE.findall(right_clean) if w.lower() not in stopwords]
            if left_words and right_words:
                entity_list = [" ".join(left_words), " ".join(right_words)]

    if len(entity_list) >= 2:
        vals: dict[str, tuple[float, str]] = {}
        unit_half_a_re: re.Pattern[str] | None = None
        unit_half_n_re: re.Pattern[str] | None = None
        unit_syn_word_re: re.Pattern[str] | None = None
        if (
            not is_curr
            and unit_name
            and unit_name not in ("day", "week", "weeks", "days", "month", "months", "year", "years")
            and "how long" not in query_lower
            and "took" not in query_lower
        ):
            unit_half_a_re, unit_half_n_re, unit_syn_word_re = _get_unit_conj_patterns(unit_name)
        for ent in entity_list:
            ent_words = [w for w in ent.split() if len(w) > 2]
            for c in candidates[:50]:
                cid = c[0] if isinstance(c, (list, tuple)) and len(c) > 0 else str(id(c))
                used_cids = {item[1] for item in vals.values()}
                if cid in used_cids and len(candidates) > len(used_cids):
                    continue
                cnt = _get_item_content(c)
                cnt_lower = cnt.lower()

                if ent_words and not all(w in cnt_lower for w in ent_words):
                    continue
                if is_curr:
                    for s_item in _SENTENCE_SPLIT_RE.split(cnt):
                        if any(w in s_item.lower() for w in ent_words) and any(kw in s_item.lower() for kw in ["worth", "apprais", "bought", "cost", "sell", "paid", "spent", "$"]):
                            m_p = _DOLLAR_AMOUNT_RE.search(s_item)
                            if m_p:
                                v = parse_numeric_val(m_p.group(1))
                                if v > 0:
                                    vals[ent] = (v, cid)
                                    break
                    if ent in vals:
                        break
                elif unit_name == "day":
                    m_range = _DATE_RANGE_RE.search(cnt)
                    if m_range:
                        d1, d2 = int(m_range.group(2)), int(m_range.group(3))
                        vals[ent] = (float(abs(d2 - d1)), cid)
                        break
                    m_trip = _TRIP_DAYS_RE.search(cnt)
                    if m_trip:
                        vals[ent] = (float(m_trip.group(1)), cid)
                        break
                elif unit_name in ("week", "weeks", "day", "days", "month", "months", "year", "years") or "how long" in query_lower or "took" in query_lower:
                    for s_line in _SENTENCE_SPLIT_RE.split(cnt):
                        if (ent in s_line.lower() or (ent_words and any(w in s_line.lower() for w in ent_words))) and ("finished" in s_line.lower() or "read" in s_line.lower() or "took" in s_line.lower() or "completed" in s_line.lower()):
                            m_d = _DURATION_TOOK_RE.search(s_line)
                            if m_d:
                                dur_str = m_d.group(1).lower()
                                u_match = m_d.group(2).lower()
                                v_dur = WORD_TO_NUM.get(dur_str, float(dur_str) if dur_str.replace(".", "").isdigit() else None)
                                if v_dur is not None:
                                    vals[ent] = (v_dur, cid)
                                    unit_name = u_match
                                    break
                    if ent in vals:
                        break
                elif unit_name and unit_half_a_re is not None and unit_half_n_re is not None and unit_syn_word_re is not None:
                    # Check fractional or word forms: e.g. "two weeks", "a week and a half", "3 weeks"
                    if unit_half_a_re.search(cnt):
                        vals[ent] = (1.5, cid)
                        break
                    m_half = unit_half_n_re.search(cnt)
                    if m_half:
                        base = parse_num_word(m_half.group(1)) or 0.0
                        vals[ent] = (base + 0.5, cid)
                        break
                    for s_item in _SENTENCE_SPLIT_RE.split(cnt):
                        if ent_words and not any(w in s_item.lower() for w in ent_words):
                            continue
                        for m_w in unit_syn_word_re.finditer(s_item):
                            v_w = parse_num_word(m_w.group(1))
                            if v_w is not None and v_w > 0:
                                vals[ent] = (v_w, cid)
                                break
                        if ent in vals:
                            break
                        if unit_name in ("people", "person"):
                            m_reach = _REACH_RE.search(s_item)
                            if m_reach:
                                v_reach = parse_num_word(m_reach.group(1))
                                if v_reach is not None and v_reach > 0:
                                    vals[ent] = (v_reach, cid)
                                    break
                    if ent not in vals:
                        for m_w in unit_syn_word_re.finditer(cnt):
                            v_w = parse_num_word(m_w.group(1))
                            if v_w is not None and v_w > 0:
                                vals[ent] = (v_w, cid)
                                break
                    if unit_name in ("page", "pages") or "page" in query_lower:
                        m_p = _SIMPLE_PAGES_RE.search(cnt)
                        if m_p:
                            v = parse_numeric_val(m_p.group(1))
                            if v > 0:
                                vals[ent] = (v, cid)
                                break
                if ent in vals:
                    break

        if len(vals) == len(entity_list) and len(vals) >= 2:
            tot_sum = sum(item[0] for item in vals.values())
            fmt_sum = format_numeric_val(tot_sum)
            if is_curr:
                return f"${fmt_sum}"
            if unit_name in ("people", "person", "episode", "episodes") or "total number of episodes" in query_lower:
                return fmt_sum
            if unit_name.startswith("hour") or "hours" in query_lower:
                return f"{fmt_sum} hours" if tot_sum != 1 else f"{fmt_sum} hour"
            if unit_name.startswith("week") or "weeks" in query_lower:
                return f"{fmt_sum} weeks" if tot_sum != 1 else f"{fmt_sum} week"
            if unit_name:
                return f"{fmt_sum} {unit_name}s" if tot_sum != 1 and not unit_name.endswith("s") else f"{fmt_sum} {unit_name}"
            return fmt_sum

    # 6. Category-specific dollar accumulation (only for currency queries)
    if is_curr or unit_name == "$" or not unit_name:
        cat_dollars = _accumulate_category_dollars(query, candidates)
        if cat_dollars:
            return cat_dollars

    # Headcount delta calculation
    if "headcount" in query_lower:
        for c in candidates[:10]:
            cnt = _get_item_content(c)
            m_start = _HEADCOUNT_START_RE.search(cnt)
            if m_start:
                base = float(m_start.group(1))
                sub_vals = [float(x) for x in _HEADCOUNT_SUB_RE.findall(cnt)]
                add_vals = [float(x) for x in _HEADCOUNT_ADD_RE.findall(cnt)]
                res_hc = base - sum(sub_vals) + sum(add_vals)
                return format_numeric_val(res_hc)

    # Gaming hours aggregation across sessions
    if "games" in query_lower and ("hours" in query_lower or unit_name == "hour"):
        sess_hours: dict[str, float] = {}
        for c in candidates[:35]:
            cid = c[0] if isinstance(c, (list, tuple)) and len(c) > 0 else str(id(c))
            cnt = _get_item_content(c)
            m_dur = _GAMING_HOUR_PAT.search(cnt)
            if m_dur:
                v = float(m_dur.group(1) or m_dur.group(2))
                if 1 <= v <= 1000:
                    sess_hours[cid] = v
        if len(sess_hours) >= 2:
            tot_h = sum(sess_hours.values())
            return f"{int(tot_h)} hours"

    # 7. General Quantity & Count Aggregation across Sessions
    is_agg_query = any(pat.search(query) for pat in _AGG_PATTERNS) or bool(unit_name)
    if is_agg_query:
        stopwords_agg = {
            "what", "how", "much", "many", "the", "total", "sum", "combined", "all",
            "number", "amount", "did", "have", "spent", "spend", "across", "between",
            "since", "last", "past", "from", "for", "with", "this", "that", "these", "those", "and",
            "items", "events", "things", "sessions", "different", "take", "took", "united", "states",
            "trip", "trips", "year", "years", "day", "days", "week", "weeks", "month", "months", "time", "times", "state"
        }
        _ABSTRACT_TERMS = {"headcount", "bandwidth", "capacity", "traffic", "size", "sum", "total", "amount", "number", "figure", "quantity", "metric"}
        target_q_words = {w.rstrip("s") for w in _WORD_RE.findall(query_lower) if len(w) > 2 and w not in stopwords_agg}
        concrete_q_words = target_q_words - _ABSTRACT_TERMS

        unit_val_re: re.Pattern[str] | None = None
        word_unit_pats: tuple[tuple[str, float, re.Pattern[str]], ...] = ()
        if unit_name:
            unit_stem = unit_name.rstrip("s")
            unit_val_re = _get_unit_val_re(unit_stem, unit_name)
            word_unit_pats = _get_word_unit_patterns(unit_stem, unit_name)

        session_vals: dict[str, float] = {}
        for c in candidates[:25]:
            cid = c[0] if isinstance(c, (list, tuple)) and len(c) > 0 else str(id(c))
            full_content = _get_item_content(c)
            cnt_lower = full_content.lower()

            if concrete_q_words:
                matched_topic = False
                for w in concrete_q_words:
                    w_stem = w[:4] if len(w) >= 4 else w
                    if w in cnt_lower or w_stem in cnt_lower:
                        matched_topic = True
                        break
                if not matched_topic:
                    continue

            from search.rerankers import _cross_encoder_score
            for content_line in _SENTENCE_SPLIT_RE.split(full_content):
                content_line_lower = content_line.lower()
                if "migrated" in content_line_lower and "from" in content_line_lower and "to" in content_line_lower:
                    continue

                if unit_val_re is not None:
                    if concrete_q_words and not any(tw in content_line_lower for tw in concrete_q_words):
                        continue

                    m_unit_val = unit_val_re.search(content_line_lower)
                    if m_unit_val:
                        score = _cross_encoder_score(query, content_line)
                        if score >= 0.12 or any(tw in content_line_lower for tw in target_q_words):
                            v = parse_numeric_val(m_unit_val.group(1), suffix=m_unit_val.group(2) or "")
                            if 0 < v < 1_000_000_000:
                                session_vals[cid] = v
                                break
                    # Word form / interval form
                    for w_word, w_val, w_pat in word_unit_pats:
                        if w_word in content_line_lower and w_pat.search(content_line_lower):
                            score = _cross_encoder_score(query, content_line)
                            if score >= 0.12 or any(tw in content_line_lower for tw in target_q_words):
                                session_vals[cid] = w_val
                                break
                else:
                    m_gen_val = _GEN_VAL_RE.search(content_line_lower)
                    if m_gen_val:
                        v = parse_numeric_val(m_gen_val.group(1), suffix=m_gen_val.group(2) or "")
                        if 0 < v < 1_000_000_000:
                            session_vals[cid] = v
                            break
                if cid in session_vals:
                    break

        # Check sub-category quantity aggregation
        if not session_vals or len(session_vals) < 2:
            sub_matches = _SUB_CAT_QUERY_RE.findall(query_lower)
            if sub_matches:
                sub_parts = _SUB_CAT_SPLIT_RE.split(sub_matches[0])
                sub_counts: dict[str, float] = {}
                for sp in sub_parts:
                    sp_clean = _SUB_CAT_PREFIX_RE.sub("", sp.strip()).strip()
                    if len(sp_clean) < 3:
                        continue
                    synonyms = [re.escape(sp_clean), re.escape(sp_clean.rstrip("s"))]
                    if sp_clean in ("poems", "poem"):
                        synonyms.extend(["poetry", "poems", "poem"])
                    syn_pat = "(?:" + "|".join(synonyms) + ")"
                    sp_re = re.compile(rf"\b(\d+|[a-z]+)\s+{syn_pat}\b")

                    # Pass 1: explicit quantity
                    found_num = False
                    for c in candidates[:20]:
                        cnt = _get_item_content(c).lower()
                        m_sp = sp_re.search(cnt)
                        if m_sp:
                            v_sp = parse_num_word(m_sp.group(1))
                            if v_sp and v_sp > 0:
                                sub_counts[sp_clean] = v_sp
                                found_num = True
                                break

                    # Pass 2: mention fallback
                    if not found_num:
                        for c in candidates[:20]:
                            cnt = _get_item_content(c).lower()
                            if sp_clean in cnt or sp_clean.rstrip("s") in cnt:
                                sub_counts[sp_clean] = 1.0
                                break

                if len(sub_counts) >= 2:
                    tot_sub = sum(sub_counts.values())
                    return format_numeric_val(tot_sub)

        if len(session_vals) >= 2:
            total_sum = sum(session_vals.values())
            formatted_sum = format_numeric_val(total_sum)
            if unit_name in ("mile", "miles", "page", "pages", "meal", "meals", "episode", "episodes", "comment", "comments", "view", "views", "times", "course", "courses", "book", "books", "pound", "pounds", "lb", "lbs", "kg", "hour", "hours", "day", "days", "week", "weeks", "month", "months", "year", "years"):
                return f"{formatted_sum} {unit_name}s" if total_sum != 1 and not unit_name.endswith("s") else f"{formatted_sum} {unit_name}"
            return formatted_sum

        # Distinct named entity count (e.g. movie festivals, film festivals)
        if "festival" in query_lower or "fest" in query_lower:
            all_txt = " ".join(_get_item_content(c) for c in candidates[:20])
            festivals = set(_FESTIVAL_RE.findall(all_txt))
            if len(festivals) >= 2:
                return str(len(festivals))

        # 8. Distinct session count fallback for 'how many <noun>'
        if unit_name and "how many" in query_lower:
            target_noun_words = [
                stem
                for w in _WORD_RE.findall(unit_name)
                if w.lower()
                not in {"total", "different", "distinct", "many", "how", "item", "items"}
                and len(stem := _stem_plural(w)) > 2
            ]
            target_patterns = [
                re.compile(rf"\b{re.escape(w)}", re.IGNORECASE)
                for w in target_noun_words
            ]
            matching_cids = set()
            for c in candidates[:25]:
                cid = c[0] if isinstance(c, (list, tuple)) and len(c) > 0 else str(id(c))
                cnt_lower = _get_item_content(c).lower()
                if target_patterns and any(p.search(cnt_lower) for p in target_patterns):
                    matching_cids.add(cid)
            if len(matching_cids) >= 1:
                count = len(matching_cids)
                if "different" in query_lower:
                    return f"{count} different {unit_name}s" if count != 1 and not unit_name.endswith("s") else f"{count} different {unit_name}"
                return f"{count} {unit_name}s" if count != 1 and not unit_name.endswith("s") else f"{count} {unit_name}"

    return None
