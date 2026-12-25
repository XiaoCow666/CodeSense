"""Conservative C++ token comparison for guided exercises, without executing student code."""
import re

_TOKEN = re.compile(
    r'(?P<raw>(?:u8|[uUL])?R"(?P<delimiter>[^()\s\\]{0,16})\([\s\S]*?\)(?P=delimiter)")'
    r'|(?P<literal>(?:u8|[uUL])?(?:"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'))'
    r'|(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)'
    r"|(?P<number>(?:\d|\.\d)(?:[eEpP][+-]|[\w.]|'\w)*)"
    r'|(?P<word>\w+)|(?P<operator><=>|>>=|<<=|->\*|\.\.\.|::|\.\*|->|\+\+|--|&&|\|\||<<|>>|[=!<>+\-*/%&|^]=)'
    r'|(?P<other>\S)'
)


def code_spans(code):
    """Keep source offsets so fallback mutations can leave comments and literals intact."""
    return (match for match in _TOKEN.finditer(code) if match.lastgroup != "comment")


def code_tokens(code):
    return tuple(match.group() for match in code_spans(code))


def broken_decimal(code):
    tokens = code_tokens(code)
    return any(
        left.isdigit() and (right == "." or re.fullmatch(r"\.\d+", right))
        for left, right in zip(tokens, tokens[1:])
    )


def same_code(left, right):
    """Only tolerate formatting. Keep comments, raw strings and directives conservative."""
    if left.strip() == right.strip():
        return True
    if any(marker in text for text in (left, right) for marker in ('R"', '#', '\\\n', '//', '/*')):
        return False
    return code_tokens(left) == code_tokens(right)


def changed_literal_spacing(left, right):
    """Different whitespace inside an otherwise identical quoted value changes output."""
    a, b = code_tokens(left), code_tokens(right)
    return (a != b and len(a) == len(b) and all(
        x == y or (x.startswith(('"', "'")) and ''.join(x.split()) == ''.join(y.split()))
        for x, y in zip(a, b)
    ))


def without_comments(text):
    return _TOKEN.sub(lambda m: " " if m.lastgroup == "comment" else m.group(), text)


def comparison_key(text):
    """Swap simple operands only in standalone conditions, never expressions with effects."""
    tokens = list(code_tokens(text))
    for i in range(1, len(tokens) - 1):
        if tokens[i] not in (">", ">="):
            continue
        if (i > 1 and tokens[i-2] not in ("(", ";", "&&", "||")) or (
            i + 2 < len(tokens) and tokens[i+2] not in (")", ";", "&&", "||")
        ):
            continue
        if all(re.fullmatch(r"[a-zA-Z_]\w*|\d+", t) for t in (tokens[i-1], tokens[i+1])):
            tokens[i-1], tokens[i+1] = tokens[i+1], tokens[i-1]
            tokens[i] = "<" if tokens[i] == ">" else "<="
    return tuple(tokens)


def check_fill_syntax(reference, expected, submitted):
    """Check a replacement only when the full exercise gives it a unique location."""
    if not expected or reference.count(expected) != 1:
        return None
    return check_submission_syntax(reference.replace(expected, submitted, 1), reference)


def check_submission_syntax(code, reference):
    """Only check complete programs. Restrict preprocessing to the trusted exercise headers."""
    from utils.sandbox_runner import check_cpp_syntax

    if not re.search(r"\bmain\s*\(", without_comments(code)):
        return None
    directives = re.findall(r"(?m)^\s*#.*$", code)
    allowed = {line.strip() for line in re.findall(r"(?m)^\s*#.*$", reference)}
    if any(line.strip() not in allowed for line in directives):
        return None
    if "\\\n" in code or "\\\r\n" in code:
        return None
    return check_cpp_syntax(code)


def matches_reference(fragment, reference):
    """Compare contiguous tokens, allowing the same safe comparison reversals as review."""
    expected = comparison_key(fragment)
    actual = comparison_key(reference)
    if not expected:
        return False
    size = len(expected)
    return any(actual[index:index + size] == expected for index in range(len(actual) - size + 1))
