"""
Tests for the static risk rules: for every rule, code it must flag and code it must leave alone.
"""

import textwrap

import pytest

from codebase_doctor.risk_analyzer import RULES, RiskAnalyzer

# (rule id, file name, code, lines that must be flagged)
POSITIVE = [
    ("secret", "config.py", 'API_KEY = "sk_live_1234567890abcdef12345"', [1]),
    ("secret", "config.yaml", 'auth_token: "sk_test_9999888877776666"', [1]),
    ("secret", "config.json", '{"password": "correct-horse-battery"}', [1]),
    ("secret", "main.go", 'token := "abcd1234efgh5678"', [1]),
    ("secret", "config.py", 'password = "hunter2hunter2"  # example login', [1]),
    ("secret", "old.py", '# API_KEY = "sk_live_1234567890abcdef12345"', [1]),
    ("sql-injection", "dao.py", 'cursor.execute(f"SELECT * FROM accounts WHERE id = {user_id}")', [1]),
    ("sql-injection", "dao.py", 'cur.execute(\n    f"""\n    DELETE FROM t WHERE id = \'{x}\'\n""")', [1]),
    ("sql-injection", "dao.py", 'db.execute("SELECT * FROM t WHERE id = " + user_id)', [1]),
    ("sql-injection", "dao.js", "db.query(`SELECT * FROM t WHERE id = ${id}`)", [1]),
    ("pickle", "a.py", "import pickle\npickle.loads(data)", [2]),
    ("pickle", "a.py", "from pickle import loads\nloads(data)", [2]),
    ("os-system", "a.py", "import os\nos.system(user_input)", [2]),
    ("os-system", "a.py", 'import os\nos.system(f"ping {host}")', [2]),
    ("py-random", "a.py", "import random\nsession_token = random.randint(0, 9)", [2]),
    ("py-random", "a.py", "import random\nuser = {'password': random.choice(words)}", [2]),
    ("py-random", "a.py", "import random\ndef make_token():\n    return str(random.random())", [3]),
    ("py-random", "a.py", "import random\ndef make_token():\n    cs = [random.choice(A)]\n    return cs", [3]),
    ("js-random", "a.js", "const sessionToken = Math.random().toString(36);", [1]),
    ("js-random", "a.ts", "const token: string = String(Math.random());", [1]),
    ("js-random", "a.js", "const u = { apiKey: Math.random() };", [1]),
    ("c-random", "a.c", "int auth_token = rand();", [1]),
    ("silent-except", "a.py", "try:\n    f()\nexcept:\n    pass", [3]),
    ("mutable-default", "a.py", "def f(x, items=[]):\n    return items", [1]),
    ("mutable-default", "a.py", "async def f(*, items={}):\n    return items", [1]),
    ("float-money", "payment_service.py", "def calculate_tax(amount):\n    return amount * 1.0825", [2]),
    ("float-money", "invoice.py", "def convert(amount: float, rate):\n    usd = amount / rate\n    return usd * 2", [2, 3]),
    ("float-money", "order.py", "total = 1.1 * price\nother = 2\nfee = price * 0.5 + 0.1\n", [1, 3]),
    ("float-money", "order.py", "def f(total: float):\n    total *= 2", [2]),
    ("float-money", "PaymentService.java", "double tax = amount * 0.08;\ndouble fee = 0.5 * amount;", [1, 2]),
    ("refund-bounds", "refunds.py", "def refund(tx, amount):\n    return gateway.send(tx, amount)", [1]),
    ("refund-bounds", "refunds.py", "def refund(tx, amount):\n    if tx:\n        send(amount)", [1]),
    ("refund-bounds", "refunds.py", "def refund(tx, amount):\n    if amount <= 0:\n        raise ValueError\n    send(amount)", [1]),
    ("refund-bounds", "refund.js", "function refund(tx, amount) {\n  return api.send(tx, amount);\n}", [1]),
    ("payment-status", "payment.py", "def charge(o):\n    try:\n        send(o)\n        o.status = 'PAID'\n    except IOError:\n        retry(o)", [1]),
    ("unbounded-buffer", "a.cpp", "void f(char* s) {\n    char d[16];\n    strcpy(d, s);\n}", [3]),
    ("blocking-delay", "a.ino", "void setup() { delay(500); }\nvoid loop() {\n    delay(2000);\n}", [3]),
    ("serial-wait", "a.ino", "void setup() {\n    while (!Serial) { ; }\n}", [2]),
    ("js-eval", "a.js", 'eval("var x = " + userInput);', [1]),
    ("js-eval", "a.js", "const f = new Function(body);\nwindow.eval(body);", [1, 2]),
    ("js-exec", "a.js", "const { exec } = require('child_process');\nexec('ls ' + dir);", [2]),
    ("js-exec", "a.ts", "import * as cp from 'node:child_process';\ncp.execSync(`rm ${file}`);", [2]),
    ("js-exec", "a.js", "require('child_process').exec(cmd);", [1]),
    ("shell-rm", "a.sh", 'rm -rf "$DIR"/cache', [1]),
    ("shell-rm", "a.sh", "cd /tmp && rm -fr ${DIR}", [1]),
    ("shell-eval", "a.sh", 'eval "$CMD"', [1]),
    ("sql-password", "a.sql", "CREATE TABLE u (\n  password VARCHAR(50)\n);", [2]),
]

NEGATIVE = [
    ("secret", "config.py", 'password = "placeholder"'),
    ("secret", "config.py", 'api_key = "your-api-key-here"'),
    ("secret", "config.py", 'token = "csrf_token"'),
    ("secret", "config.py", 'password = os.environ["DB_PASSWORD"]'),
    ("sql-injection", "dao.py", 'cursor.execute("SELECT * FROM t WHERE id = ?", (user_id,))'),
    ("sql-injection", "dao.py", 'cursor.execute(f"SELECT 1", {"id": user_id})'),
    ("sql-injection", "dao.py", 'execute(f"selected {n} rows, update pending")'),
    ("sql-injection", "dao.py", '# cursor.execute(f"SELECT * FROM t WHERE id = {x}")'),
    ("sql-injection", "dao.py", '"""Never write cursor.execute(f\'SELECT * FROM t WHERE id = {x}\')"""'),
    ("pickle", "a.py", "import json\njson.loads(data)"),
    ("os-system", "a.py", 'import os\nos.system("cls")'),
    ("py-random", "a.py", "import random\ntoken = load()\ndelay = random.random()"),
    ("py-random", "a.py", "import random\nkey = random.choice(list(d))"),
    ("py-random", "a.py", "import random\ndef refresh_token():\n    delay = random.random()"),
    ("py-random", "a.py", "import secrets\ntoken = secrets.choice(chars)"),
    ("js-random", "a.jsx", "const row = <li key={Math.random()} />;"),
    ("js-random", "a.js", "const monkey = Math.random();"),
    ("js-random", "a.js", "// const token = Math.random()"),
    ("c-random", "a.c", "int keyboard_row = rand();"),
    ("silent-except", "a.py", "try:\n    f()\nexcept KeyError:\n    pass"),
    ("mutable-default", "a.py", "def f(x, items=None, n=(1, 2)):\n    return items"),
    ("float-money", "border.py", "fee = amount * 1.5"),
    ("float-money", "reorder.py", "fee = amount * 1.5"),
    ("float-money", "payment.py", "for attempt in range(3):\n    time.sleep(attempt * 0.5)"),
    ("float-money", "payment.py", 'tax = amount * Decimal("0.08")'),
    ("float-money", "payment.py", "total_cents = price_cents * quantity"),
    ("float-money", "payment.js", "// tax = amount * 0.08\nconst coffee = cups * 1.5;"),
    ("float-money", "payment.sql", "SELECT amount * 0.08 AS tax FROM t;"),
    ("refund-bounds", "refunds.py", "def refund(tx, amount):\n    if amount > tx.balance:\n        raise ValueError\n    send(amount)"),
    ("refund-bounds", "refunds.py", "def refund(tx, amount):\n    send(min(amount, tx.remaining))"),
    ("refund-bounds", "refunds.py", "def refund_status(refund_id):\n    return db.get(refund_id)"),
    ("refund-bounds", "refunds.py", "def refund(tx, amount):\n    raise NotImplementedError"),
    ("refund-bounds", "refund.js", "function refund(tx, amount) {\n  if (amount > tx.total) throw new Error();\n  send(amount);\n}"),
    ("payment-status", "payment.py", "def charge(o):\n    try:\n        send(o)\n        o.status = 'PAID'\n    except IOError:\n        o.status = 'FAILED'"),
    ("payment-status", "payment.py", "def recharge_battery(o):\n    try:\n        o.status = 'ON'\n    except IOError:\n        pass"),
    ("unbounded-buffer", "a.cpp", 'snprintf(d, sizeof(d), "%s", s);\n// strcpy(d, s)\n/* gets(d);\n   strcat(d, s); */\nputs("strcpy(x)");'),
    ("blocking-delay", "a.ino", "void setup() {\n    delay(1000);\n}\nvoid loop() { delay(10); }"),
    ("serial-wait", "a.ino", "while (!Serial && millis() < 3000) {}"),
    ("serial-wait", "a.ino", "while (!Serial) {\n    if (millis() > 3000) break;\n}"),
    ("js-eval", "a.js", "redis.eval(script);\nmedieval(x);\nlog('do not call eval(x)');\n/*\n eval(x)\n*/"),
    ("js-exec", "a.js", "const m = regex.exec(text);\nexec(text);"),
    ("js-exec", "a.js", "const cp = require('child_process');\nregex.exec(line);\ncp.execSync('git status');\ncp.execFile(bin, args);"),
    ("shell-rm", "a.sh", 'rm -rf "$DIR"\nrm -rf "${DIR:?}/cache"\nrm -rf build\n# rm -rf $DIR'),
    ("shell-rm", "a.sh", 'set -euo pipefail\nrm -rf "$DIR"/cache'),
    ("shell-eval", "a.sh", 'eval "$(ssh-agent -s)"\nretrieval $x'),
    ("sql-password", "a.sql", "password_hash VARCHAR(255),\npassword CHAR(60), -- bcrypt\n-- password VARCHAR(50)"),
]


def _ids(cases):
    return [f"{c[0]}-{i}" for i, c in enumerate(cases)]


def _lines(rule, file_name, code):
    title = RULES[rule].title
    return [r.line_number for r in RiskAnalyzer().analyze_file(file_name, code) if r.title == title]


@pytest.mark.parametrize("rule, file_name, code, expected", POSITIVE, ids=_ids(POSITIVE))
def test_rule_flags(rule, file_name, code, expected):
    assert _lines(rule, file_name, code) == expected


@pytest.mark.parametrize("rule, file_name, code", NEGATIVE, ids=_ids(NEGATIVE))
def test_rule_ignores(rule, file_name, code):
    assert _lines(rule, file_name, code) == []


def test_every_rule_has_a_positive_and_a_negative_case():
    assert {c[0] for c in POSITIVE} == set(RULES)
    assert {c[0] for c in NEGATIVE} == set(RULES)


def test_refund_check_is_judged_per_function():
    code = textwrap.dedent("""
        def refund_checked(tx, amount):
            if amount > tx.balance:
                raise ValueError
        def refund_unchecked(tx, amount):
            send(amount)
        async def partial_refund(tx, amount):
            await send(amount)
    """)
    risks = RiskAnalyzer().analyze_file("refund.py", code)
    assert [r.affected_symbol for r in risks] == ["refund_unchecked", "partial_refund"]


def test_one_finding_per_rule_and_line():
    assert _lines("float-money", "payment.py", "tax = amount * 1.1 + fee * 0.2 - 0.3") == [1]


@pytest.mark.parametrize("path, gated", [
    ("payment_service.py", True), ("src/orders/total.py", True), ("InvoiceService.py", True), ("api/refund-v2.py", True),
    ("border.py", False), ("reorder.py", False), ("disorderly/x.py", False),
])
def test_finance_rules_match_whole_path_words(path, gated):
    assert bool(_lines("float-money", path, "tax = amount * 0.1")) is gated


def test_finding_carries_rule_metadata():
    (risk,) = RiskAnalyzer().analyze_file("a.py", "def f(x=[]):\n    return x\n")
    rule = RULES["mutable-default"]
    assert (risk.category, risk.severity, risk.title, risk.remediation) == rule
    assert (risk.file_path, risk.line_number, risk.affected_symbol) == ("a.py", 1, "f")


def test_unparsable_python_still_gets_text_rules():
    risks = RiskAnalyzer().analyze_file("a.py", 'def broken(:\nAPI_KEY = "abcd1234efgh5678"\n')
    assert [r.title for r in risks] == [RULES["secret"].title]
