"""Распознавание поздних ответов UCS («Задача: #212766 …»). Текст сообщения — данные, не разметка."""
import re

_TASK = re.compile(r"^[ \t]*Задача[ \t]*:[ \t]*#?[ \t]*([^\s#]+)[ \t]*$", re.IGNORECASE | re.MULTILINE)


def normalize(number: str) -> str:
    return number.strip().lstrip("#").strip().casefold()


def task_numbers(text: str) -> list[str]:
    """Номера из строк «Задача: #N» без повторов."""
    return list(dict.fromkeys(normalize(n) for n in _TASK.findall(text)))


def strip_task_line(text: str) -> str:
    """Содержание ответа без строки с номером: номер выводится в заголовке уведомления."""
    return re.sub(r"\n{3,}", "\n\n", _TASK.sub("", text)).strip() or text.strip()
