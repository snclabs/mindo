"""What mindo says in its own words, in one place. What an LLM writes is not here."""

from mindo.tasks import TaskStatus
from mindo.words import APPROVE, DENY

_MOST_STEPS = 10
_NAMES = {"api": "API", "web": "웹 화면", "desktop": "앱 화면"}
_STATES = {
    TaskStatus.RUNNING: "진행 중입니다",
    TaskStatus.WAITING_ANSWER: "질문의 답을 기다리고 있습니다",
    TaskStatus.WAITING_APPROVAL: "승인을 기다리고 있습니다",
    TaskStatus.AT_LIMIT: "작업 한도에 닿아 멈춰 있습니다",
}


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


def was_it_done(what: str, hours: int) -> str:
    return (
        "일하는 중에 mindo 가 중단되어, 아래 일이 실제로 됐는지 확인하지 못했습니다."
        " 두 번 하지 않으려고 멈췄습니다.\n"
        f"> {what}\n"
        "확인해서 이 스레드에 알려 주세요. 되지 않았다면 다시 할지도 함께 적어 주세요."
        f" {hours}시간 안에 답이 없으면 취소합니다."
    )


def state_of(status: TaskStatus, place: int | None) -> str:
    """A status in words; place is that in the line of those that wait for their turn."""
    if status is TaskStatus.QUEUED:
        return f"차례를 기다리고 있습니다(대기 순서는 {place or 1}번째)"
    return _STATES.get(status, str(status))


def nothing_under_way() -> str:
    return "지금 진행 중인 작업이 없습니다."


def how_it_stands(
    task: int, state: str, doing: list[str], left: list[str], *, planned: bool
) -> str:
    lines = [f"작업 {task}: {state}"]
    lines += [f"지금: {step}" for step in doing]
    if left:
        lines += ["남은 계획:", *(f"- {step}" for step in left[:_MOST_STEPS])]
        if len(left) > _MOST_STEPS:
            lines.append(f"그 밖에 {len(left) - _MOST_STEPS}단계 더 있습니다.")
    elif not planned:
        lines.append("아직 계획을 세우는 중입니다.")
    return "\n".join(lines)


def task_line(task: int, state: str, title: str | None) -> str:
    about = f" — {title}" if title else ""
    return f"- 작업 {task}{' (다른 대화에서 요청)' if title is None else ''}: {state}{about}"


def under_way(lines: list[str], more: int) -> str:
    said = ["진행 중인 작업입니다.", *lines]
    if more > 0:
        said.append(f"그 밖에 {more}개 더 있습니다.")
    return "\n".join(said)


def the_plan(goal: str, criteria: list[str], steps: list[str]) -> str:
    return "\n".join(
        [
            f"이렇게 진행하겠습니다: {goal}",
            "완료 조건:",
            *(f"- {one}" for one in criteria),
            "단계:",
            *(f"{number}. {one}" for number, one in enumerate(steps, 1)),
        ]
    )


def a_question(question: str, hours: int) -> str:
    how = f"이 스레드에 답해 주시면 이어서 하겠습니다. {hours}시간 안에 답이 없으면 취소합니다."
    return f"{question}\n({how})"


def finished(report: str, checked: list[tuple[str, str]]) -> str:
    lines = [f"- {criterion}: {why}" for criterion, why in checked]
    return "\n".join([report, "", "확인한 것:", *lines])


def failed(done: str, why: str, needed: str | None) -> str:
    lines = ["작업을 끝내지 못했습니다.", f"한 일: {done}", f"원인: {why}"]
    lines.append(f"필요한 것: {needed or '원인을 확인한 뒤 다시 요청해 주세요.'}")
    return "\n".join(lines)


def not_shown_to_be_done(report: str, lacking: list[str]) -> str:
    return failed(
        report,
        "다 됐는지 확인하지 못했습니다. 근거를 대지 못한 완료 조건: " + ", ".join(lacking),
        "위 내용을 확인해 주시고, 모자란 것이 있으면 다시 요청해 주세요.",
    )


def so_far(
    done: list[str], changed: dict[str, int], failed: dict[str, int], unknown: dict[str, int]
) -> str:
    said = ", ".join(done) if done else "끝낸 단계가 없습니다."
    if changed:
        calls = ", ".join(f"{name} {count}번" for name, count in changed.items())
        said += f" 이미 실행한 것: {calls}."
    if failed:
        said += f" 해 보았으나 안 된 것: {', '.join(failed)}."
    if unknown:
        said += f" 됐는지 확인하지 못한 것: {', '.join(unknown)}."
    return said


def llm_does_nothing(said: str) -> str:
    return f"LLM 이 일을 이어가지 않았습니다. 마지막 말: {said or '(없음)'}"


def mindo_is_in_trouble(error: str) -> str:
    return f"mindo 안에서 오류가 났습니다: {error}"


def will_stop() -> str:
    return "멈추겠습니다. 이미 시작한 것만 마치고, 그때까지 한 일을 알리겠습니다."


def stopped(so_far: str) -> str:
    return f"멈췄습니다. 한 일: {so_far}"


def no_right_to_stop() -> str:
    return (
        "이 작업을 멈추거나 계속하게 할 권한이 없습니다. 요청한 사람이나 승인자가 할 수 있습니다."
    )


def will_not_begin() -> str:
    return "앞에 남기신 글의 일은 시작하지 않겠습니다."


def which_to_stop() -> str:
    return "어느 작업인지 알 수 없습니다. 멈출 작업의 스레드에 적어 주세요."


def nobody_answered(hours: int, so_far: str) -> str:
    return f"{hours}시간 동안 답이 없어 작업을 취소했습니다. 한 일: {so_far}"


def at_limit(what: str, so_far: str, hours: int) -> str:
    return (
        f"작업 한도에 닿아 멈췄습니다(지금까지 {what}). 한 일: {so_far}\n"
        "이어서 할까요? '계속' 또는 '그만'으로 답해 주세요."
        f" {hours}시간 안에 답이 없으면 취소합니다."
    )


def go_on_or_stop() -> str:
    return "'계속' 또는 '그만'으로 답해 주세요. 남긴 글은 이어서 할 때 함께 보겠습니다."


def going_on() -> str:
    return "이어서 하겠습니다."


def steps(count: int) -> str:
    return f"단계 {count}개"


def minutes(seconds: float) -> str:
    return f"{int(seconds // 60)}분"


def tokens(count: int) -> str:
    return f"LLM 토큰 {count:,}개"


_REVERSIBLE = {"yes": "예", "no": "아니요", "unknown": "알 수 없음"}
_DECIDED = {
    "approved": "승인되었습니다",
    "denied": "거절되었습니다",
    "expired": "답이 없어 만료되었습니다",
    "withdrawn": "작업이 끝나 거두었습니다",
}


def approval_wanted(
    number: int,
    task: int,
    requester: str,
    what: str,
    why: str,
    reversible: str,
    hours: int,
    *,
    without_number: bool,
) -> str:
    how = f"승인자가 '{APPROVE} {number}' 또는 '{DENY} {number}'이라고만 답하면 정해집니다"
    if without_number:
        how += "(이 스레드에서는 번호를 빼도 됩니다)"
    lines = [
        f"[승인 요청] 작업 {task}(요청한 사람: {requester})에 승인이 필요합니다.",
        f"할 일: {what}",
        f"되돌릴 수 있는지: {_REVERSIBLE.get(reversible, reversible)}",
        f"이유(mindo 의 설명): {why or '(적지 않음)'}",
        # The number comes last: whoever can name it has been sent all of it.
        f"승인 번호는 {number}번입니다. {how}. {hours}시간 안에 답이 없으면 하지 않습니다.",
    ]
    return chr(10).join(lines)


def decided(number: int, approved: bool, by: str) -> str:
    if approved:
        return f"{by} 님이 승인 요청 {number}번을 승인했습니다. 이어서 진행합니다."
    return f"{by} 님이 승인 요청 {number}번을 거절했습니다. 그 일은 하지 않습니다."


def nobody_approved(number: int, hours: int) -> str:
    return (
        f"{hours}시간 동안 답이 없어 승인 요청 {number}번이 만료되었습니다. 그 일은 하지 않습니다."
    )


def decided_already(number: int, status: str, by: str | None) -> str:
    who = f"({by})" if by and by != "mindo" else ""
    return f"승인 요청 {number}번은 이미 {_DECIDED.get(status, '끝났습니다')}{who}."


def no_right_to_approve() -> str:
    return "승인 권한이 없습니다. 승인자로 등록된 사람만 승인하거나 거절할 수 있습니다."


def no_such_approval(number: int) -> str:
    return f"승인 요청 {number}번은 없습니다. 번호를 확인해 주세요."


def not_approved_here(number: int) -> str:
    return f"승인 요청 {number}번은 그 요청의 스레드나 mindo 와의 1:1 대화에서 답해 주세요."


def nothing_to_approve() -> str:
    return "승인을 기다리는 일이 없습니다."


def approve_by_number(numbers: list[int]) -> str:
    which = ", ".join(f"'{APPROVE} {number}'" for number in numbers[:5])
    return f"어느 요청인지 분명하도록 번호를 함께 적어 주세요(예: {which})."


def not_asked_yet() -> str:
    return (
        "그 답을 쓸 때는 승인 요청이 아직 나가지 않았습니다. 요청을 읽은 뒤에 거기 적힌"
        " 번호와 함께 다시 답해 주세요."
    )


def not_to_the_letter(numbers: list[int]) -> str:
    return f"승인 답으로 보지 않았습니다. {approve_by_number(numbers)}"


def waits_for_approval(number: int | None) -> str:
    if number is None:
        return (
            "승인 요청을 보내고 있습니다. 이 글은 답으로 보지 않았습니다. 남긴 글은 그 뒤에"
            " 함께 보겠습니다. 그만두려면 '멈춰'라고 적어 주세요."
        )
    return (
        f"승인 요청 {number}번의 답을 기다리고 있습니다. 승인자가 '{APPROVE} {number}' 또는"
        f" '{DENY} {number}'이라고만 적어야 정해지며, 이 글은 답으로 보지 않았습니다."
        " 남긴 글은 그 뒤에 함께 보겠습니다. 그만두려면 '멈춰'라고 적어 주세요."
    )


_KINDS = {
    "pdf": "PDF",
    "pptx": "PowerPoint(.pptx)",
    "xlsx": "Excel(.xlsx)",
    "docx": "Word(.docx)",
    "md": "Markdown(.md)",
    "csv": "CSV",
    "txt": "TXT",
    "html": "HTML",
}


def cannot_make(kind: str, kinds: list[str], offer: str) -> str:
    named = ", ".join(_KINDS.get(one, one) for one in kinds)
    shown = "".join(char for char in kind if char.isalnum())[:20].upper() or "요청하신"
    return (
        f"{shown} 형식의 파일은 만들 수 없습니다. 만들 수 있는 형식: {named}."
        f" 대신 {_KINDS.get(offer, offer)} 파일로 만들어 드릴 수 있습니다."
    )


_AMISS = {
    "not_made": "파일을 만들지 못했습니다",
    "not_opened": "만든 파일이 열리지 않습니다",
    "no_page": "내용이 한 쪽도 없습니다",
    "lost": "깨진 글자(U+FFFD)가 있습니다",
    "box": "네모로 나오는 글자가 있습니다",
    "missing": "이 글이 빠졌습니다: {}",
    "more_missing": "그 밖에 {}곳이 더 빠졌습니다",
    "font": "글꼴 {}이(가) 파일에 들어 있지 않습니다",
}


def document_failed(name: str, times: int, amiss: list[tuple[str, str]]) -> str:
    head = f"'{name}' 파일을 {times}번 만들었으나 검사를 통과하지 못해 보내지 않았습니다."
    lines = [f"- {_AMISS[kind].format(what)}" for kind, what in amiss]
    return chr(10).join([head, "어긋난 점:", *lines])


def here_is(name: str) -> str:
    return f"'{name}' 파일입니다."
