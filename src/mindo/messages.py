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


def no_right() -> str:
    return "요청할 권한이 없어 일을 시작하지 않았습니다. 운영자에게 요청자 등록을 부탁해 주세요."


def accepted() -> str:
    return "접수했습니다."


def accepted_without_llm() -> str:
    return "접수했습니다. 지금은 LLM 을 쓸 수 없어, 돌아오면 처리하겠습니다."


def understood(what: str) -> str:
    line = " ".join(what.split())
    line = line if len(line) <= 200 else line[:199] + "…"
    return f"요청으로 이해하고 진행하겠습니다: {line}"


def is_it_for_me(what: str) -> str:
    about = f"(제가 이해한 내용: {what})" if what else ""
    return f"제가 해 드릴 일인가요? {about}".strip() + chr(10) + "맞으면 이 스레드에 답해 주세요."


def call_me() -> str:
    return "답을 이해하지 못했습니다. 제가 할 일이면 저를 멘션해 주세요."


def too_long(longest: int) -> str:
    return f"메시지가 너무 길어 앞의 {longest:,}자까지만 읽었습니다. 나머지는 나눠서 보내 주세요."


def all_cut_off(reasons: dict[str, str]) -> str:
    lines = [f"- {name}: {reason}" for name, reason in reasons.items()]
    return "\n".join(["[mindo] 등록된 모든 메신저에 연결할 수 없습니다.", *lines])


def in_line(place: int) -> str:
    return (
        "지금은 다른 작업을 하고 있어 대기열에 넣었습니다."
        f" 대기 순서는 {place}번째이고, 차례가 되면 바로 시작합니다."
    )


def was_it_done(what: str) -> str:
    return (
        "일하는 중에 mindo 가 중단되어, 아래 일이 실제로 됐는지 확인하지 못했습니다."
        " 두 번 하지 않으려고 멈췄습니다.\n"
        f"> {what}\n"
        "확인해서 이 스레드에 알려 주세요. 되지 않았다면 다시 할지도 함께 적어 주세요."
    )
