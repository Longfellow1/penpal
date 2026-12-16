import re
from dataclasses import dataclass


@dataclass
class Detection:
    pattern_name: str
    start: int
    end: int
    replacement: str = "***"


def valid_id_card(number: str) -> bool:
    """GB 11643-1999 check digit (weights 7 9 10 5 8 4 2 1 6 3 7 9 10 5 8 4 2)."""
    if len(number) != 18 or not number[:17].isdigit():
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    total = sum(int(c) * w for c, w in zip(number[:17], weights))
    return "10X98765432"[total % 11] == number[17].upper()


def luhn_valid(number: str) -> bool:
    if not number.isdigit():
        return False
    total = 0
    for i, ch in enumerate(reversed(number)):
        d = int(ch)
        if i % 2 == 1:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
    return total % 10 == 0


def enough_digits(number: str) -> bool:
    return sum(c.isdigit() for c in number) >= 5


def card_number_valid(number: str) -> bool:
    """16-19 digits once spaces / dashes are removed, and the Luhn check holds."""
    digits = number.replace(" ", "").replace("-", "")
    return 16 <= len(digits) <= 19 and luhn_valid(digits)


# A match is redacted only if its checksum holds: keeps timestamps / order ids out of the net.
VALIDATORS = {"id_card": valid_id_card, "bank_card": card_number_valid, "passport_context": enough_digits}
REPLACEMENTS = {
    "id_card": "[ID_CARD]",
    "bank_card": "[BANK_CARD]",
    "passport": "[PASSPORT]",
    "passport_context": "[PASSPORT]",
}

# Document numbers sit inside code-like text (shas, UUIDs, identifiers, "#D1234567" colours), so a
# neighbouring letter, digit, "_" or "-" means "part of a longer token". \b is useless next to CJK.
_DOC_BEFORE = r"(?<![A-Za-z0-9_#-])"
# "(?!\.[A-Za-z0-9])": a dot followed by more text is a version or a file name ("…S12345678.pdf"), while
# a sentence-ending dot is followed by a space or nothing.
_DOC_AFTER = r"(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9])"
# Formats specific enough to redact on sight; uppercase only, so lowercase git shas never qualify.
# CN passport E+8 / E+letter+7, old G+8, service/diplomatic P/S/D+7-8; HK/Macau permit C+8 /
# C+letter+7; home-return permit H/M+8-10.
_DOC_NUMBER = r"(?:E\d{8}|E[A-Z]\d{7}|G\d{8}|[PSD]\d{7,8}|C\d{8}|C[A-Z]\d{7}|[HM]\d{8,10})"
# Taiwan compatriot permits and foreign passports have no distinctive shape: only a nearby keyword
# makes a 6-12 character alphanumeric (with >= 5 digits, see VALIDATORS) a document number.
_DOC_KEYWORD = (
    r"(?i:(?:护照|護照|通行证|台胞证|回乡证|旅行证)(?:号码|號碼|号|號)?|证件号码?"
    r"|passport(?:\s*(?:no\.?|number|#))?|travel\s+document(?:\s*(?:no\.?|number))?)"
)
_DOC_LINK = r"(?:[\s:：#＃=]|是|为|為|(?i:is)\b){0,4}"

# Unicode letters for email local parts (Latin with accents, Greek, Cyrillic). CJK is left out on
# purpose: "邮箱是alice@x.com" must keep "邮箱是" readable.
EMAIL_LOCAL_CHARS = r"A-Za-z0-9_.+\-À-ɏͰ-ϿЀ-ӿ"

# Secret values: a quoted string, or a run up to whitespace. Shared by the key=value rules.
_SECRET_VALUE = r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s"']+)"""
_SECRET_KEYWORDS = (
    r"(?:api[_-]?key|access[_-]?key|secret(?:[_-]?key)?|client[_-]?secret|"
    r"(?:access|refresh|auth|id)[_-]?token|token|password|passwd|pwd)"
)
# Variable names that hold credentials (AWS_SECRET_ACCESS_KEY, DB_PASSWORD, github_token): the name stays,
# the value goes. Names that hold a limit, a count or a location are left alone (MAX_TOKENS,
# PASSWORD_FILE_PATH, token_count). Case-insensitive, like the rest of the key = value rules.
_ENV_NOT_SECRET = (
    r"(?![A-Z0-9_]*(?:TOKENS|_COUNT|_LIMIT|_SIZE|_LEN|_LENGTH|_TTL|_TIMEOUT|_FILE|_PATH|_DIR|_URL|"
    r"_ENDPOINT|_EXPIR[A-Z]*|_NAME|_TYPE|_HEADER|_MIN|_MAX)\b)"
)
_ENV_SECRET = (
    r"(?i)\b" + _ENV_NOT_SECRET + r"[A-Z][A-Z0-9_]*(?:SECRET|TOKEN|PASSWORD|PASSWD|API_?KEY|ACCESS_KEY|"
    r"PRIVATE_KEY|CREDENTIALS?)[A-Z0-9_]*\s*[:=]\s*(?P<val>" + _SECRET_VALUE + r")"
)
# Vendor tokens with a fixed prefix: GitHub (gho_/ghu_/ghs_/ghr_), Slack (xox?-, xapp-), Stripe
# secret/restricted/publishable keys, Google API keys, GitLab, npm, Hugging Face, AWS temporary keys,
# Tavily (tvly-, tvly-dev-) and as_sk_ keys. The left edge is "no ASCII word character before", not \b,
# so a key typed straight after Chinese text (密钥tvly-...) is still caught.
_VENDOR_TOKEN = (
    r"(?<![A-Za-z0-9_])(?:tvly-(?:dev-|prod-)?[A-Za-z0-9]{16,}|as_sk_[A-Za-z0-9]{16,}|gh[ousr]_[A-Za-z0-9]{30,}|xox[abeprs]-[A-Za-z0-9-]{10,}|xapp-[A-Za-z0-9-]{10,}|"
    r"(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}|AIza[0-9A-Za-z_-]{35}|glpat-[0-9A-Za-z_-]{20,}|"
    r"npm_[A-Za-z0-9]{36}|hf_[A-Za-z0-9]{30,}|ASIA[0-9A-Z]{16})(?![A-Za-z0-9_-])"
)
# Passwords on a command line: mysql -pSECRET, --password SECRET, curl -u user:SECRET, sshpass -p SECRET.
_CLI_PASSWORD = (
    r"(?:\b(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)\b[^\n]*?\s-p(?P<val>[^\s-]\S*)"
    r"|--password[ \t]+(?P<val2>[^\s-]\S*)"
    r"|\bcurl\b[^\n]*?\s(?:-u|--user)[ \t]+[^\s:]+:(?P<val3>\S+)"
    r"|\bsshpass[ \t]+-p[ \t]*(?P<val4>\S+))"
)
# user:password@host in any URL (postgres://, https://, redis://). The host stays readable.
_URL_USERINFO = r"(?<=//)[^/\s:@\[\]]+:[^@\s/]+(?=@)"
_BASIC_AUTH = (
    r"(?i:authorization)\s*:\s*(?i:basic)\s+(?P<val>[A-Za-z0-9+/]{8,}={0,2})"
    r"|\bBasic[ \t]+(?P<val2>(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{16,}={0,2})"
)
_URL_SECRET_PARAMS = (
    r"(?:token|key|secret|password|access_token|refresh_token|id_token|client_secret|api_?key|"
    r"code|sig|signature|X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|"
    r"X-Goog-Signature|X-Goog-Credential)"
)
# Private key blocks: PEM ("-----BEGIN RSA PRIVATE KEY-----") and PGP ("-----BEGIN PGP PRIVATE KEY BLOCK-----").
PRIVATE_KEY_HEADER = r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----"

# Compiled patterns
PATTERNS: dict[str, re.Pattern] = {
    "email": re.compile(r"[" + EMAIL_LOCAL_CHARS + r"]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+"),
    # Mainland mobile numbers, with an optional +86 / 0086 prefix and space / dash grouping (3-4-4).
    "phone_cn": re.compile(r"(?<!\d)(?:(?:\+|00)86[ -]?)?1[3-9]\d(?:[ -]?\d{4}){2}(?!\d)"),
    # \b never matches next to CJK (CJK counts as \w), so use digit lookarounds like phone_cn.
    "id_card": re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    # Card numbers: a 16-19 digit run, or groups of four split by spaces / dashes (checked with Luhn).
    "bank_card": re.compile(r"(?<![\d-])(?:\d{16,19}|\d{4}(?:[ -]\d{4}){3}(?:[ -]?\d{1,3})?)(?![\d-])"),
    "passport": re.compile(_DOC_BEFORE + _DOC_NUMBER + _DOC_AFTER),
    # Only the "num" group is redacted, so the keyword stays readable: "护照号是[PASSPORT]".
    "passport_context": re.compile(_DOC_KEYWORD + _DOC_LINK + r"(?P<num>[A-Za-z0-9]{6,12})" + _DOC_AFTER),
    # key = value and "key": "value" (JSON / YAML / Python dicts); the whole pair is redacted.
    # A keyword inside a longer name (DB_PASSWORD) is env_secret's, which keeps the name readable.
    "api_key": re.compile(r"(?i)(?<![A-Za-z0-9_])" + _SECRET_KEYWORDS + r"""["']?\s*[:=]\s*""" + _SECRET_VALUE),
    "env_secret": re.compile(_ENV_SECRET),
    "bearer_token": re.compile(r"(?i)bearer\s+[A-Za-z0-9\-._~+/]+=*"),
    "basic_auth": re.compile(_BASIC_AUTH),
    "jwt": re.compile(r"eyJ[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+\.[A-Za-z0-9\-_]+"),
    "aws_key": re.compile(r"AKIA[0-9A-Z]{16}"),
    "url_token": re.compile(r"[?&]" + _URL_SECRET_PARAMS + r"=[^&\s#]+"),
    "url_userinfo": re.compile(_URL_USERINFO),
    "cli_password": re.compile(_CLI_PASSWORD),
    "private_key": re.compile(PRIVATE_KEY_HEADER),
    # Enhanced patterns for high-severity secrets
    "uuid_v4": re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"),
    "openai_key": re.compile(r"(?i)sk-[A-Za-z0-9_-]{15,}"),
    "github_pat": re.compile(r"\b(ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{35,})\b"),
    "slack_token": re.compile(r"\bxox[abpr]-[A-Za-z0-9_-]{10,}\b"),
    "vendor_token": re.compile(_VENDOR_TOKEN),
}

# Personal details in forms, tickets and bookings: name, birth date, order / booking number, phone.
# Query-time only (see desensitizer.redact_personal): capture keeps them so the user's own search still
# finds "the order with the hotel", but no Host receives them in clear. Only the "num" group is replaced,
# so the label stays readable: "姓名：[NAME]", "Order No. [ORDER_NO]".
_FIELD_LINK = r"(?:[ \t]*[:：=＝][ \t]*)"
_LOOSE_LINK = r"(?:[\s:：#＃=＝]|是|为|為|(?i:is)\b){0,4}"
_NAME_KEYWORD = (
    r"(?:(?:申请人|旅客|乘客|入住人|住客|持卡人)?姓名|收件人|收货人|联系人|持卡人"
    r"|(?i:full\s+name|surname|family\s+name|given\s+names?|first\s+name|last\s+name"
    r"|passenger(?:'s)?\s+name|guest\s+name|applicant(?:'s)?\s+name|name\s+of\s+applicant|cardholder(?:\s+name)?))"
)
# A CJK name stops at the next CJK-free character; a Latin name is one to four capitalised words.
_NAME_VALUE = (
    r"(?P<num>[\u4e00-\u9fff]{2,4}(?:[·•][\u4e00-\u9fff]{1,8})?(?![\u4e00-\u9fff])"
    r"|(?:[A-Z][A-Za-z'\-]+|[A-Z]{2,})"
    # A next capitalised word that starts the following label ("Given names:") is not part of the name.
    r"(?:[ ,/]+(?![A-Z][A-Za-z'\-]*(?:\s+[A-Za-z]+)?\s*[:：])[A-Z][A-Za-z'\-]+){0,3}(?![A-Za-z]))"
)
_BIRTH_KEYWORD = (
    r"(?:出生日期|出生年月日?|生日|(?i:date\s+of\s+birth|birth\s*date|birthday)|(?<![A-Za-z])(?:DOB|D\.O\.B\.?))"
)
_MONTHS = r"(?i:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_BIRTH_VALUE = (
    r"(?P<num>(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*日?"
    r"|\d{1,2}[-/.]\d{1,2}[-/.](?:19|20)\d{2}"
    r"|\d{1,2}\s+" + _MONTHS + r"\s+(?:19|20)\d{2}"
    r"|" + _MONTHS + r"\s+\d{1,2},?\s+(?:19|20)\d{2})"
)
_ORDER_KEYWORD = (
    r"(?:订单(?:号码|编号|号)|预[订定](?:号|编号|码)|确认(?:号|码)|取票(?:号|码)|运单号|快递单号|票号"
    r"|(?i:order\s*(?:no\.?|number|id|#)|booking\s*(?:no\.?|number|ref(?:erence)?|code|id)"
    r"|confirmation\s*(?:no\.?|number|code)|reservation\s*(?:no\.?|number|code)|tracking\s*(?:no\.?|number)"
    r"|e-?ticket\s*(?:no\.?|number))|(?<![A-Za-z])PNR(?![A-Za-z]))"
)
_ORDER_VALUE = r"(?P<num>[A-Za-z0-9][A-Za-z0-9-]{4,39})(?![A-Za-z0-9_-])"


def order_value(value: str) -> bool:
    """A booking code (ABC123, 6 capitals) or an order number; plain words ("pending") stay."""
    bare = value.replace("-", "")
    return any(c.isdigit() for c in bare) or (bare.isalpha() and bare.isupper() and 5 <= len(bare) <= 8)


PERSONAL_PATTERNS: dict[str, re.Pattern] = {
    "person_name": re.compile(_NAME_KEYWORD + _FIELD_LINK + _NAME_VALUE),
    "birth_date": re.compile(_BIRTH_KEYWORD + _LOOSE_LINK + _BIRTH_VALUE),
    "order_number": re.compile(_ORDER_KEYWORD + _LOOSE_LINK + _ORDER_VALUE),
    # Mainland mobile numbers as a whole token: no letter or digit on either side (shas, ids stay).
    "phone_cn": re.compile(r"(?<![A-Za-z0-9])(?:(?:\+|00)86[ -]?)?1[3-9]\d(?:[ -]?\d{4}){2}(?![A-Za-z0-9])"),
}
PERSONAL_VALIDATORS = {"order_number": order_value}
PERSONAL_REPLACEMENTS = {
    "person_name": "[NAME]",
    "birth_date": "[BIRTH_DATE]",
    "order_number": "[ORDER_NO]",
    "phone_cn": "[PHONE]",
}

# Named groups that hold the part to redact; the rest of the match (a key name, a command) stays.
_VALUE_GROUPS = ("num", "val", "val2", "val3", "val4")


def _redaction_span(m: re.Match) -> tuple[int, int]:
    for name in _VALUE_GROUPS:
        if name in m.re.groupindex and m.group(name) is not None:
            return m.span(name)
    return m.span()


def detect(text: str, enabled: dict[str, bool] | None = None) -> list[Detection]:
    """Return list of detections in text."""
    return _detect(text, PATTERNS, VALIDATORS, REPLACEMENTS, enabled)


def detect_personal(text: str, phones: bool = True) -> list[Detection]:
    """Names, birth dates and order numbers next to their label, plus mainland mobile numbers."""
    return _detect(text, PERSONAL_PATTERNS, PERSONAL_VALIDATORS, PERSONAL_REPLACEMENTS, {"phone_cn": phones})


def _detect(text: str, patterns: dict[str, re.Pattern], validators: dict, replacements: dict[str, str],
            enabled: dict[str, bool] | None) -> list[Detection]:
    results = []
    for name, pattern in patterns.items():
        if enabled and not enabled.get(name, True):
            continue
        check = validators.get(name)
        for m in pattern.finditer(text):
            start, end = _redaction_span(m)
            if check is not None and not check(text[start:end]):
                continue
            results.append(
                Detection(pattern_name=name, start=start, end=end, replacement=replacements.get(name, "***"))
            )
    # Sort by start position, remove overlaps
    results.sort(key=lambda d: d.start)
    merged = []
    for d in results:
        if merged and d.start < merged[-1].end:
            if d.end > merged[-1].end:
                merged[-1] = Detection(merged[-1].pattern_name, merged[-1].start, d.end, merged[-1].replacement)
        else:
            merged.append(d)
    return merged


def has_sensitive_content(text: str) -> bool:
    return bool(detect(text))
