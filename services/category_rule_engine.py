"""
Category Rule Engine — Deterministic Rule-Based Category Assignment

Pure functions for evaluating transaction descriptions against a sorted rule set.
No database access; no side effects.
"""


def _amount_in_range(amount: float | None, rule: dict) -> bool:
    """
    Check a transaction amount against a rule's optional limits.

    Limits are inclusive and compare against the size of the transaction, so
    min 40 / max 60 matches a -50.0 purchase. A rule with a limit never
    matches when the amount is unknown.
    """
    min_amount = rule.get("min_amount")
    max_amount = rule.get("max_amount")
    if min_amount is None and max_amount is None:
        return True
    if amount is None:
        return False

    size = abs(amount)
    if min_amount is not None and size < min_amount:
        return False
    if max_amount is not None and size > max_amount:
        return False
    return True


def evaluate_category(description: str, rules: list, amount: float | None = None) -> str | None:
    """
    Deterministically evaluate a transaction against sorted rules.

    Args:
        description: Transaction description to match against rules.
        rules: List of rule dicts with 'pattern' and 'category' keys.
               Optional 'min_amount' / 'max_amount' keys limit the rule by amount.
               MUST be explicitly sorted by priority BEFORE calling.
        amount: Transaction amount (signed); needed for rules with amount limits.

    Returns:
        Matched category (str) or None if no rule matches.

    Pure function: same inputs → same output, no side effects.
    """
    if not description or not rules:
        return None

    description_lower = description.lower()

    for rule in rules:
        pattern = rule.get("pattern", "").lower()
        if not pattern:
            continue

        # Simple substring match (case-insensitive)
        if pattern in description_lower and _amount_in_range(amount, rule):
            return rule.get("category")

    return None


def apply_rules_to_description(description: str, rules: list, amount: float | None = None) -> str | None:
    """
    Alias for evaluate_category.
    
    Convenience function name for callers that prefer explicit wording.
    """
    return evaluate_category(description, rules, amount)
