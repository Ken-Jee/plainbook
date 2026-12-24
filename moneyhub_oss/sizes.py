def size_text(size: int, up: bool = False) -> str:
    """A file size for people, such as `1.5 GB`. Round up what is needed and down what is free."""
    for unit, name in ((1 << 30, "GB"), (1 << 20, "MB"), (1 << 10, "KB")):
        if size >= unit:
            tenths = (size * 10 + (unit - 1 if up else 0)) // unit
            return f"{tenths // 10}{f'.{tenths % 10}' if tenths % 10 else ''} {name}"
    return "1 byte" if size == 1 else f"{size} bytes"
