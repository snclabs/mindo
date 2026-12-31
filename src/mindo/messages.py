"""What mindo says in its own words, in one place. What an LLM writes is not here."""

_NAMES = {"api": "API", "web": "웹 화면", "desktop": "앱 화면"}


def way(mode: str) -> str:
    return _NAMES.get(mode, mode)


def cut_off(messenger: str, mode: str, reason: str) -> str:
    return (
        f"[연결 끊김] 메신저 '{messenger}'에 연결할 수 없습니다({way(mode)}).\n"
        f"원인: {reason}\n다시 연결을 계속 시도하고, 연결되면 알리겠습니다."
    )


def back_again(messenger: str, mode: str, minutes: int) -> str:
    return (
        f"[다시 연결됨] 메신저 '{messenger}'에 다시 연결했습니다({way(mode)}).\n"
        f"약 {max(1, minutes)}분 동안 끊겨 있었습니다."
    )


def all_cut_off(reasons: dict[str, str]) -> str:
    lines = [f"- {name}: {reason}" for name, reason in reasons.items()]
    return "\n".join(["[mindo] 등록된 모든 메신저에 연결할 수 없습니다.", *lines])
