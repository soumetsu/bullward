"""Redaction of credentials, personal data and broker identifiers.

``redact_personal`` was extracted from ``ai_router`` (which imports it) so model payloads and brokerage errors share one
set of rules. Both also mask what this process learned from a broker: account numbers, Schwab hash values, Webull account
ids, order ids and access tokens, registered as they are read (``identity``, the adapters) and held in memory only.
``redact`` (errors and logs) masks them wherever they appear. ``redact_known`` (model payloads) leaves other figures
intact: a purely numeric identifier counts only as a whole number of 8 or more digits.
"""

from __future__ import annotations

from collections import OrderedDict
import logging
import re
import threading

from ..settings import setting

SECRET_SETTINGS = (
    "DEEPSEEK_API_KEY", "OPENAI_API_KEY", "OPEN_API_KEY", "GEMINI_API_KEY", "MASSIVE_API_KEY",
    "WEBULL_API_KEY", "WEBULL_API_SECRET", "WEBULL_ACCESS_TOKEN", "WEBULL_ACCOUNT_ID",
    "WEBULL_PAPER_API_KEY", "WEBULL_PAPER_API_SECRET", "WEBULL_PAPER_ACCESS_TOKEN",
    "WEBULL_LIVE_APP_KEY", "WEBULL_LIVE_APP_SECRET",
    "SCHWAB_CLIENT_ID", "SCHWAB_CLIENT_SECRET", "SCHWAB_ACCOUNT_HASH",
)

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Profile and book UUIDs, and the app's own live account ids (lv_ and 32 hex digits).
_UUID = re.compile(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b"
                   r"|(?<![A-Za-z0-9])lv_[0-9a-fA-F]{32}(?![0-9a-fA-F])")
_LABELED_ID = re.compile(
    r"(?i)\b(?:account|broker|profile|portfolio|book|run|decision|snapshot|api)[ _-]*(?:id|number|key|token|hash)"
    r"\s*(?:[:=]\s*|\s+)[^\s,;]+"
)

_LABEL_TAIL = r"(?:\\?[\"'])?\s*[:=]\s*"     # an optional closing quote of a JSON key (maybe escaped), then : or =
_QUOTED_VALUE = (
    r"\"(?:[^\"\\]|\\.)*\""                                 # "value", where \" and \\ are content
    r"|'(?:[^'\\]|\\.)*'"
    # \"value\" inside an encoded JSON string: an inner quote is \\\", a backslash \\\\, another escape \\n
    r"|\\\"(?:[^\"\\]|\\\\\\\"|\\\\\\\\|\\\\[^\"\\]|\\[^\"\\])*\\\""
    r"|\\'(?:[^'\\]|\\\\\\'|\\\\\\\\|\\\\[^'\\]|\\[^'\\])*\\'"
    # AC5-1: an opening quote that never closes (pasted or shortened text) masks the rest of its line.
    r"|\\?[\"'][^\r\n]*"
)

# AC2-3: credentials in recognizable formats, even when they are not this install's configured secrets (pasted into a
# thesis or a headline). Each needs a provider prefix or a label, so tickers, option codes and timestamps survive.
_CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|\b(?:sk|rk|pk)-(?:proj-|ant-|or-|live-|test-|svcacct-)?[A-Za-z0-9_-]{16,}"
    r"|\bAIza[0-9A-Za-z_-]{30,}"
    r"|\b(?:gh[opusr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|(?i:\bbearer\s+[A-Za-z0-9._~+/-]{16,}=*)"
    # AC3-1: a value after a credential label, also as a quoted JSON key. A quoted value is taken whole up to its real
    # closing quote, escaped quotes included (AC4-1), plain or inside an encoded JSON string.
    r"|(?i:\b(?:password|passwd|pwd|client[ _-]?secret|app[ _-]?secret|api[ _-]?secret|access[ _-]?token"
    r"|refresh[ _-]?token|auth[ _-]?token|id[ _-]?token|api[ _-]?key|private[ _-]?key)" + _LABEL_TAIL
    + r"(?:" + _QUOTED_VALUE + r"|[^\s,;}\]]+))"
    # AC4-3: a bare "token" or "secret" label is also market prose ("Token: SOL gained 5%"). A quoted value is still
    # taken whole; an unquoted one must look like a credential: twelve or more characters with a digit, or 24 or more.
    r"|(?i:\b(?:token|secret)" + _LABEL_TAIL + r"(?:" + _QUOTED_VALUE
    + r"|(?=[^\s\"',;}\]\\]*\d)[^\s\"',;}\]\\]{12,}|[^\s\"',;}\]\\]{24,}))",
    re.DOTALL,
)


def _secret_values() -> list[str]:
    values = {setting(name) for name in SECRET_SETTINGS}
    return sorted((value for value in values if len(value) >= 6), key=len, reverse=True)


def redact_personal(text: str, secrets: list[str] | None = None) -> str:
    """Emails, UUIDs, labeled account/profile/book identifiers, configured secrets, broker identifiers and tokens this
    process has read, and recognizable credential formats,
    keeping timestamps, tickers, option codes and figures intact (``scrub_text`` also masks any long token containing a
    digit, which breaks timestamps)."""
    for secret in secrets if secrets is not None else _secret_values():
        text = text.replace(secret, "[redacted]")
    text = redact_known(text)
    text = _CREDENTIAL.sub("[redacted]", text)
    return _LABELED_ID.sub("[redacted]", _UUID.sub("[redacted]", _EMAIL.sub("[email]", text)))


# --------------------------------------------------------------------------- broker identifiers

MASK = "[redacted]"
MAX_ORDER_IDS = 5000    # of each kind; order ids are the only ones ever dropped
_MIN_LENGTH = 5         # a shorter value would also match ordinary figures
_MIN_DIGITS = 8         # in a model payload: a shorter number may be a volume or a price
# All in lower case. Account identifiers and tokens stay until the process ends.
_accounts: set[str] = set()
_orders: OrderedDict[str, None] = OrderedDict()         # looked up word by word: there are too many to search for
_odd_orders: OrderedDict[str, None] = OrderedDict()     # order ids that are not one word
_searched: tuple[str, ...] | None = None                # accounts, tokens and odd order ids, longest first
_order_parts = 1        # the most parts, joined by - or _, that a registered order id has
_lock = threading.Lock()
_WORD = re.compile(r"(\\[nrtbf])|([A-Za-z0-9][A-Za-z0-9_-]{%d,})" % (_MIN_LENGTH - 1))     # or an escape in encoded JSON
# Identifiers by position, so a request URL is masked even when its identifier was never registered.
_ID_IN_URL = re.compile(r"(?i)(/accounts/)(?!accountNumbers\b|list\b|\[redacted\])[^/?#\s\"']+"
                        r"|(/orders/)(?=[^/?#\s\"']*\d)[^/?#\s\"']+"
                        r"|\b((?:client_order_id|account_id|pagination_key)=)[^&\s\"']+")


def register(*values, orders=False) -> None:
    """Remember identifiers and tokens to mask. Only order ids (``orders``) are bounded; they never push out others."""
    global _searched, _order_parts
    values = [str(value).lower() for value in values if value is not None and len(str(value)) >= _MIN_LENGTH]
    with _lock:
        for value in values:
            if not orders:
                known = value in _accounts
                _accounts.add(value)
            elif (word := _WORD.fullmatch(value)) and word[2]:
                known = True        # not one of the searched values
                _orders[value] = None
                _orders.move_to_end(value)
                _order_parts = max(_order_parts, len(re.split("[_-]", value)))
            else:
                known = value in _odd_orders
                _odd_orders[value] = None
                _odd_orders.move_to_end(value)
            if not known:
                _searched = None
        while len(_orders) > MAX_ORDER_IDS:
            _orders.popitem(last=False)
        while len(_odd_orders) > MAX_ORDER_IDS:
            _odd_orders.popitem(last=False)
            _searched = None


def clear() -> None:
    """Test hook."""
    global _searched, _order_parts
    with _lock:
        _accounts.clear()
        _orders.clear()
        _odd_orders.clear()
        _searched, _order_parts = None, 1


def _mask_searched(text: str, figures: bool) -> str:
    """Mask accounts, tokens and odd order ids anywhere. ``figures`` keeps ordinary figures: a number is an identifier
    only as a whole number that is long enough, not as a part of a longer or decimal one. A comma may separate two."""
    global _searched
    with _lock:
        if _searched is None:
            _searched = tuple(sorted(_accounts | set(_odd_orders), key=len, reverse=True))
        known = _searched
    lowered = text.lower()
    parts = []
    for value in known:
        if value not in lowered:        # far cheaper than one pattern of all of them
            continue
        if not (figures and value.isdecimal()):
            parts.append(re.escape(value))
        elif len(value) >= _MIN_DIGITS:
            parts.append(rf"(?<!\d)(?<!\d\.){value}(?!\.?\d)")
    return re.sub("|".join(parts), MASK, text, flags=re.IGNORECASE) if parts else text


def _is_order(word: str, digits: int) -> bool:
    return word in _orders and (not word.isdecimal() or len(word) >= digits)


def _has_order(word: str, digits: int) -> bool:
    """Whether a word is an order id or contains one, joined to something else by - or _ or as a run of digits."""
    if _is_order(word, digits) or any(run in _orders for run in re.findall(rf"\d{{{digits},}}", word)):
        return True
    pieces = re.split("([_-])", word)       # parts at even positions, separators in between
    return len(pieces) > 1 and any(_is_order("".join(pieces[start:end]), digits)
                                   for start in range(0, len(pieces), 2)
                                   for end in range(start + 1, min(len(pieces), start + 2 * _order_parts) + 1, 2))


def _mask_orders(text: str, figures: bool) -> str:
    digits = _MIN_DIGITS if figures else _MIN_LENGTH

    def replace(match):
        word = match[2]
        if word is None or not _has_order(word.lower(), digits):
            return match[0]
        decimal = figures and word.isdecimal() and (re.match(r"\.\d", text[match.end():match.end() + 2])
                                                    or re.search(r"\d\.$", text[max(0, match.start() - 2):match.start()]))
        return match[0] if decimal else MASK
    return _WORD.sub(replace, text) if _orders else text


def redact_known(text: str) -> str:
    """Mask broker identifiers and tokens in text for a model, and leave every other figure as it is."""
    return _mask_orders(_mask_searched(text, True), True)


def redact_number(value):
    """A JSON number that is a broker account number or order id is masked; any other value comes back unchanged."""
    if type(value) is int and len(digits := str(abs(value))) >= _MIN_DIGITS and (digits in _accounts or digits in _orders):
        return MASK
    return value


def redact_ids(text: str) -> str:
    """Mask broker identifiers only: cheap enough for a log filter (no settings are read)."""
    text = _mask_orders(_mask_searched(text, False), False)
    return _ID_IN_URL.sub(lambda m: next(group for group in m.groups() if group) + MASK, text)


def redact(text) -> str:
    """For every brokerage error and log line: broker identifiers, credentials and personal data."""
    return redact_personal(redact_ids(str(text)))


class _IdFilter(logging.Filter):
    """The HTTP client logs each request URL at INFO, and broker URLs carry account and order identifiers. Credentials
    in a recognizable format (a bearer header) are masked as well."""

    def filter(self, record):
        message = record.getMessage()
        safe = _CREDENTIAL.sub(MASK, redact_ids(message))
        if safe != message:
            record.msg, record.args = safe, None
        return True


_id_filter = _IdFilter()


def guard_http_logs() -> None:
    logging.getLogger("httpx2").addFilter(_id_filter)      # adding the same filter twice has no effect
