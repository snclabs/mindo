"""Names of files that can be kept and sent anywhere."""

import unicodedata

_LONGEST = 180  # bytes, so that a number of the version and the ending still fit
_NEVER = '<>:"/' + chr(92) + "|?*"
_RESERVED = {"con", "prn", "aux", "nul"} | {
    f"{one}{n}" for one in ("com", "lpt") for n in range(10)
}


def file_name(wanted: str, ending: str) -> str:
    """A name for a file with that ending, as close as can be to the wanted one."""
    name = "".join(
        " " if char in _NEVER or unicodedata.category(char)[0] in "CZ" else char
        for char in unicodedata.normalize("NFC", wanted)
    )
    name = " ".join(name.split())
    if name.lower().endswith(f".{ending}"):
        name = name[: -len(ending) - 1]
    name = name.strip(" .")
    while len(name.encode()) > _LONGEST:
        name = name[:-1]
    name = name.strip(" .")
    if not name or name.partition(".")[0].strip().lower() in _RESERVED:
        name = f"document {name}".strip()
    return f"{name}.{ending}"
