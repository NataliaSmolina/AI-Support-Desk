"""Тексты сообщений бота."""

from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.utils.formatting import Bold, Italic, Text

START = "Здравствуйте! Какой у вас вопрос?"

HELP = (
    "Как пользоваться ботом:\n"
    "— напишите свой вопрос одним сообщением;\n"
    "— ответ придёт в этот чат;\n"
    "— /status покажет ваши обращения и их статус.\n\n"
    "Фото и файлы пока не обрабатываются — опишите вопрос текстом."
)

ONLY_TEXT = "Пока я понимаю только текст. Опишите, пожалуйста, вопрос словами."

def accepted(ticket_id: int) -> str:
    """Подтверждение приема сохраненного обращения."""
    return f"Вопрос получен, номер обращения #{ticket_id}. Ответ придёт в этот чат."


# База недоступна: вопрос не сохранился, клиент должен знать, что ждать нечего
SAVE_FAILED = "Не удалось принять вопрос. Попробуйте, пожалуйста, ещё раз через пару минут."

# Клиент прислал фото или файл с подписью: подпись приняли, само вложение – нет
ATTACHMENT_IGNORED = "⚠️ Вложение (фото или файл) не обрабатывается, учтён только текст подписи."

# --- Группа операторов ---

BUTTON_REPLY = "Ответить"
BUTTON_TAKE_TICKET = "Взять тикет"
BUTTON_CLOSE = "Закрыть тикет"
MY_TICKETS = "Ваши активные обращения"
NO_OPERATOR_TICKETS = "У вас нет активных обращений."
CANNOT_OPEN_OPERATOR_TICKET = "Обращение уже закрыто или недоступно."
OPERATOR_ASSIGNED_PREFIX = "Взял: "
OPERATOR_REPLIED_PREFIX = "Взял и обработал: "
CLOSE_TICKET_UNAVAILABLE = "Закрыть открытое обращение может только назначенный оператор."
TICKET_CLOSED = "Обращение закрыто."

PRIORITY_NAMES = {
    "low": "Низкий",
    "normal": "Обычный",
    "critical": "Критический",
}


def closed_notice(ticket_id: int) -> str:
    return f"Обращение #{ticket_id} закрыто. Если у вас есть новый вопрос, напишите сюда."


def card(
    question: str, ticket_id: int, *, reason: str | None = None, priority: str | None = None, followup: bool = False,
) -> str:
    reason = reason or "Требуется ответ оператора"
    priority_name = PRIORITY_NAMES.get(priority or "", "Не определен")
    heading = "Уточнение клиента" if followup else "Вопрос клиента"
    return f"Обращение #{ticket_id}\nПриоритет: {priority_name}\nПричина: {reason}\n\n{heading}:\n{question[:1800]}"


def card_without_operator_status(card_text: str) -> str:
    """Убирает строку о назначении с карточки."""
    status_prefixes = (OPERATOR_ASSIGNED_PREFIX, OPERATOR_REPLIED_PREFIX, "Обработал: ")
    title, _, body = card_text.partition("\n")
    if body.startswith(status_prefixes):
        # У старых карточек строка назначения стояла сразу под номером
        _, _, body = body.partition("\n")
        card_text = f"{title}\n{body}"
    content, separator, last_block = card_text.rpartition("\n\n")
    if separator and "\n" not in last_block and last_block.startswith(status_prefixes):
        card_text = content
    return card_text.rstrip()


def card_operator_status(card_text: str, operator_name: str, *, closed: bool = False) -> str:
    """Обновляет строку оператора на карточке."""
    name = " ".join(operator_name.split())
    prefix = OPERATOR_REPLIED_PREFIX if closed else OPERATOR_ASSIGNED_PREFIX
    status = f"{prefix}{name}"
    if closed:
        status = f"{TICKET_CLOSED}\n{status}"
    return f"{card_without_operator_status(card_text)}\n\n{status}"


# Всплывающие окна у оператора после нажатия кнопки
CLIENT_BLOCKED = "Не удалось отправить ответ. Код: 101"
REPLY_SEND_UNCONFIRMED = "Отправка не подтверждена. Код: 102"
CARD_OUTDATED = "Карточка устарела: ее кнопки больше не поддерживаются."
TICKET_UNAVAILABLE = "Не удалось получить обращение. Попробуйте позже."
TICKET_NOT_FOUND = "Обращение не найдено. Ответ не отправлен."
REPLY_SAVE_FAILED = "Ответ отправлен, но не сохранен в истории. Код: 204"
CARD_UPDATE_FAILED = "Ответ отправлен, карточка не обновлена. Код: 103"
NOT_OPERATOR = "Отвечать на заявки могут только операторы."
TICKET_USAGE = "Укажите номер обращения: /ticket №"
REPLY_PROMPT_PREFIX = "Напишите ответ на обращение #"
REPLY_LINK_INVALID = "Неверная ссылка на обращение."
REPLY_OPEN_FROM_CARD = "Снова нажмите «Ответить» на карточке обращения в группе."
REPLY_ALREADY_OPEN = "Сначала отправьте текущий ответ или отмените его через /cancel."
REPLY_TICKET_TAKEN = "Обращение уже взял другой оператор."
REPLY_TICKET_INACTIVE = "Обращение больше не ожидает вашего ответа."
REPLY_NOT_OPEN = "Нет активного ответа. Откройте обращение из карточки."
REPLY_CANCELLED = "Ввод ответа отменен. Обращение возвращено в очередь операторов."
TICKET_RETURNED_TO_QUEUE = "Обращение возвращено в очередь операторов."
RELEASE_TICKET_UNAVAILABLE = "Не удалось вернуть обращение в очередь. Оно уже изменилось."
REPLY_USE_PROMPT = "Ответьте на подсказку бота или отправьте /cancel."
REPLY_TEXT_REQUIRED = "Отправьте текст в ответ на подсказку бота."


def worker_result(ticket: dict) -> str:
    """Результат обработки для просмотра оператором."""
    decision = ticket.get("decision")
    if not decision:
        return "Результат обработки еще не готов."

    if decision == "escalate":
        reason = (ticket.get("decision_reason") or "").strip()
        if ticket.get("wants_human") and reason.casefold() == "клиент просит оператора":
            return "Нужен оператор."
        return f"Нужен оператор.\n{reason}" if reason else "Нужен оператор."

    if decision in {"draft", "auto"}:
        title = "Черновик ответа" if decision == "draft" else "Автоматический ответ"
        answer = (ticket.get("answer") or "").strip()
        if not answer:
            return f"{title} отсутствует."
        if len(answer) > 1500:
            answer = answer[:1499].rstrip() + "…"
        return f"{title}:\n{answer}"

    return "Неизвестное решение обработки."


def ticket_details(ticket: dict, messages: list[dict]) -> Text:
    """Карточка для команды /ticket, сообщения могут быть сокращены."""
    human = ticket["wants_human"]
    human_text = "Не определено" if human is None else ("Да" if human else "Нет")
    lines = [
        f"Обращение #{ticket['id']}",
        f"Статус: {ticket['status']}",
        f"Категория: {ticket['category'] or 'Не определена'}",
        f"Приоритет: {ticket['priority'] or 'Не определен'}",
        f"Настроение: {ticket['sentiment'] or 'Не определено'}",
        f"Просьба об операторе: {human_text}",
        f"\nРезультат обработки:\n{worker_result(ticket)}",
        "\nПоследние сообщения:",
    ]
    parts: list[str | Text] = ["\n".join(lines)]
    authors = {"client": Bold("Клиент"), "operator": Italic("Оператор"), "bot": "Бот"}
    for message in messages:
        author = authors.get(message["author"], message["author"])
        parts.extend(("\n", author, f": {message['text']}"))
    if not messages:
        parts.append("\nСообщений пока нет")
    return Text(*parts)


# --- Команда /status ---

# Подписи этапов обработки для клиента
STATUS_NAMES = {
    "new": "Новое",
    "processing": "В обработке",
    "ready": "Ответ готовится к отправке",
    "waiting_operator": "Ожидает оператора",
    "operator_processing": "В работе у оператора",
    "waiting_client": "Ожидаем ответа клиента",
    "closed": "Закрыто",
    "classified": "Разобрано",
    "failed": "Передано оператору",
}

# База хранит время в UTC, клиенту показываем московское
TIMEZONE = ZoneInfo("Europe/Moscow")

NO_TICKETS = "У вас пока нет обращений. Напишите свой вопрос одним сообщением."
STATUS_UNAVAILABLE = "Не удалось получить список обращений. Попробуйте позже."


def status_list(tickets: list[tuple[int, str, datetime]]) -> Text:
    """Ответ на /status: карточка на каждое обращение с номером, временем и статусом."""
    if not tickets:
        return Text(NO_TICKETS)
    parts = ["Ваши последние обращения:"]
    for ticket_id, status, created_at in tickets:
        local = created_at.astimezone(TIMEZONE)
        # Внутреннее значение неизвестного статуса клиенту не показываем
        name = STATUS_NAMES.get(status, "Уточняется")
        # Bold – жирный шрифт только для номера, остальное обычным текстом
        parts += ["\n\n", Bold(f"Обращение #{ticket_id}"), f"\n{local:%d.%m.%y, %H:%M}\nСтатус: {name}"]
    return Text(*parts)


def chat_ids(chat_id: int, thread_id: int | None) -> str:
    """Ответ на /chat_id — номера группы и темы для .env."""
    return f"OPERATOR_CHAT_ID={chat_id}\nOPERATOR_THREAD_ID={thread_id or ''}"


# Описания команд в меню бота (кнопка «Меню» рядом с полем ввода)
COMMAND_START = "Начать"
COMMAND_HELP = "Как пользоваться ботом"
COMMAND_STATUS = "Мои обращения"
