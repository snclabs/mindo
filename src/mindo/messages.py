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


def not_registered() -> str:
    return (
        "이 대화는 mindo 에 등록되어 있지 않아 요청을 받지 않습니다."
        " 운영자에게 등록을 요청해 주세요."
    )


def too_long(longest: int) -> str:
    return f"메시지가 너무 길어 앞의 {longest:,}자까지만 읽었습니다. 나머지는 나눠서 보내 주세요."


def all_cut_off(reasons: dict[str, str]) -> str:
    lines = [f"- {name}: {reason}" for name, reason in reasons.items()]
    return "\n".join(["[mindo] 등록된 모든 메신저에 연결할 수 없습니다.", *lines])
