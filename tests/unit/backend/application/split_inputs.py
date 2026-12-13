"""Build fresh raw split rules without running the production parser."""


def split_rule(
    split_type: str = "By Trial",
    *,
    unit: str = "Ratio",
    value: str = "0.2",
    is_option: bool | str | None = None,
) -> dict[str, object]:
    rule: dict[str, object] = {
        "split_type": split_type,
        "split_unit": unit,
        "value": value,
    }
    if is_option is not None:
        rule["is_option"] = is_option
    return rule
