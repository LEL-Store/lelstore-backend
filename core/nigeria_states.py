"""Canonical Nigerian states for seller delivery coverage.

The main store seeds `delivery_states` from the same 36 states + FCT. Sellers
must use exactly these names so coverage can be validated and compared
consistently across checkout, dashboards and reports.
"""

NIGERIAN_STATES = [
    "Abia", "Adamawa", "Akwa Ibom", "Anambra", "Bauchi", "Bayelsa", "Benue",
    "Borno", "Cross River", "Delta", "Ebonyi", "Edo", "Ekiti", "Enugu", "FCT",
    "Gombe", "Imo", "Jigawa", "Kaduna", "Kano", "Katsina", "Kebbi", "Kogi",
    "Kwara", "Lagos", "Nasarawa", "Niger", "Ogun", "Ondo", "Osun", "Oyo",
    "Plateau", "Rivers", "Sokoto", "Taraba", "Yobe", "Zamfara",
]

# Friendly aliases so a client sending "abuja" or "fct abuja" still works.
STATE_ALIASES = {
    "abuja": "FCT",
    "fct abuja": "FCT",
    "federal capital territory": "FCT",
    "federal capital territory abuja": "FCT",
}

_CANONICAL = {state.casefold(): state for state in NIGERIAN_STATES}


def normalize_state_name(value: str | None) -> str | None:
    """Return the canonical state name, or None when it is not recognised."""
    if not value:
        return None
    cleaned = " ".join(str(value).split())
    key = cleaned.casefold()
    if key in _CANONICAL:
        return _CANONICAL[key]
    return STATE_ALIASES.get(key)
