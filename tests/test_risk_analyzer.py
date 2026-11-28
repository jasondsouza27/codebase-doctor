"""
Unit tests for RiskAnalyzer static security and business logic checks.
"""

from codebase_doctor.risk_analyzer import RiskAnalyzer
from codebase_doctor.models import RiskCategory, RiskSeverity


def test_risk_analyzer_detects_secrets():
    code = 'API_KEY = "sk_live_1234567890abcdef12345"'
    analyzer = RiskAnalyzer()
    risks = analyzer.analyze_file("config.py", code)
    assert any("secret" in r.title.lower() or "credentials" in r.description.lower() for r in risks)


def test_risk_analyzer_detects_sql_injection():
    code = '''
def find_user(user_id):
    query = f"SELECT * FROM users WHERE id = '{user_id}'"
    cursor.execute(f"SELECT * FROM accounts WHERE id = {user_id}")
'''
    analyzer = RiskAnalyzer()
    risks = analyzer.analyze_file("dao.py", code)
    assert any("sql" in r.title.lower() for r in risks)


def test_risk_analyzer_detects_currency_float_math():
    code = '''
def calculate_tax(amount):
    return amount * 1.0825
'''
    analyzer = RiskAnalyzer()
    risks = analyzer.analyze_file("payment_service.py", code)
    assert any("currency" in r.title.lower() or "float" in r.title.lower() for r in risks)


def test_risk_analyzer_detects_command_injection():
    code = '''
import os
def run_cmd(user_input):
    os.system(user_input)
'''
    analyzer = RiskAnalyzer()
    risks = analyzer.analyze_file("runner.py", code)
    assert any("command" in r.title.lower() for r in risks)


def test_risk_analyzer_resets_refund_check_per_function():
    code = '''
def refund_checked(amount, balance):
    if amount <= balance:
        return amount
    raise ValueError("Exceeds balance")


def refund_unchecked(amount):
    return amount
'''
    analyzer = RiskAnalyzer()
    risks = analyzer.analyze_file("billing.py", code)
    refund_risks = [r for r in risks if "refund" in r.title.lower()]
    assert len(refund_risks) == 1
    assert refund_risks[0].affected_symbol == "refund_unchecked"


def test_risk_analyzer_ignores_comments_and_checks_non_payment_filenames():
    analyzer = RiskAnalyzer()

    comment_only = '# api_key = "sk_live_1234567890abcdef"\n'
    assert analyzer.analyze_file("settings.py", comment_only) == []

    js_comment_only = '// api_key = "sk_live_1234567890abcdef"\n'
    assert analyzer.analyze_file("settings.js", js_comment_only) == []

    tax_code = '''
def compute_tax(price):
    return price * 1.0825
'''
    tax_risks = analyzer.analyze_file("calculator.py", tax_code)
    assert any("float" in r.title.lower() or "currency" in r.title.lower() for r in tax_risks)

    math_code = '''
def identity_scale(x):
    return x * 1.0
'''
    assert analyzer.analyze_file("math_utils.py", math_code) == []


def test_risk_analyzer_avoids_substring_false_positives_for_financial_identifiers():
    analyzer = RiskAnalyzer()

    non_financial_py = '''
def score_syntax(syntax, feedback, coffee, accents, paramount):
    return (syntax * 1.5) + (feedback * 0.8) + (coffee * 1.25) + (accents * 0.5) + (paramount * 1.1)
'''
    assert analyzer.analyze_file("metrics.py", non_financial_py) == []

    non_financial_ts = '''
export function scoreFeedback(syntax: number, feedback: number, paramount: number): number {
    return syntax * 1.5 + feedback * 0.8 + paramount * 1.2;
}
'''
    assert analyzer.analyze_file("metrics.ts", non_financial_ts) == []

    compound_financial_py = '''
def apply_rates(unit_price, taxRate):
    return (unit_price * 1.08) + (taxRate * 0.5)
'''
    compound_risks = analyzer.analyze_file("pricing.py", compound_financial_py)
    assert any("float" in r.title.lower() or "currency" in r.title.lower() for r in compound_risks)


def test_risk_analyzer_non_python_float_and_multi_function_refund_checks():
    analyzer = RiskAnalyzer()

    ts_float_code = '''
export function computeCheckout(price: number): number {
    return price * 1.0825;
}
'''
    ts_risks = analyzer.analyze_file("checkout.ts", ts_float_code)
    assert any("float" in r.title.lower() or "currency" in r.title.lower() for r in ts_risks)

    ts_non_financial = '''
export function scaleVector(delta: number): number {
    return delta * 1.5;
}
'''
    assert analyzer.analyze_file("physics.ts", ts_non_financial) == []

    js_refund_code = '''
function refundChecked(amount, balance) {
    if (amount <= balance) {
        return amount;
    }
    throw new Error("Exceeds balance");
}

function refundUnchecked(amount) {
    return dispatchTransfer(amount);
}
'''
    refund_risks = analyzer.analyze_file("refunds.js", js_refund_code)
    refund_boundary = [r for r in refund_risks if "refund" in r.title.lower()]
    assert len(refund_boundary) == 1
    assert refund_boundary[0].affected_symbol == "refundUnchecked"


def test_risk_analyzer_multiline_braced_arrow_refund_functions():
    analyzer = RiskAnalyzer()

    ts_arrow_refunds = '''
export const refundOrderChecked = async (amount: number, cap: number): Promise<number> => {
    if (amount <= cap) {
        return amount;
    }
    throw new Error("Exceeds cap");
};

export const refundOrderUnchecked = async (amount: number): Promise<number> => {
    const payload = { amount };
    return dispatchTransfer(payload);
};
'''
    blocks = analyzer._extract_non_python_refund_blocks(ts_arrow_refunds)
    assert [name for _, name, _ in blocks] == ["refundOrderChecked", "refundOrderUnchecked"]
    assert "amount <= cap" in blocks[0][2]
    assert "dispatchTransfer(payload)" in blocks[1][2]

    risks = analyzer.analyze_file("refund_arrows.ts", ts_arrow_refunds)
    refund_boundary = [r for r in risks if "refund" in r.title.lower()]
    assert len(refund_boundary) == 1
    assert refund_boundary[0].affected_symbol == "refundOrderUnchecked"
