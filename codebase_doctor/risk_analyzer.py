"""
Polyglot Risk & Bug Analyzer
Detects security vulnerabilities, hardware/IoT risks, financial/business logic flaws,
memory safety defects, and regression risks using static AST analysis and domain heuristics
across Python, JavaScript/TypeScript, C/C++/Arduino, Java, Go, Shell, and SQL.
"""

import ast
import re
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from codebase_doctor.models import RiskCategory, RiskItem, RiskSeverity


class RiskAnalyzer:
    """Performs static rule-based security and logic risk analysis across polyglot source files."""

    SECRET_PATTERN = re.compile(
        r"""(?i)(api[_-]?key|secret|token|password|auth_token)\s*[:=]\s*['"][a-zA-Z0-9_\-]{8,}['"]"""
    )
    SQL_INJECTION_PATTERN = re.compile(
        r"""(?i)(execute|cursor\.execute|query)\s*\(\s*(?:f['"].*(?:SELECT|INSERT|UPDATE|DELETE).*\{.*\}|`.*(?:SELECT|INSERT|UPDATE|DELETE).*\$\{.*\}.*`|['"].*(?:SELECT|INSERT|UPDATE|DELETE).*['"]\s*\+\s*[a-zA-Z0-9_])"""
    )
    FINANCIAL_IDENTIFIERS: Set[str] = {
        "currency",
        "price",
        "prices",
        "amount",
        "amounts",
        "fee",
        "fees",
        "tax",
        "taxes",
        "invoice",
        "invoices",
        "refund",
        "refunds",
        "cents",
        "total",
        "totals",
        "balance",
        "balances",
        "payment",
        "payments",
        "subtotal",
        "discount",
        "discounts",
    }
    REFUND_KEYWORDS: Set[str] = {"refund", "partial_refund", "reversal", "chargeback"}
    STATUS_KEYWORDS: Set[str] = {"status", "state", "sync", "transition", "settled", "pending"}

    C_STYLE_COMMENT_EXTS: Set[str] = {
        ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
        ".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx", ".ino",
        ".java", ".kt", ".scala", ".go", ".rs", ".cs", ".php",
    }
    HASH_COMMENT_EXTS: Set[str] = {
        ".py", ".pyw", ".sh", ".bash", ".zsh", ".ps1",
        ".yaml", ".yml", ".toml", ".env", ".ini", ".cfg", ".rb", ".php",
    }
    NON_CODE_BUSINESS_EXTS: Set[str] = {
        ".sql", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".env",
        ".md", ".txt", ".html", ".css", ".xml", ".ino",
    }

    _FLOAT_ARITH_LEFT_RE = re.compile(
        r"""([a-zA-Z_][a-zA-Z0-9_]*)\s*[\*\/\+\-]\s*(\d+\.\d+)\b"""
    )
    _FLOAT_ARITH_RIGHT_RE = re.compile(
        r"""\b(\d+\.\d+)\s*[\*\/\+\-]\s*([a-zA-Z_][a-zA-Z0-9_]*)"""
    )
    _FLOAT_ARITH_ANY_RE = re.compile(r"""[\*\/\+\-]\s*(\d+\.\d+)\b|\b(\d+\.\d+)\s*[\*\/\+\-]""")

    @classmethod
    def _strip_line_comment(cls, line: str, ext: str = "") -> str:
        """Strips single-line comments outside of string literals."""
        if not line:
            return line

        ext_lower = ext.lower()
        check_hash = ext_lower in cls.HASH_COMMENT_EXTS or ext_lower == ""
        check_slash = ext_lower in cls.C_STYLE_COMMENT_EXTS or ext_lower == ""
        check_sql = ext_lower == ".sql"

        in_quote: Optional[str] = None
        escaped = False
        i = 0
        length = len(line)

        while i < length:
            ch = line[i]
            if escaped:
                escaped = False
                i += 1
                continue

            if in_quote is not None:
                if ch == "\\" and in_quote != "`":
                    escaped = True
                elif ch == in_quote:
                    in_quote = None
                i += 1
                continue

            if ch in ("'", '"', "`"):
                in_quote = ch
                i += 1
                continue

            if check_hash and ch == "#":
                return line[:i]
            if check_slash and line[i : i + 2] == "//":
                return line[:i]
            if check_sql and line[i : i + 2] == "--":
                return line[:i]

            i += 1

        return line

    def analyze_file(self, file_path: str, source_code: str) -> List[RiskItem]:
        """Runs all security, logic, and safety checks on a source file across languages."""
        risks: List[RiskItem] = []
        lines = source_code.splitlines()
        ext = Path(file_path).suffix.lower()

        # 1. Universal Regex checks across all files and languages (secrets, SQLi)
        risks.extend(self._check_regex_patterns(file_path, lines, ext=ext))

        # 2. Language-specific checks
        if ext in {".py", ".pyw"}:
            try:
                tree = ast.parse(source_code, filename=file_path)
                visitor = _RiskVisitor(file_path=file_path, lines=lines)
                visitor.visit(tree)
                risks.extend(visitor.risks)
                risks.extend(self._check_python_business_logic_risks(file_path, tree, lines))
            except SyntaxError:
                pass
        elif ext in {".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx", ".ino"}:
            risks.extend(self._check_cpp_arduino_risks(file_path, lines, ext=ext))
        elif ext in {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}:
            risks.extend(self._check_js_ts_risks(file_path, lines, ext=ext))
        elif ext in {".sh", ".bash", ".zsh", ".ps1"}:
            risks.extend(self._check_shell_risks(file_path, lines, ext=ext))
        elif ext == ".sql":
            risks.extend(self._check_sql_risks(file_path, lines, ext=ext))

        # 3. Universal cross-language business logic checks
        risks.extend(self._check_universal_business_risks(file_path, lines, ext=ext))

        # Deduplicate by (file_path, line_number, title) while preserving order
        deduped: List[RiskItem] = []
        seen: Set[Tuple[str, Optional[int], str]] = set()
        for item in risks:
            key = (item.file_path, item.line_number, item.title)
            if key not in seen:
                seen.add(key)
                deduped.append(item)

        return deduped

    def _check_regex_patterns(self, file_path: str, lines: List[str], ext: str = "") -> List[RiskItem]:
        risks: List[RiskItem] = []
        for idx, line in enumerate(lines, start=1):
            clean = self._strip_line_comment(line, ext=ext)
            if not clean.strip():
                continue

            # Check hardcoded secret / credentials
            if self.SECRET_PATTERN.search(clean):
                ignore_keywords = [
                    "os.environ", "getenv", "process.env",
                    "System.getenv", "std::getenv", "placeholder", "example",
                ]
                if not any(k in clean for k in ignore_keywords):
                    risks.append(
                        RiskItem(
                            category=RiskCategory.SECURITY,
                            severity=RiskSeverity.CRITICAL,
                            title="Hardcoded Secret or Token",
                            description=f"Potential hardcoded credentials detected on line {idx}.",
                            file_path=file_path,
                            line_number=idx,
                            remediation="Use environment variables or a secure secret manager (e.g. os.getenv / process.env).",
                        )
                    )

            # Check SQL injection string interpolation / concatenation
            if self.SQL_INJECTION_PATTERN.search(clean):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.CRITICAL,
                        title="SQL Injection Vulnerability",
                        description=f"Direct string interpolation/concatenation in SQL query on line {idx}.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Use parameterized queries / prepared statements instead of string interpolation.",
                    )
                )

        return risks

    def _check_cpp_arduino_risks(self, file_path: str, lines: List[str], ext: str = ".cpp") -> List[RiskItem]:
        """Audits C, C++, and Arduino/ESP32 firmware for memory safety and hardware concurrency risks."""
        risks: List[RiskItem] = []
        is_ino = file_path.endswith(".ino") or "esp32" in file_path.lower() or "arduino" in file_path.lower()

        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith("//") or stripped.startswith("/*"):
                continue
            clean = self._strip_line_comment(line, ext=ext).strip()
            if not clean:
                continue

            # Memory safety: Unbounded string operations (strcpy, strcat, sprintf, gets)
            unsafe_mem = re.search(r"""\b(strcpy|strcat|sprintf|gets)\s*\(""", clean)
            if unsafe_mem:
                fn = unsafe_mem.group(1)
                risks.append(
                    RiskItem(
                        category=RiskCategory.MEMORY_SAFETY,
                        severity=RiskSeverity.CRITICAL,
                        title="Unbounded Buffer Operation / Buffer Overflow",
                        description=f"Use of unsafe memory function '{fn}()' on line {idx} without explicit buffer bounds checking.",
                        file_path=file_path,
                        line_number=idx,
                        remediation=f"Replace '{fn}()' with safer bounded alternative (e.g. snprintf, strncpy) and verify buffer capacity.",
                    )
                )

            # Hardware / IoT concurrency: Blocking delay() in loop or serial communications
            if is_ino:
                delay_match = re.search(r"""\bdelay\s*\(\s*([1-9]\d{2,})\s*\)""", clean)
                if delay_match:
                    ms = delay_match.group(1)
                    risks.append(
                        RiskItem(
                            category=RiskCategory.HARDWARE_IOT,
                            severity=RiskSeverity.HIGH,
                            title="Blocking Hardware Delay",
                            description=f"Blocking delay({ms}ms) on line {idx} freezes MCU execution and drops serial/sensor packets.",
                            file_path=file_path,
                            line_number=idx,
                            remediation="Replace blocking delay() with non-blocking millis() timer state machine.",
                        )
                    )

                # Unbounded Serial connection hang
                if re.search(r"""while\s*\(\s*!\s*Serial\s*\)""", clean):
                    risks.append(
                        RiskItem(
                            category=RiskCategory.HARDWARE_IOT,
                            severity=RiskSeverity.MEDIUM,
                            title="Unbounded Serial Port Connection Wait",
                            description=f"Infinite 'while(!Serial)' on line {idx} will freeze headless MCU operation if USB cable is unplugged.",
                            file_path=file_path,
                            line_number=idx,
                            remediation="Add a timeout counter or millisecond check so firmware boots even if USB is unplugged.",
                        )
                    )

            # Insecure random number generation
            if re.search(r"""\brand\s*\(\s*\)""", clean) and any(
                w in clean.lower() for w in ["token", "auth", "key", "secret", "nonce"]
            ):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.HIGH,
                        title="Insecure Cryptographic Randomness",
                        description=f"Standard pseudo-random generator 'rand()' used for security-sensitive value on line {idx}.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Use hardware RNG (e.g. esp_random() on ESP32 or OpenSSL RAND_bytes).",
                    )
                )

        return risks

    def _check_js_ts_risks(self, file_path: str, lines: List[str], ext: str = ".js") -> List[RiskItem]:
        """Audits JavaScript and TypeScript files for security defects and race conditions."""
        risks: List[RiskItem] = []
        for idx, line in enumerate(lines, start=1):
            clean = self._strip_line_comment(line, ext=ext).strip()
            if not clean or clean.startswith("/*"):
                continue

            # Insecure code execution via eval() or new Function()
            if re.search(r"""\beval\s*\(|new\s+Function\s*\(""", clean):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.CRITICAL,
                        title="Arbitrary Code Execution (eval)",
                        description=f"Dynamic code evaluation on line {idx} can allow remote code execution.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Avoid eval(); use JSON.parse() or safe typed parser.",
                    )
                )

            # Insecure random number generation
            if "Math.random" in clean and any(
                w in clean.lower() for w in ["token", "secret", "auth", "key", "session", "password"]
            ):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.HIGH,
                        title="Insecure Cryptographic Randomness",
                        description=f"Math.random() used for security-sensitive token/auth value on line {idx}.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Use crypto.randomBytes() or crypto.getRandomValues().",
                    )
                )

            # Command injection
            if re.search(r"""(?:child_process\.)?(?:exec|execSync)\s*\(""", clean):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.CRITICAL,
                        title="Command Injection (child_process.exec)",
                        description=f"Shell command execution on line {idx}.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Use execFile or spawn with argument array instead of string shell execution.",
                    )
                )

        return risks

    def _check_shell_risks(self, file_path: str, lines: List[str], ext: str = ".sh") -> List[RiskItem]:
        """Audits Shell scripts for destructive or dangerous execution."""
        risks: List[RiskItem] = []
        for idx, line in enumerate(lines, start=1):
            clean = self._strip_line_comment(line, ext=ext).strip()
            if not clean:
                continue

            if re.search(r"""rm\s+-rf\s+["']?\$[A-Za-z0-9_]+["']?""", clean):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.HIGH,
                        title="Destructive Shell Variable Expansion Risk",
                        description=f"Potentially unbounded 'rm -rf $VAR' on line {idx} if variable is unset.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Validate variable is non-empty before rm (e.g. ${VAR:?error}).",
                    )
                )
            if re.search(r"""\beval\s+["']?\$""", clean):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.HIGH,
                        title="Command Injection via eval",
                        description=f"Dynamic evaluation of shell variable on line {idx}.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Avoid eval in shell scripts; invoke commands directly.",
                    )
                )

        return risks

    def _check_sql_risks(self, file_path: str, lines: List[str], ext: str = ".sql") -> List[RiskItem]:
        """Audits SQL files for unhashed passwords or dangerous schema operations."""
        risks: List[RiskItem] = []
        for idx, line in enumerate(lines, start=1):
            clean = self._strip_line_comment(line, ext=ext)
            if not clean.strip():
                continue
            if re.search(r"""\bpassword\s+(?:VARCHAR|TEXT|CHAR)\b""", clean, re.IGNORECASE) and not any(
                h in clean.lower() for h in ["hash", "salt", "digest", "bcrypt", "argon"]
            ):
                risks.append(
                    RiskItem(
                        category=RiskCategory.SECURITY,
                        severity=RiskSeverity.HIGH,
                        title="Plaintext Password Storage Risk",
                        description=f"Table schema on line {idx} appears to store plaintext passwords without hash/salt column.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Store salted hashes (e.g. bcrypt or argon2id), never plain passwords.",
                    )
                )
        return risks

    _WORD_BOUNDARY_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
    _NON_PY_REFUND_DECL_RE = re.compile(
        r"""(?:^|\n)[ \t]*(?:(?:export|public|private|protected|internal|static|async|virtual|override|const|let|var|def|func|fn|function)[ \t]+)*(?:[A-Za-z_][\w<>\[\], \t\*&]*[ \t]+)?([A-Za-z_]\w*)[ \t]*(?:=[ \t]*(?:async[ \t]*)?\([^)]*\)(?:[ \t]*:[ \t]*(?:(?!=>)[^\n])+)?[ \t]*=>|\([^)]*\)[ \t]*(?:->[ \t]*[^{\n]+|:[ \t]*[^{\n]+)?[ \t]*(?:\{|=>))""",
        re.IGNORECASE,
    )

    @classmethod
    def _split_identifier_tokens(cls, text: str) -> List[str]:
        """Splits snake_case and camelCase identifiers into lowercase word tokens."""
        tokens: List[str] = []
        for ident in re.findall(r"[A-Za-z0-9_]+", text):
            for underscore_part in ident.split("_"):
                if not underscore_part:
                    continue
                parts = cls._WORD_BOUNDARY_RE.findall(underscore_part)
                if parts:
                    tokens.extend(p.lower() for p in parts)
                else:
                    tokens.append(underscore_part.lower())
        return tokens

    def _contains_financial_identifier(self, text: str) -> bool:
        tokens = self._split_identifier_tokens(text)
        return any(tok in self.FINANCIAL_IDENTIFIERS for tok in tokens)

    @staticmethod
    def _extract_brace_or_arrow_block(content: str, decl_start: int, match_end: int) -> str:
        """Extracts a function body bounded by matching braces or a single-line arrow expression."""
        header = content[decl_start:match_end]
        open_brace_offset = header.rfind("{")
        brace_idx: Optional[int] = None
        if open_brace_offset != -1:
            brace_idx = decl_start + open_brace_offset
        else:
            pos = match_end
            length = len(content)
            while pos < length and content[pos].isspace():
                pos += 1
            if pos < length and content[pos] == "{":
                brace_idx = pos

        if brace_idx is not None:
            idx = brace_idx
            depth = 0
            in_quote: Optional[str] = None
            escaped = False
            length = len(content)
            while idx < length:
                ch = content[idx]
                if escaped:
                    escaped = False
                    idx += 1
                    continue
                if in_quote is not None:
                    if ch == "\\" and in_quote != "`":
                        escaped = True
                    elif ch == in_quote:
                        in_quote = None
                    idx += 1
                    continue
                if ch in ("'", '"', "`"):
                    in_quote = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return content[decl_start : idx + 1]
                idx += 1
            return content[decl_start:]

        # Single-line arrow expression without braces
        newline_idx = content.find("\n", match_end)
        end_idx = newline_idx if newline_idx != -1 else len(content)
        return content[decl_start:end_idx]

    def _extract_non_python_refund_blocks(self, clean_content: str) -> List[Tuple[int, str, str]]:
        """Extracts `(line_number, function_name, body_text)` for each non-Python refund function."""
        blocks: List[Tuple[int, str, str]] = []
        for match in self._NON_PY_REFUND_DECL_RE.finditer(clean_content):
            fn_name = match.group(1)
            if fn_name.lower() in {"if", "while", "for", "switch", "catch"}:
                continue
            if not any(k in fn_name.lower() for k in self.REFUND_KEYWORDS):
                continue
            decl_start = match.start(1)
            # Ensure this isn't a method call like obj.refund(...)
            line_start = clean_content.rfind("\n", 0, decl_start) + 1
            prefix = clean_content[line_start:decl_start].rstrip()
            if prefix.endswith(".") or prefix.endswith("->") or prefix.endswith("::"):
                continue

            line_num = clean_content[:decl_start].count("\n") + 1
            block_text = self._extract_brace_or_arrow_block(clean_content, decl_start, match.end())
            blocks.append((line_num, fn_name, block_text))
        return blocks

    def _check_universal_business_risks(
        self, file_path: str, lines: List[str], ext: str = ""
    ) -> List[RiskItem]:
        """Audits non-Python code files for financial float precision and refund bounds."""
        risks: List[RiskItem] = []
        if ext in {".py", ".pyw"} or ext in self.NON_CODE_BUSINESS_EXTS:
            return risks

        stripped_lines: List[str] = []
        for idx, line in enumerate(lines, start=1):
            clean = self._strip_line_comment(line, ext=ext)
            stripped_lines.append(clean)
            if not clean.strip():
                continue

            # Check float arithmetic paired with financial identifiers
            context_window = " ".join(stripped_lines[max(0, len(stripped_lines) - 3) :])
            if not self._contains_financial_identifier(context_window):
                continue

            flagged_line = False
            for match in self._FLOAT_ARITH_LEFT_RE.finditer(clean):
                ident, num_str = match.group(1), match.group(2)
                val = float(num_str)
                if val in (0.0, 1.0) and not self._contains_financial_identifier(ident):
                    continue
                if self._contains_financial_identifier(ident) or self._contains_financial_identifier(clean):
                    flagged_line = True
                    break

            if not flagged_line:
                for match in self._FLOAT_ARITH_RIGHT_RE.finditer(clean):
                    num_str, ident = match.group(1), match.group(2)
                    val = float(num_str)
                    if val in (0.0, 1.0) and not self._contains_financial_identifier(ident):
                        continue
                    if self._contains_financial_identifier(ident) or self._contains_financial_identifier(clean):
                        flagged_line = True
                        break

            if not flagged_line:
                for match in self._FLOAT_ARITH_ANY_RE.finditer(clean):
                    num_str = match.group(1) or match.group(2)
                    if num_str is None:
                        continue
                    val = float(num_str)
                    if val in (0.0, 1.0):
                        continue
                    if self._contains_financial_identifier(clean):
                        flagged_line = True
                        break

            if flagged_line:
                risks.append(
                    RiskItem(
                        category=RiskCategory.BUSINESS_LOGIC,
                        severity=RiskSeverity.HIGH,
                        title="Currency Conversion Float Precision Risk",
                        description=f"Floating-point arithmetic detected on line {idx}. Financial math must use fixed-point or integer cents.",
                        file_path=file_path,
                        line_number=idx,
                        remediation="Replace floating-point math with integer cents or Decimal/BigDecimal.",
                    )
                )

        # Check each non-Python refund function block independently for bounds checks
        clean_content = "\n".join(stripped_lines)
        for line_num, fn_name, block_text in self._extract_non_python_refund_blocks(clean_content):
            has_bounds = any(
                sym in block_text
                for sym in ["<=", ">=", "remaining", "balance", "max_refund", "maxRefund"]
            )
            if not has_bounds:
                risks.append(
                    RiskItem(
                        category=RiskCategory.BUSINESS_LOGIC,
                        severity=RiskSeverity.HIGH,
                        title="Refund Calculation Boundary Check Missing",
                        description=f"Method '{fn_name}' handles refunds without explicit bounds checking against original transaction balance.",
                        file_path=file_path,
                        line_number=line_num,
                        affected_symbol=fn_name,
                        remediation="Add validation ensuring refund_amount <= remaining_balance before processing.",
                    )
                )

        return risks

    @staticmethod
    def _extract_float_constant(node: ast.AST) -> Optional[float]:
        if isinstance(node, ast.Constant) and isinstance(node.value, float) and not isinstance(node.value, bool):
            return node.value
        if (
            isinstance(node, ast.UnaryOp)
            and isinstance(node.op, (ast.USub, ast.UAdd))
            and isinstance(node.operand, ast.Constant)
            and isinstance(node.operand.value, float)
            and not isinstance(node.operand.value, bool)
        ):
            return -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
        return None

    @staticmethod
    def _collect_ast_identifiers(node: ast.AST) -> List[str]:
        idents: List[str] = []
        for child in ast.walk(node):
            if isinstance(child, ast.Name):
                idents.append(child.id)
            elif isinstance(child, ast.Attribute):
                idents.append(child.attr)
            elif isinstance(child, ast.Constant) and isinstance(child.value, str):
                idents.append(child.value)
        return idents

    def _check_python_business_logic_risks(
        self, file_path: str, tree: ast.AST, lines: List[str]
    ) -> List[RiskItem]:
        risks: List[RiskItem] = []

        # Walk AST tracking enclosing function name and parameter names
        def visit_with_context(node: ast.AST, fn_name: str, fn_args: List[str]) -> None:
            curr_fn_name = fn_name
            curr_fn_args = fn_args

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                curr_fn_name = node.name
                curr_fn_args = [arg.arg for arg in node.args.args]
                curr_fn_args.extend(arg.arg for arg in node.args.kwonlyargs)

            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Div, ast.Add, ast.Sub)):
                left_float = self._extract_float_constant(node.left)
                right_float = self._extract_float_constant(node.right)
                float_val = left_float if left_float is not None else right_float

                if float_val is not None:
                    operand_idents = self._collect_ast_identifiers(node.left) + self._collect_ast_identifiers(node.right)
                    has_direct_financial_operand = any(
                        self._contains_financial_identifier(ident) for ident in operand_idents
                    )

                    raw_line = lines[node.lineno - 1] if 1 <= node.lineno <= len(lines) else ""
                    clean_line = self._strip_line_comment(raw_line, ext=".py")
                    context_parts = [curr_fn_name, *curr_fn_args, clean_line]
                    has_financial_context = has_direct_financial_operand or any(
                        self._contains_financial_identifier(part) for part in context_parts if part
                    )

                    is_trivial_zero_or_one = float_val in (0.0, 1.0)
                    if has_financial_context and (not is_trivial_zero_or_one or has_direct_financial_operand):
                        risks.append(
                            RiskItem(
                                category=RiskCategory.BUSINESS_LOGIC,
                                severity=RiskSeverity.HIGH,
                                title="Currency Conversion Float Precision Risk",
                                description=(
                                    f"Floating-point arithmetic detected on line {node.lineno}. "
                                    "Financial math must use decimal.Decimal to avoid rounding drift."
                                ),
                                file_path=file_path,
                                line_number=node.lineno,
                                affected_symbol=curr_fn_name or None,
                                remediation="Replace floating-point numbers with decimal.Decimal.",
                            )
                        )

            for child in ast.iter_child_nodes(node):
                visit_with_context(child, curr_fn_name, curr_fn_args)

        visit_with_context(tree, "", [])

        # Refund boundary check — reset per function
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                k in node.name.lower() for k in self.REFUND_KEYWORDS
            ):
                has_refund_bounds_check = False
                for child in ast.walk(node):
                    if isinstance(child, (ast.Compare, ast.If)):
                        has_refund_bounds_check = True
                        break
                if not has_refund_bounds_check:
                    risks.append(
                        RiskItem(
                            category=RiskCategory.BUSINESS_LOGIC,
                            severity=RiskSeverity.HIGH,
                            title="Refund Calculation Boundary Check Missing",
                            description=f"Method '{node.name}' handles refunds without explicit bounds checking against the original transaction amount.",
                            file_path=file_path,
                            line_number=node.lineno,
                            affected_symbol=node.name,
                            remediation="Add validation ensuring refund_amount <= remaining_balance before processing.",
                        )
                    )

        # Payment status synchronization check
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                k in node.name.lower() for k in ["process_payment", "settle", "charge"]
            ):
                code_text = ast.unparse(node) if hasattr(ast, "unparse") else ""
                if "status" in code_text and "try" in code_text and "except" in code_text:
                    if "FAILED" not in code_text and "ERROR" not in code_text:
                        risks.append(
                            RiskItem(
                                category=RiskCategory.CONCURRENCY,
                                severity=RiskSeverity.MEDIUM,
                                title="Payment Status Synchronization Risk",
                                description=f"Method '{node.name}' updates status but might leave state ambiguous on unhandled retry or network failure.",
                                file_path=file_path,
                                line_number=node.lineno,
                                affected_symbol=node.name,
                                remediation="Implement idempotent state machine transitions and explicit failure status updates.",
                            )
                        )

        return risks


class _RiskVisitor(ast.NodeVisitor):
    """AST visitor for Python security vulnerabilities and code smells."""

    def __init__(self, file_path: str, lines: List[str]):
        self.file_path = file_path
        self.lines = lines
        self.risks: List[RiskItem] = []

    def visit_Call(self, node: ast.Call):
        func_name = self._resolve_name(node.func)

        # Insecure deserialization
        if func_name in ("pickle.loads", "pickle.load", "_pickle.loads"):
            self.risks.append(
                RiskItem(
                    category=RiskCategory.SECURITY,
                    severity=RiskSeverity.CRITICAL,
                    title="Insecure Deserialization (Pickle)",
                    description=f"Use of {func_name} on line {node.lineno} can lead to arbitrary code execution.",
                    file_path=self.file_path,
                    line_number=node.lineno,
                    remediation="Use a safe format like JSON or Protocol Buffers.",
                )
            )

        # Command injection
        if func_name in ("os.system", "posix.system"):
            self.risks.append(
                RiskItem(
                    category=RiskCategory.SECURITY,
                    severity=RiskSeverity.CRITICAL,
                    title="Command Injection (os.system)",
                    description=f"Execution of shell command via {func_name} on line {node.lineno}.",
                    file_path=self.file_path,
                    line_number=node.lineno,
                    remediation="Use subprocess.run with shell=False and pass arguments as a list.",
                )
            )

        # Insecure random
        if func_name in ("random.random", "random.randint", "random.choice"):
            for line_idx in range(max(0, node.lineno - 2), min(len(self.lines), node.lineno + 1)):
                stripped = RiskAnalyzer._strip_line_comment(self.lines[line_idx], ext=".py").lower()
                if any(w in stripped for w in ["token", "secret", "auth", "session", "key", "password"]):
                    self.risks.append(
                        RiskItem(
                            category=RiskCategory.SECURITY,
                            severity=RiskSeverity.HIGH,
                            title="Insecure Cryptographic Randomness",
                            description=f"Standard pseudo-random generator used for security-sensitive token on line {node.lineno}.",
                            file_path=self.file_path,
                            line_number=node.lineno,
                            remediation="Use secrets.token_hex() or secrets.choice() for cryptographically secure values.",
                        )
                    )
                    break

        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler):
        if node.type is None:
            if len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                self.risks.append(
                    RiskItem(
                        category=RiskCategory.ERROR_HANDLING,
                        severity=RiskSeverity.MEDIUM,
                        title="Silent Exception Suppression",
                        description=f"Bare 'except: pass' silently suppresses all errors on line {node.lineno}.",
                        file_path=self.file_path,
                        line_number=node.lineno,
                        remediation="Catch specific exceptions and log the error.",
                    )
                )
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef):
        for default in node.args.defaults:
            if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                self.risks.append(
                    RiskItem(
                        category=RiskCategory.REGRESSION,
                        severity=RiskSeverity.MEDIUM,
                        title="Mutable Default Argument",
                        description=f"Function '{node.name}' uses a mutable default argument on line {node.lineno}.",
                        file_path=self.file_path,
                        line_number=node.lineno,
                        affected_symbol=node.name,
                        remediation="Use None as default and initialize inside the function (e.g. data = data or []).",
                    )
                )
        self.generic_visit(node)

    def _resolve_name(self, expr: ast.AST) -> str:
        if isinstance(expr, ast.Name):
            return expr.id
        elif isinstance(expr, ast.Attribute):
            val = self._resolve_name(expr.value)
            return f"{val}.{expr.attr}" if val else expr.attr
        return ""
