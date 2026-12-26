"""
Category Rule Engine — Deterministic Rule-Based Category Assignment

Pure functions for evaluating transaction descriptions against a sorted rule set.
No database access; no side effects.
"""


def _amount_in_range(amount, rule: dict) -> bool:
    """True if the rule has no amount bounds, or abs(amount) is within them (inclusive).

    Bounds are plain dollar sizes (40 to 60 matches a -52.06 purchase). A
    bounded rule never matches when the amount is unknown.
    """
    min_amount = rule.get("min_amount")
    max_amount = rule.get("max_amount")
    if min_amount is None and max_amount is None:
        return True
    if amount is None:
        return False
    size = abs(float(amount))
    if min_amount is not None and size < float(min_amount):
        return False
    return max_amount is None or size <= float(max_amount)


def evaluate_category(description: str, rules: list, amount: float | None = None) -> str | None:
    """
    Deterministically evaluate a transaction against sorted rules. First match wins.

    Args:
        description: Transaction description to match against rules.
        rules: List of rule dicts with 'pattern' and 'category' keys and
               optional 'min_amount' / 'max_amount'.
               MUST be explicitly sorted by priority BEFORE calling.
        amount: Transaction amount (either sign), checked against rule bounds.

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
