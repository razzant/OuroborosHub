"""Normalization for the connector's Words to notice setting."""


def normalize_words(value):
    # Match email-presence: the form uses lines; the saved setting is a list.
    if isinstance(value, str):
        value = value.splitlines()
    if not isinstance(value, list) or any(not isinstance(word, str) for word in value):
        raise ValueError("Words must be a list of plain strings")
    return [word.strip() for word in value if word.strip()]
