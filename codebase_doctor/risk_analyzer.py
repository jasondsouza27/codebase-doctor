"""
Rule-based static risk checks.

Python files are checked on their AST. C/C++/Arduino, JavaScript/TypeScript, shell and SQL
files are checked with regular expressions after comments (and, where it matters, string
contents) have been blanked out. The rules look at one file at a time and do no data-flow
analysis across functions, so a finding is a prompt to look, not proof of a defect.
"""

import ast
import re
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple, Union

from codebase_doctor.models import RiskCategory, RiskItem, RiskSeverity


class Rule(NamedTuple):
    category: RiskCategory
    severity: RiskSeverity
    title: str
    remediation: str


RULES: Dict[str, Rule] = {
    "secret": Rule(
        RiskCategory.SECURITY, RiskSeverity.CRITICAL, "Hardcoded Secret or Token",
        "Use environment variables or a secret manager (e.g. os.getenv / process.env).",
    ),
    "sql-injection": Rule(
        RiskCategory.SECURITY, RiskSeverity.CRITICAL, "SQL Injection Vulnerability",
        "Use parameterized queries / prepared statements instead of string interpolation.",
    ),
    "pickle": Rule(
        RiskCategory.SECURITY, RiskSeverity.CRITICAL, "Insecure Deserialization (Pickle)",
        "Use a data-only format such as JSON for untrusted input.",
    ),
    "os-system": Rule(
        RiskCategory.SECURITY, RiskSeverity.CRITICAL, "Command Injection (os.system)",
        "Use subprocess.run with shell=False and pass arguments as a list.",
    ),
    "py-random": Rule(
        RiskCategory.SECURITY, RiskSeverity.HIGH, "Insecure Cryptographic Randomness",
        "Use the secrets module (e.g. secrets.token_hex() or secrets.choice()).",
    ),
    "js-random": Rule(
        RiskCategory.SECURITY, RiskSeverity.HIGH, "Insecure Cryptographic Randomness",
        "Use crypto.randomBytes() or crypto.getRandomValues().",
    ),
    "c-random": Rule(
        RiskCategory.SECURITY, RiskSeverity.HIGH, "Insecure Cryptographic Randomness",
        "Use a hardware or OS random source (e.g. esp_random() on ESP32, OpenSSL RAND_bytes).",
    ),
    "silent-except": Rule(
        RiskCategory.ERROR_HANDLING, RiskSeverity.MEDIUM, "Silent Exception Suppression",
        "Catch specific exceptions and log the error.",
    ),
    "mutable-default": Rule(
        RiskCategory.REGRESSION, RiskSeverity.MEDIUM, "Mutable Default Argument",
        "Use None as the default and create the object inside the function.",
    ),
    "float-money": Rule(
        RiskCategory.BUSINESS_LOGIC, RiskSeverity.HIGH, "Currency Conversion Float Precision Risk",
        "Use integer cents or a decimal type (decimal.Decimal, BigDecimal).",
    ),
    "refund-bounds": Rule(
        RiskCategory.BUSINESS_LOGIC, RiskSeverity.HIGH, "Refund Calculation Boundary Check Missing",
        "Check that the refund amount is no larger than the remaining balance before processing.",
    ),
    "payment-status": Rule(
        RiskCategory.CONCURRENCY, RiskSeverity.MEDIUM, "Payment Status Synchronization Risk",
        "Record an explicit failure status when the payment call raises.",
    ),
    "unbounded-buffer": Rule(
        RiskCategory.MEMORY_SAFETY, RiskSeverity.CRITICAL, "Unbounded Buffer Operation / Buffer Overflow",
        "Use a bounded alternative (e.g. snprintf, fgets) and check the destination size.",
    ),
    "blocking-delay": Rule(
        RiskCategory.HARDWARE_IOT, RiskSeverity.HIGH, "Blocking Hardware Delay",
        "Replace the blocking delay() with a non-blocking millis() timer.",
    ),
    "serial-wait": Rule(
        RiskCategory.HARDWARE_IOT, RiskSeverity.MEDIUM, "Unbounded Serial Port Connection Wait",
        "Add a timeout so the firmware boots without a USB connection.",
    ),
    "js-eval": Rule(
        RiskCategory.SECURITY, RiskSeverity.CRITICAL, "Arbitrary Code Execution (eval)",
        "Avoid eval(); use JSON.parse() or a dedicated parser.",
    ),
    "js-exec": Rule(
        RiskCategory.SECURITY, RiskSeverity.CRITICAL, "Command Injection (child_process.exec)",
        "Use execFile or spawn with an argument array.",
    ),
    "shell-rm": Rule(
        RiskCategory.SECURITY, RiskSeverity.HIGH, "Destructive Shell Variable Expansion Risk",
        "Quote the variable and fail when it is empty (e.g. \"${VAR:?}\").",
    ),
    "shell-eval": Rule(
        RiskCategory.SECURITY, RiskSeverity.HIGH, "Command Injection via eval",
        "Avoid eval in shell scripts; invoke commands directly.",
    ),
    "sql-password": Rule(
        RiskCategory.SECURITY, RiskSeverity.HIGH, "Plaintext Password Storage Risk",
        "Store salted hashes (e.g. bcrypt or argon2id), never plain passwords.",
    ),
}


# --- vocabulary, always matched against whole words of an identifier or path ---------------

FINANCE_PATH_WORDS = frozenset({"payment", "order", "invoice", "refund", "billing"})
MONEY_WORDS = frozenset({
    "currency", "amount", "amt", "price", "fee", "tax", "rate", "cents", "payment", "total", "subtotal",
    "cost", "balance", "discount", "refund", "charge", "usd", "eur", "gbp",
})
AMOUNT_WORDS = frozenset({"amount", "amt", "total", "cents", "price", "sum", "balance"})
REFUND_WORDS = frozenset({"refund", "reversal", "chargeback"})
FAILURE_WORDS = frozenset({"failed", "failure", "error", "declined", "rejected"})
SENSITIVE_WORDS = frozenset({"token", "secret", "auth", "session", "password", "passwd", "nonce", "salt", "otp", "csrf"})
# "key" alone is usually a dict, sort or React key, so it needs one of these beside it.
KEY_QUALIFIERS = frozenset({"api", "access", "private", "encryption", "crypto", "signing", "aes", "hmac"})
CREATION_VERBS = frozenset({"generate", "gen", "create", "make", "new", "build", "random"})

_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")


def _words(text: str) -> Set[str]:
    """Lower-case words of snake_case, kebab-case and camelCase text, plus their singulars."""
    found = {w.lower() for w in _WORD.findall(text)}
    return found | {w[:-1] for w in found if w.endswith("s")}


def _mentions(text: str, vocabulary: FrozenSet[str]) -> bool:
    return not vocabulary.isdisjoint(_words(text))


def _is_sensitive(name: str) -> bool:
    words = _words(name)
    return not SENSITIVE_WORDS.isdisjoint(words) or ("key" in words and not KEY_QUALIFIERS.isdisjoint(words))


# --- comment and string masking for the regex rules -----------------------------------------

PYTHON_EXTS = {".py", ".pyw"}
C_EXTS = {".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx", ".ino"}
JS_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
SHELL_EXTS = {".sh", ".bash", ".zsh", ".ps1"}
OTHER_CODE_EXTS = {".java", ".kt", ".scala", ".go", ".rs", ".cs", ".php", ".vue", ".svelte"}

_STRINGS = r""""(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'"""
_C_LIKE = re.compile(r"//[^\n]*|/\*.*?\*/|" + _STRINGS + r"|`(?:\\.|[^`\\])*`|\\.", re.DOTALL)
_PYTHON = re.compile(
    r'#[^\n]*|"""(?:[^"\\]|\\.|"(?!""))*"""|' + r"'''(?:[^'\\]|\\.|'(?!''))*'''|" + _STRINGS, re.DOTALL
)
_HASH = re.compile(r"(?<![^\s;])#[^\n]*|" + _STRINGS)
_SQL = re.compile(r"--[^\n]*|/\*.*?\*/|" + _STRINGS, re.DOTALL)
_MASKS = {
    **dict.fromkeys(C_EXTS | JS_EXTS | OTHER_CODE_EXTS, _C_LIKE),
    **dict.fromkeys(PYTHON_EXTS, _PYTHON),
    **dict.fromkeys(SHELL_EXTS | {".rb", ".yaml", ".yml", ".toml"}, _HASH),
    ".sql": _SQL,
}


def _blank(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


class _Source:
    """A file's text plus two same-length copies, so offsets and line numbers agree in all three."""

    def __init__(self, text: str, ext: str):
        self.raw = text
        self.code = text  # comments blanked
        self.bare = text  # comments and string contents blanked
        mask = _MASKS.get(ext)
        if mask:
            self.code = mask.sub(lambda m: m[0] if m[0][0] in "\"'`\\" else _blank(m[0]), text)
            self.bare = mask.sub(self._blank_string, self.code)

    @staticmethod
    def _blank_string(match: "re.Match[str]") -> str:
        text = match[0]
        if text[0] == "\\":
            return text
        if text[0] != "`":
            return text[0] + _blank(text[1:-1]) + text[-1]
        # Keep the code inside ${...} of a template literal.
        parts = re.split(r"(\$\{[^}]*\})", text[1:-1])
        return "`" + "".join(p if i % 2 else _blank(p) for i, p in enumerate(parts)) + "`"

    def line_of(self, offset: int) -> int:
        return self.raw.count("\n", 0, offset) + 1


def _block_after(text: str, offset: int) -> Tuple[int, int]:
    """Span of the {...} block that starts at or right after offset; empty if there is none."""
    start = re.compile(r"\s*\{").match(text, offset)
    if not start:
        return offset, offset
    depth = 0
    for i in range(start.end() - 1, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return start.end(), i
    return start.end(), len(text)


# --- regex rules -----------------------------------------------------------------------------

_SECRET = re.compile(
    r"""(?i)(?:api[_-]?key|secret|token|password)['"]?\s*(?::=|[:=])\s*(['"])(?P<value>[a-z0-9_\-]{8,})\1"""
)
_PLACEHOLDER = re.compile(r"(?i)placeholder|example|change[_-]?me|dummy|redacted|x{4,}|^your|^<")
_SECRET_NAME_WORDS = frozenset({"key", "secret", "token", "password"})

_SQL_VERB = r"\s*(?:SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s"
_SQL_INJECTION = re.compile(
    r"(?is)\b(?:execute|query)\w*\s*\(\s*(?:"
    r"(?:f|rf|fr)(?P<q>\"{3}|'{3}|\"|')" + _SQL_VERB + r"(?:(?!(?P=q)).)*?(?<!\{)\{(?!\{)"  # f"... {x}"
    r"|`" + _SQL_VERB + r"[^`]*?\$\{"  # `... ${x}`
    r"|(?P<c>[\"'])" + _SQL_VERB + r"(?:(?!(?P=c)).)*(?P=c)\s*\+\s*[a-z_$]"  # "..." + x
    r")"
)

_FLOAT_MATH = re.compile(r"[*/+\-]\s*\d+\.\d+|(?<![\w.])\d+\.\d+[fF]?\s*[*/+\-]")
_ORDERING = r"(?:<=|>=|\s[<>]\s)"
_AMOUNT_COMPARISON = re.compile(rf"([\w.$]+)[\])]*\s*{_ORDERING}\s*([\w.$]+)|([\w.$]+)\.compareTo\s*\(|\bmin\s*\(([^)]*)")

_COMMAND_START = r"(?:^|[;&|({]|\b(?:sudo|then|do|else)\s)\s*"
_SHELL_RM = re.compile(
    _COMMAND_START + r"rm\s+-(?=\w*[rR])(?=\w*f)\w+\s+(?:--\s+)?(?P<quote>\"?)\$(?:\w+|\{\w+\})(?P<rest>\"?/)?",
    re.MULTILINE,
)
_SHELL_EVAL = re.compile(_COMMAND_START + r"eval\s+[\"']?\$(?!\()", re.MULTILINE)
_SHELL_NOUNSET = re.compile(r"^\s*set\s+(?:-\w*u|-o\s+nounset)", re.MULTILINE)


def _receiving_name(prefix: str) -> str:
    """Name that receives the expression following prefix: 'const token = f(' gives 'token'."""
    assigned = re.findall(r"([\w$]+)['\"]?\s*(?::\s*[\w<>\[\]]+\s*)?[=:](?![=>])", prefix)
    called = re.findall(r"([\w$]+)\s*\(", prefix)
    return (assigned or called or [""])[-1]


class RiskAnalyzer:
    """Runs every rule that applies to a file's language."""

    def analyze_file(self, file_path: str, source_code: str) -> List[RiskItem]:
        """Returns the findings for one file in line order, at most one per rule and line."""
        ext = Path(file_path).suffix.lower()
        src = _Source(source_code, ext)
        is_finance = _mentions(file_path, FINANCE_PATH_WORDS)

        findings = [self._secrets(src), self._sql_injection(src)]
        if ext in PYTHON_EXTS:
            findings.append(self._python(source_code, is_finance))
        elif ext in C_EXTS:
            findings.append(self._c_and_arduino(src, file_path))
        elif ext in JS_EXTS:
            findings.append(self._javascript(src))
        elif ext in SHELL_EXTS:
            findings.append(self._shell(src))
        elif ext == ".sql":
            findings.append(self._sql_schema(src))
        if is_finance and ext in C_EXTS | JS_EXTS | OTHER_CODE_EXTS:
            findings.append(self._finance_text(src))

        unique: Dict[Tuple[str, int], RiskItem] = {}
        for group in findings:
            for f in group:
                rule = RULES[f.rule]
                unique.setdefault((rule.title, f.line), RiskItem(
                    category=rule.category,
                    severity=rule.severity,
                    title=rule.title,
                    description=f.description,
                    file_path=file_path,
                    line_number=f.line,
                    affected_symbol=f.symbol,
                    remediation=rule.remediation,
                ))
        return sorted(unique.values(), key=lambda r: r.line_number)

    @staticmethod
    def _python(source_code: str, is_finance: bool) -> Iterable["_Finding"]:
        try:
            tree = ast.parse(source_code)
        except (SyntaxError, ValueError):
            return []
        return _PythonRules(tree, is_finance).run()

    @staticmethod
    def _secrets(src: _Source) -> Iterator["_Finding"]:
        # Comments are searched on purpose: a commented-out credential is still in the repo.
        for m in _SECRET.finditer(src.raw):
            value = m["value"]
            is_a_name = value.replace("_", "").replace("-", "").isalpha() and _mentions(value, _SECRET_NAME_WORDS)
            if is_a_name or _PLACEHOLDER.search(value):
                continue
            line = src.line_of(m.start())
            yield _Finding("secret", line, f"Possible hardcoded credential on line {line}.")

    @staticmethod
    def _sql_injection(src: _Source) -> Iterator["_Finding"]:
        for m in _SQL_INJECTION.finditer(src.code):
            if src.bare[m.start()] == " ":  # the call itself is text inside a string
                continue
            line = src.line_of(m.start())
            yield _Finding("sql-injection", line, f"SQL built by string interpolation or concatenation on line {line}.")

    @staticmethod
    def _c_and_arduino(src: _Source, file_path: str) -> Iterator["_Finding"]:
        for m in re.finditer(r"(?<![.>])\b(strcpy|strcat|sprintf|gets)\s*\(", src.bare):
            line = src.line_of(m.start())
            yield _Finding("unbounded-buffer", line, f"{m[1]}() on line {line} writes without a destination size.")

        for m in re.finditer(r"\brand\s*\(\s*\)", src.bare):
            prefix = src.code[src.code.rfind("\n", 0, m.start()) + 1:m.start()]
            if _is_sensitive(_receiving_name(prefix)):
                line = src.line_of(m.start())
                yield _Finding("c-random", line, f"rand() used for a security-sensitive value on line {line}.")

        path = file_path.lower()
        if not (path.endswith(".ino") or "esp32" in path or "arduino" in path):
            return
        setup = re.search(r"\bvoid\s+setup\s*\([^)]*\)", src.bare)
        setup_start, setup_end = _block_after(src.bare, setup.end()) if setup else (0, 0)
        for m in re.finditer(r"(?<![.>])\bdelay\s*\(\s*([1-9]\d{2,})\s*\)", src.bare):
            if setup_start <= m.start() < setup_end:  # one-off start-up delays are normal
                continue
            line = src.line_of(m.start())
            yield _Finding("blocking-delay", line, f"delay({m[1]}) on line {line} blocks the main loop for {m[1]} ms.")
        for m in re.finditer(r"\bwhile\s*\(\s*!\s*Serial\s*\)", src.bare):
            start, end = _block_after(src.bare, m.end())
            if re.search(r"\b(?:break|return)\b", src.bare[start:end]):
                continue
            line = src.line_of(m.start())
            yield _Finding("serial-wait", line, f"'while (!Serial)' on line {line} never ends without a USB connection.")

    @staticmethod
    def _javascript(src: _Source) -> Iterator["_Finding"]:
        for m in re.finditer(
            r"(?:(?<![\w.$])|\b(?:window|globalThis|self)\.)eval\s*\(|\bnew\s+Function\s*\(", src.bare
        ):
            line = src.line_of(m.start())
            yield _Finding("js-eval", line, f"Dynamic code evaluation on line {line}.")

        for m in re.finditer(r"\bMath\.random\b", src.bare):
            prefix = src.code[src.code.rfind("\n", 0, m.start()) + 1:m.start()]
            if _is_sensitive(_receiving_name(prefix)):
                line = src.line_of(m.start())
                yield _Finding("js-random", line, f"Math.random() used for a security-sensitive value on line {line}.")

        # RegExp and database objects also have exec(), so require a link to child_process.
        module = r"""(?:require\s*\(\s*)?['"](?:node:)?child_process['"]"""
        if not re.search(module, src.code):
            return
        aliases = {"child_process"}
        aliases.update(re.findall(r"([\w$]+)\s*=\s*" + module, src.code))
        aliases.update(re.findall(r"import\s+(?:\*\s+as\s+)?([\w$]+)\s+from\s+" + module, src.code))
        owner = "|".join(re.escape(a) for a in sorted(aliases))
        call = re.compile(
            rf"(?:(?<![\w.$])(?<!function )|(?<![\w.$])(?:{owner})\.|{module}\s*\)\s*\.)(?:exec|execSync)\s*\("
        )
        literal = re.compile(r"""\s*(?:"[^"\n]*"|'[^'\n]*'|`(?:(?!\$\{)[^`])*`)\s*[,)]""")
        for m in call.finditer(src.code):
            if src.bare[m.end() - 1] != "(" or literal.match(src.code, m.end()):
                continue
            line = src.line_of(m.start())
            yield _Finding("js-exec", line, f"Shell command built at run time on line {line}.")

    @staticmethod
    def _shell(src: _Source) -> Iterator["_Finding"]:
        nounset = _SHELL_NOUNSET.search(src.code)
        for m in _SHELL_RM.finditer(src.code):
            # rm -rf "$VAR" with VAR unset removes nothing; "$VAR"/x and unquoted $VAR are the risky forms.
            if (m["quote"] and not m["rest"]) or nounset:
                continue
            line = src.line_of(m.end())
            yield _Finding("shell-rm", line, f"'rm -rf' on line {line} can hit the wrong path if the variable is unset.")
        for m in _SHELL_EVAL.finditer(src.code):
            line = src.line_of(m.end())
            yield _Finding("shell-eval", line, f"eval of a shell variable on line {line}.")

    @staticmethod
    def _sql_schema(src: _Source) -> Iterator["_Finding"]:
        raw_lines = src.raw.splitlines()
        for m in re.finditer(r"(?i)\bpassword[\"`\]]?\s+(?:N?VARCHAR|TEXT|CHAR)\b", src.code):
            line = src.line_of(m.start())
            # A trailing comment such as "-- bcrypt hash" counts as evidence, so look at the raw line.
            if re.search(r"(?i)hash|salt|digest|bcrypt|argon", raw_lines[line - 1]):
                continue
            yield _Finding("sql-password", line, f"Password column on line {line} has no sign of being hashed.")

    @staticmethod
    def _finance_text(src: _Source) -> Iterator["_Finding"]:
        """
        Finance rules for languages without an AST here. The refund rule works on the whole
        file: one comparison of an amount anywhere, even against zero, is enough to pass.
        """
        refund_line = None
        has_amount = False
        for idx, line in enumerate(src.bare.splitlines(), start=1):
            if _FLOAT_MATH.search(line) and _mentions(line, MONEY_WORDS):
                yield _Finding("float-money", idx, f"Floating-point arithmetic on a money value on line {idx}.")
            if refund_line is None and _mentions(line, REFUND_WORDS):
                refund_line = idx
            has_amount = has_amount or _mentions(line, AMOUNT_WORDS)
        if refund_line is None or not has_amount:
            return
        for m in _AMOUNT_COMPARISON.finditer(src.bare):
            if _mentions(" ".join(g for g in m.groups() if g), AMOUNT_WORDS):
                return
        yield _Finding("refund-bounds", refund_line, "Refund code never compares the refund amount with a limit.")


# --- Python AST rules ------------------------------------------------------------------------

_FunctionNode = Union[ast.FunctionDef, ast.AsyncFunctionDef]
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_ARITHMETIC = (ast.Mult, ast.Div, ast.Add, ast.Sub)
_PICKLE_CALLS = {"pickle.loads", "pickle.load", "_pickle.loads", "_pickle.load"}
_SYSTEM_CALLS = {"os.system", "posix.system"}
_RANDOM_CALLS = {
    f"random.{name}" for name in ("random", "randint", "randrange", "choice", "choices", "getrandbits")
}


class _Finding(NamedTuple):
    rule: str
    line: int
    description: str
    symbol: Optional[str] = None


class _PythonRules:
    def __init__(self, tree: ast.Module, is_finance: bool):
        self.tree = tree
        self.is_finance = is_finance
        self.parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        self.imports: Dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.imports.update({a.asname: a.name for a in node.names if a.asname})
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                self.imports.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})

    def run(self) -> Iterator[_Finding]:
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                yield from self._call(node)
            elif isinstance(node, ast.ExceptHandler):
                if node.type is None and len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    yield _Finding(
                        "silent-except", node.lineno, f"Bare 'except: pass' on line {node.lineno} hides every error."
                    )
            elif isinstance(node, _FUNCTIONS):
                if any(isinstance(d, (ast.List, ast.Dict, ast.Set)) for d in node.args.defaults + node.args.kw_defaults):
                    yield _Finding(
                        "mutable-default", node.lineno,
                        f"Function '{node.name}' has a mutable default argument on line {node.lineno}.", node.name,
                    )
                if self.is_finance:
                    yield from self._refund_bounds(node)
                    yield from self._payment_status(node)
        if self.is_finance:
            yield from self._float_money()

    def _call(self, node: ast.Call) -> Iterator[_Finding]:
        name = self._dotted_name(node.func)
        if name in _PICKLE_CALLS:
            yield _Finding("pickle", node.lineno, f"{name} on line {node.lineno} can run code from untrusted data.")
        elif name in _SYSTEM_CALLS:
            if not (node.args and isinstance(node.args[0], ast.Constant)):
                yield _Finding(
                    "os-system", node.lineno, f"{name} on line {node.lineno} runs a shell command built at run time."
                )
        elif name in _RANDOM_CALLS and self._makes_secret(node):
            yield _Finding(
                "py-random", node.lineno, f"{name} used for a security-sensitive value on line {node.lineno}."
            )

    def _dotted_name(self, expr: ast.AST) -> str:
        if isinstance(expr, ast.Name):
            return self.imports.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute):
            owner = self._dotted_name(expr.value)
            return f"{owner}.{expr.attr}" if owner else expr.attr
        return ""

    def _receiver(self, node: ast.AST) -> Tuple[str, Optional[_FunctionNode], bool]:
        """(name the value is stored under, enclosing function, whether it is part of the return value)."""
        name, returned = "", False
        child = node
        while child in self.parents:
            parent = self.parents[child]
            if isinstance(parent, _FUNCTIONS):
                return name, parent, returned
            returned = returned or isinstance(parent, ast.Return)
            if not name:
                if isinstance(parent, ast.Assign):
                    name = " ".join(_target_name(t) for t in parent.targets)
                elif isinstance(parent, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                    name = _target_name(parent.target)
                elif isinstance(parent, ast.keyword):
                    name = parent.arg or ""
                elif isinstance(parent, ast.Dict) and child in parent.values:
                    name = _target_name(parent.keys[parent.values.index(child)])
            child = parent
        return name, None, returned

    def _makes_secret(self, node: ast.Call) -> bool:
        name, function, _ = self._receiver(node)
        if _is_sensitive(name):
            return True
        if function is None or not _is_sensitive(function.name):
            return False
        # refresh_token() may well compute a random delay; generate_token() building "chars" is the real thing.
        return not name or _mentions(function.name, CREATION_VERBS)

    # -- finance rules --

    def _float_money(self) -> Iterator[_Finding]:
        scopes = [self.tree] + [n for n in ast.walk(self.tree) if isinstance(n, _FUNCTIONS)]
        for scope in scopes:
            floats = _float_names(scope)
            for node in _own_nodes(scope):
                if isinstance(node, ast.BinOp) and isinstance(node.op, _ARITHMETIC):
                    operands: Tuple[ast.AST, ...] = (node.left, node.right)
                elif isinstance(node, ast.AugAssign) and isinstance(node.op, _ARITHMETIC):
                    operands = (node.target, node.value)
                else:
                    continue
                if any(_is_float(o, floats) for o in operands) and self._is_money(node):
                    yield _Finding(
                        "float-money", node.lineno, f"Floating-point arithmetic on a money value on line {node.lineno}."
                    )

    def _is_money(self, node: ast.AST) -> bool:
        for child in ast.walk(node):
            if _mentions(_target_name(child), MONEY_WORDS):
                return True
            if isinstance(child, ast.Constant) and isinstance(child.value, str) and _mentions(child.value, MONEY_WORDS):
                return True
        name, function, returned = self._receiver(node)
        return _mentions(name, MONEY_WORDS) or (
            returned and function is not None and _mentions(function.name, MONEY_WORDS)
        )

    @staticmethod
    def _refund_bounds(node: _FunctionNode) -> Iterator[_Finding]:
        if not _mentions(node.name, REFUND_WORDS) or _is_stub(node):
            return
        args = node.args
        variables = {a.arg for a in args.posonlyargs + args.args + args.kwonlyargs}
        variables |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        amounts = {v for v in variables if _mentions(v, AMOUNT_WORDS)}
        if not amounts or any(_limits_amount(n, amounts) for n in ast.walk(node)):
            return
        yield _Finding(
            "refund-bounds", node.lineno,
            f"'{node.name}' handles a refund amount without comparing it with a limit such as the original payment.",
            node.name,
        )

    @staticmethod
    def _payment_status(node: _FunctionNode) -> Iterator[_Finding]:
        words = _words(node.name)
        if not ({"settle", "charge"} & words or {"process", "payment"} <= words):
            return
        nodes = list(ast.walk(node))
        writes_status = any(
            "status" in _words(_target_name(n))
            for n in nodes
            if isinstance(getattr(n, "ctx", None), ast.Store)
        )
        handles_errors = any(isinstance(n, ast.Try) and n.handlers for n in nodes)
        if not (writes_status and handles_errors):
            return
        for n in nodes:
            text = n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else _target_name(n)
            is_state = " " not in text and (isinstance(n, ast.Constant) or text.isupper())
            if is_state and _mentions(text, FAILURE_WORDS):
                return
        yield _Finding(
            "payment-status", node.lineno,
            f"'{node.name}' sets a status and catches errors but never records a failed state.", node.name,
        )


def _target_name(node: Optional[ast.AST]) -> str:
    """Readable name of an assignment target, attribute, dict key or constant subscript."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _target_name(node.slice)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List)):
        return " ".join(_target_name(e) for e in node.elts)
    return ""


def _own_nodes(scope: ast.AST) -> Iterator[ast.AST]:
    """Nodes of a module or function without those of nested functions."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _FUNCTIONS):
            stack.extend(ast.iter_child_nodes(node))


def _float_names(scope: ast.AST) -> Set[str]:
    """Names known to hold a float: annotated so, or assigned from a float expression."""
    names: Set[str] = set()
    if isinstance(scope, _FUNCTIONS):
        for a in scope.args.posonlyargs + scope.args.args + scope.args.kwonlyargs:
            if _is_float_annotation(a.annotation):
                names.add(a.arg)
    assigns = [n for n in _own_nodes(scope) if isinstance(n, (ast.Assign, ast.AnnAssign))]
    for node in sorted(assigns, key=lambda n: n.lineno):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        annotated = isinstance(node, ast.AnnAssign) and _is_float_annotation(node.annotation)
        if annotated or (node.value is not None and _is_float(node.value, names)):
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    return names


def _is_float_annotation(annotation: Optional[ast.AST]) -> bool:
    return annotation is not None and ast.unparse(annotation) in {"float", "Optional[float]", "float | None"}


def _is_float(expr: ast.AST, names: Set[str]) -> bool:
    if isinstance(expr, ast.Constant):
        return isinstance(expr.value, float)
    if isinstance(expr, ast.Name):
        return expr.id in names
    if isinstance(expr, ast.UnaryOp):
        return _is_float(expr.operand, names)
    if isinstance(expr, ast.BinOp):
        return _is_float(expr.left, names) or _is_float(expr.right, names)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name):
        if expr.func.id == "float":
            return True
        return expr.func.id in {"round", "abs"} and bool(expr.args) and _is_float(expr.args[0], names)
    return False


def _is_stub(node: _FunctionNode) -> bool:
    """True for abstract or interface methods: docstring, pass, ... or raise only."""
    return all(
        isinstance(s, (ast.Pass, ast.Raise)) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
        for s in node.body
    )


def _limits_amount(node: ast.AST, amounts: Set[str]) -> bool:
    """True for an ordering comparison or min() on one of the amounts. 'amount > 0' is only a sign check."""
    def uses_amount(expr: ast.AST) -> bool:
        return any(isinstance(n, ast.Name) and n.id in amounts for n in ast.walk(expr))

    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Name) and node.func.id == "min" and any(map(uses_amount, node.args))
    if not isinstance(node, ast.Compare):
        return False
    sides = [node.left, *node.comparators]
    for op, left, right in zip(node.ops, sides, sides[1:]):
        if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) or not (uses_amount(left) or uses_amount(right)):
            continue
        sign_check = any(
            isinstance(a, ast.Constant) and a.value == 0 and isinstance(b, ast.Name)
            for a, b in ((left, right), (right, left))
        )
        if not sign_check:
            return True
    return False
