from datetime import datetime, timedelta, timezone
import json
import requests
import base64
import io

from telegram import Update, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from api_keys import TELEGRAM_TOKEN  # API_TOKEN больше не нужен

# ---------------------- Bitrix24 настройки ----------------------

BITRIX24_WEBHOOK = "https://b24-nbrmox.bitrix24.ru/rest/8/b0d8bggfad295n2w"
BITRIX24_PROJECT_ID = 22  # GROUP_ID
BITRIX24_DEFAULT_RESPONSIBLE_ID = 2  # при необходимости можно поменять

# Статус задачи "завершена" (в Bitrix24 по умолчанию 5)
BITRIX24_STATUS_COMPLETED = 5


class Bitrix24Manager:
    def __init__(self, webhook_url: str, project_id: int):
        self.webhook_url = webhook_url.rstrip("/")
        self.project_id = project_id

    def call_method(self, method: str, params=None):
        """Вызов метода API Битрикс24"""
        if params is None:
            params = {}

        url = f"{self.webhook_url}/{method}"

        try:
            response = requests.post(url, json=params, timeout=30)

            if response.status_code == 200:
                return response.json()
            else:
                raise Exception(f"HTTP ошибка {response.status_code}: {response.text}")

        except requests.exceptions.RequestException as e:
            raise Exception(f"Ошибка сети: {e}")

    # ---- Утилиты для задач ----

    def list_tasks(self):
        """
        Получить все задачи в проекте (группе).
        Возвращает список словарей задач.
        """
        result = self.call_method(
            "tasks.task.list",
            {
                "filter": {
                    "GROUP_ID": self.project_id,
                },
                "select": [
                    "ID",
                    "TITLE",
                    "DESCRIPTION",
                    "CREATED_DATE",
                    "CREATED_BY",
                    "RESPONSIBLE_ID",
                    "DEADLINE",
                    "STATUS",
                    "CLOSED_DATE",
                ],
                "order": {"ID": "desc"},
            },
        )

        tasks = result.get("result", {}).get("tasks", [])
        return tasks

    def create_task(self, title: str, description: str, deadline_dt: datetime | None):
        """
        Создать задачу в Bitrix24.
        deadline_dt — datetime в локальном времени, можно None.
        """
        fields = {
            "TITLE": title,
            "DESCRIPTION": description,
            "GROUP_ID": self.project_id,
            "RESPONSIBLE_ID": BITRIX24_DEFAULT_RESPONSIBLE_ID
        }

        if deadline_dt is not None:
            # Bitrix ожидает строку формата ISO 8601
            fields["DEADLINE"] = deadline_dt.isoformat()

        result = self.call_method("tasks.task.add", {"fields": fields})

        if "error" in result:
            raise Exception(f"Ошибка при создании задачи: {result['error']}")

        # В новых версиях Bitrix24 REST результат обычно в result.task.id или просто result
        task_id = result.get("result", {}).get("task", {}).get("id") or result.get(
            "result"
        )
        return task_id

    def update_task_fields(self, task_id: int | str, fields: dict):
        """
        Обновление полей задачи.
        """
        result = self.call_method(
            "tasks.task.update",
            {
                "taskId": int(task_id),
                "fields": fields,
            },
        )
        if "error" in result:
            raise Exception(f"Ошибка при обновлении задачи: {result['error']}")
        return result

    def attach_file_to_task(self, task_id: int | str, file_data: bytes, file_name: str):
        """
        Прикрепить файл к задаче в Bitrix24.

        Args:
            task_id: ID задачи
            file_data: байты файла
            file_name: имя файла
        """
        # Кодируем файл в base64
        file_base64 = base64.b64encode(file_data).decode('utf-8')

        # Загружаем файл в Bitrix24 и прикрепляем к задаче
        result = self.call_method(
            "tasks.task.files.add",
            {
                "taskId": int(task_id),
                "fields": {
                    "FILE": {
                        "fileData": [file_name, file_base64]
                    }
                }
            }
        )

        if "error" in result:
            raise Exception(f"Ошибка при прикреплении файла к задаче: {result['error']}")

        return result

# Инициализация менеджера Bitrix24
bitrix24_manager = Bitrix24Manager(BITRIX24_WEBHOOK, BITRIX24_PROJECT_ID)

# ---------------------- Telegram состояния ----------------------

TASK_TITLE = 1
TASK_FILE = 2
TASK_DEADLINE = 3
TASK_TIME = 4
TASK_SELECTION = 5
NEW_TASK_TITLE = 6
ACTION_SELECTION = 7
NEW_DEADLINE = 8
DELETE_TASK_SELECTION = 9


# ---------------------- Хендлеры Telegram-бота ----------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    keyboard = [
        ["Все задачи"],
        ["Новая задача", "Удалить задачу", "Изменить задачу"],
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text(
        "Добро пожаловать! Выберите команду из меню ниже:",
        reply_markup=reply_markup,
    )


# ---------- Просмотр задач ----------

def _parse_bitrix_datetime(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    try:
        # Bitrix обычно возвращает в виде '2026-01-15T13:45:00+03:00'
        return datetime.fromisoformat(dt_str)
    except Exception:
        return None


async def get_tasks_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Аналог прежнего get_tasks_summary, но по Bitrix24.
    Выводит все активные задачи (не завершённые) в проекте.
    """
    try:
        tasks = bitrix24_manager.list_tasks()
        message = ""

        for task in tasks:
            status = int(task.get("status", 0))
            if status == BITRIX24_STATUS_COMPLETED:
                continue  # пропускаем завершённые

            title = task.get("title", "Нет названия")
            created_str = task.get("createdDate")
            created_dt = _parse_bitrix_datetime(created_str)
            readable_time = (
                created_dt.strftime("%d.%m.%Y %H:%M") if created_dt else "Неизвестно"
            )

            created_by = task.get("createdBy", "Неизвестный создатель")

            message += (
                f"Название: {title}\n"
                f"Время появления: {readable_time}\n"
                f"Создано (ID): {created_by}\n"
                f"{'-' * 40}\n"
            )

        await update.message.reply_text(message if message else "Нет задач для отображения 🛑")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении задач из Bitrix24: {e}")


async def get_user_tasks_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Выводит задачи, в DESCRIPTION которых содержится Telegram ID пользователя.
    """
    user_id = update.message.from_user.id

    try:
        tasks = bitrix24_manager.list_tasks()
        message = ""

        for task in tasks:
            status = int(task.get("status", 0))
            if status == BITRIX24_STATUS_COMPLETED:
                continue

            description = task.get("description", "") or ""
            if f"{user_id}" in description:
                title = task.get("title", "Нет названия")

                created_str = task.get("createdDate")
                created_dt = _parse_bitrix_datetime(created_str)
                readable_time = (
                    created_dt.strftime("%d.%m.%Y %H:%M") if created_dt else "Неизвестно"
                )

                deadline_dt = _parse_bitrix_datetime(task.get("deadline"))
                deadline_time = (
                    deadline_dt.strftime("%d.%m.%Y %H:%M") if deadline_dt else "Нет дедлайна"
                )

                message += (
                    f"Название: {title}\n"
                    f"Время появления: {readable_time}\n"
                    f"Дедлайн: {deadline_time}\n"
                    f"Создано: {description}\n"
                    f"{'-' * 40}\n"
                )

        await update.message.reply_text(message if message else "Нет задач, созданных вами 🛑")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении задач из Bitrix24: {e}")

    keyboard = [
        ["Все задачи"],

        ["Новая задача", "Удалить задачу", "Изменить задачу"],
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
    await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)


# ---------- Периодическая проверка задач ----------

async def check_task_completion(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Периодическая проверка задач в Bitrix24.
    Логика:
    - уведомление о выполнении задачи (раньше/позже дедлайна);
    - уведомление, если нет дедлайна;
    - уведомление при смене дедлайна;
    - уведомление при появлении ответственного (взята в работу).
    """
    try:
        tasks = bitrix24_manager.list_tasks()

        previous_deadlines = context.bot_data.setdefault("previous_deadlines", {})
        completed_tasks = context.bot_data.setdefault("completed_tasks", set())
        assigned_tasks = context.bot_data.setdefault("assigned_tasks", {})

        for task in tasks:
            task_id = str(task.get("id"))
            status = int(task.get("status", 0))
            description = task.get("description", "") or ""

            # Telegram ID в конце description: "Telegram ID: <id>"
            user_id = None
            if "Telegram ID:" in description:
                try:
                    user_id = description.split("Telegram ID:")[-1].strip()
                except Exception:
                    user_id = None

            if not user_id:
                print(f"Задача '{task.get('title', 'Нет названия')}' пропущена: нет user_id")
                continue

            title = task.get("title", "Нет названия")
            responsible_id = task.get("responsibleId")

            deadline_dt = _parse_bitrix_datetime(task.get("deadline"))
            deadline_str = (
                deadline_dt.strftime("%d.%m.%Y %H:%M") if deadline_dt else "Нет дедлайна"
            )

            print(
                f"Проверка задачи: {title}, ID: {task_id}, "
                f"status={status}, responsible={responsible_id}, deadline={deadline_str}"
            )

            # --- Проверка выполнения задачи ---
            is_completed = status == BITRIX24_STATUS_COMPLETED
            if is_completed and task_id not in completed_tasks and "Удалена пользователем" not in description:
                closed_dt = _parse_bitrix_datetime(task.get("closedDate"))
                if closed_dt is None:
                    closed_dt = datetime.now(timezone.utc)

                message = f"Задача '{title}' выполнена ✅"

                if deadline_dt:
                    try:
                        # Предполагаем, что deadline_dt в локальном времени,
                        # переводим в UTC для сравнения
                        if deadline_dt.tzinfo is None:
                            deadline_dt_utc = deadline_dt.replace(tzinfo=timezone.utc)
                        else:
                            deadline_dt_utc = deadline_dt.astimezone(timezone.utc)

                        completed_at = closed_dt

                        if completed_at < deadline_dt_utc:
                            time_diff = deadline_dt_utc - completed_at
                            total_hours = time_diff.total_seconds() / 3600
                            days = int(total_hours // 24)
                            hours = round(total_hours % 24, 2)

                            if days > 0:
                                message += f"\nЗадача выполнена на {days} дн. {hours} ч. раньше срока! 🎉"
                            else:
                                message += f"\nЗадача выполнена на {hours} ч. раньше срока! 🎉"
                        elif completed_at > deadline_dt_utc:
                            time_diff = completed_at - deadline_dt_utc
                            total_hours = time_diff.total_seconds() / 3600
                            days = int(total_hours // 24)
                            hours = round(total_hours % 24, 1)

                            if days > 0:
                                message += f"\nЗадача выполнена с опозданием на {days} дн. {hours} ч. ⚠️"
                            else:
                                message += f"\nЗадача выполнена с опозданием на {hours} ч. ⚠️"
                    except Exception as e:
                        print(f"Ошибка при расчёте времени для задачи '{title}': {e}")

                try:
                    await context.bot.send_message(chat_id=int(user_id), text=message)
                    completed_tasks.add(task_id)
                    print(f"Уведомление о выполнении задачи '{title}' отправлено.")
                except Exception as e:
                    print(f"Ошибка при отправке сообщения для задачи '{title}': {e}")

            # --- Проверка отсутствия дедлайна ---
            if not deadline_dt and status != BITRIX24_STATUS_COMPLETED:
                try:
                    await context.bot.send_message(
                        chat_id=int(user_id),
                        text=f"У задачи '{title}' требуется сменить дедлайн. Пожалуйста, установите его 🛑",
                    )
                    print(
                        f"Уведомление о необходимости смены дедлайна для задачи '{title}' отправлено."
                    )
                except Exception as e:
                    print(f"Ошибка при отправке сообщения для задачи '{title}': {e}")

            # --- Проверка изменения дедлайна ---
            if deadline_dt:
                current_deadline_str = deadline_dt.strftime("%d.%m.%Y %H:%M")

                if task_id in previous_deadlines:
                    previous_deadline = previous_deadlines[task_id]
                    if previous_deadline != current_deadline_str:
                        try:
                            await context.bot.send_message(
                                chat_id=int(user_id),
                                text=(
                                    f"У задачи '{title}' сменился дедлайн "
                                    f"с {previous_deadline} на {current_deadline_str} ‼️"
                                ),
                            )
                            print(
                                f"Уведомление о смене дедлайна для задачи '{title}' отправлено."
                            )
                        except Exception as e:
                            print(
                                f"Ошибка при отправке сообщения о смене дедлайна для '{title}': {e}"
                            )

                previous_deadlines[task_id] = current_deadline_str

            # --- Проверка появления ответственного (взята в работу) ---
            if responsible_id:
                if task_id not in assigned_tasks:
                    try:
                        await context.bot.send_message(
                            chat_id=int(user_id),
                            text=f"Задача '{title}' взята в работу ✅",
                        )
                        assigned_tasks[task_id] = responsible_id
                        print(
                            f"Уведомление о взятии в работу задачи '{title}' отправлено."
                        )
                    except Exception as e:
                        print(
                            f"Ошибка при отправке сообщения о взятии в работу для '{title}': {e}"
                        )
                else:
                    # Уже уведомляли
                    pass

    except Exception as e:
        print(f"Ошибка при проверке выполнения задач: {e}")


# ---------- Создание задачи ----------

async def start_task_creation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text(
        "Пожалуйста, введите название задачи:",
        reply_markup=ReplyKeyboardRemove(),
    )
    return TASK_TITLE


async def save_task_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["title"] = update.message.text

    keyboard = [["Пропустить"]]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text(
        "Теперь прикрепите файл документа или фото, если необходимо, "
        "или нажмите 'Пропустить', чтобы продолжить без файла.",
        reply_markup=reply_markup,
    )
    return TASK_FILE


async def save_task_file(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.message.document:
        document = update.message.document
        file_id = document.file_id
        file_name = document.file_name or "document"
        context.user_data["file_id"] = file_id
        context.user_data["file_type"] = "document"
        context.user_data["file_name"] = file_name  # сохраняем имя файла

        target_chat_id = -1002355504995
        await context.bot.send_document(chat_id=target_chat_id, document=file_id)

    elif update.message.photo:
        photo = update.message.photo[-1]
        file_id = photo.file_id
        context.user_data["file_id"] = file_id
        context.user_data["file_type"] = "photo"
        context.user_data["file_name"] = "photo.jpg"  # сохраняем имя файла

        target_chat_id = -1002355504995
        await context.bot.send_photo(chat_id=target_chat_id, photo=file_id)

    elif update.message.text and update.message.text.lower() == "пропустить":
        context.user_data["file_id"] = None
        context.user_data["file_type"] = None
        context.user_data["file_name"] = None
    else:
        await update.message.reply_text(
            "Пожалуйста, прикрепите файл документа или фото, или введите 'пропустить'."
        )
        return TASK_FILE

    keyboard = [
        ["Сегодня", "Завтра"],
        ["2 дня", "Нет срочности"],
        ["Назад"],
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text("Пожалуйста, выберите дату дедлайна:", reply_markup=reply_markup)
    return TASK_DEADLINE


async def save_task_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deadline_choice = update.message.text

    if deadline_choice == "Назад":
        keyboard = [["Пропустить"]]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text(
            "Теперь прикрепите файл документа, если необходимо, "
            "или нажмите 'Пропустить', чтобы продолжить без файла.",
            reply_markup=reply_markup,
        )
        return TASK_FILE

    today = datetime.now().date()

    if deadline_choice == "Сегодня":
        deadline_date = today
    elif deadline_choice == "Завтра":
        deadline_date = today + timedelta(days=1)
    elif deadline_choice == "2 дня":
        deadline_date = today + timedelta(days=2)
    elif deadline_choice == "Нет срочности":
        deadline_date = today + timedelta(days=5)
        context.user_data["deadline_date"] = deadline_date
        context.user_data["time_choice"] = "12:00-14:00"
        return await save_task_time(update, context)
    else:
        await update.message.reply_text(
            "Неверный выбор. Пожалуйста, выберите дату дедлайна из предложенных вариантов 🛑"
        )
        return TASK_DEADLINE

    context.user_data["deadline_date"] = deadline_date

    keyboard = [
        ["10:00-12:00", "12:00-14:00"],
        ["14:00-16:00", "16:00-18:00"],
        ["Другой день"],
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text("Пожалуйста, выберите время дедлайна:", reply_markup=reply_markup)
    return TASK_TIME


async def save_task_time(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    time_choice = context.user_data.get("time_choice", update.message.text)

    if time_choice == "Другой день":
        keyboard = [
            ["Сегодня", "Завтра"],
            ["2 дня", "Нет срочности"],
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Пожалуйста, выберите дату дедлайна:", reply_markup=reply_markup)
        return TASK_DEADLINE

    title = context.user_data["title"]
    deadline_date = context.user_data["deadline_date"]
    user_id = update.message.from_user.id
    name_id = update.message.from_user.full_name

    time_mapping = {
        "10:00-12:00": "10:00",
        "12:00-14:00": "12:00",
        "14:00-16:00": "14:00",
        "16:00-18:00": "16:00",
    }

    if time_choice not in time_mapping:
        await update.message.reply_text(
            "Неверный выбор. Пожалуйста, выберите время дедлайна из предложенных вариантов 🛑"
        )
        return TASK_TIME

    if deadline_date is not None:
        deadline_str = f"{deadline_date.strftime('%d.%m.%Y')} {time_mapping[time_choice]}"
        deadline_datetime = datetime.strptime(deadline_str, "%d.%m.%Y %H:%M")

        if deadline_datetime <= datetime.now():
            await update.message.reply_text(
                "Дедлайн должен быть в будущем. Пожалуйста, выберите корректный дедлайн 🛑"
            )
            return TASK_TIME
    else:
        deadline_datetime = None
        deadline_str = None

    # Формируем описание так же, как раньше (с ФИО и Telegram ID)
    description = f"Создано {name_id} Telegram ID: {user_id}"

    try:
        bitrix24_manager.create_task(title=title, description=description, deadline_dt=deadline_datetime)
    except Exception as e:
        await update.message.reply_text(f"Ошибка при создании задачи в Bitrix24: {e}")
        return ConversationHandler.END

    # Пересылка файла в чат после создания
    # Пересылка файла в чат после создания
    file_id = context.user_data.get("file_id")
    file_type = context.user_data.get("file_type")

    if file_id:
        target_chat_id = -1002355504995
        msg_text = (
            f"Задача '{title}' создана с дедлайном "
            f"{deadline_str if deadline_datetime else 'без срочности'}."
        )

        try:
            task_id = bitrix24_manager.create_task(title=title, description=description, deadline_dt=deadline_datetime)

            # Если есть файл, загружаем его в Bitrix24 и прикрепляем к задаче
            file_id = context.user_data.get("file_id")
            file_type = context.user_data.get("file_type")
            file_name = context.user_data.get("file_name")

            if file_id and task_id:
                try:
                    # Скачиваем файл из Telegram
                    file = await context.bot.get_file(file_id)
                    file_data = await file.download_as_bytearray()

                    # Прикрепляем файл к задаче в Bitrix24
                    bitrix24_manager.attach_file_to_task(
                        task_id=task_id,
                        file_data=bytes(file_data),
                        file_name=file_name or "file"
                    )
                    print(f"Файл '{file_name}' успешно прикреплен к задаче {task_id} в Bitrix24")
                except Exception as e:
                    print(f"Ошибка при прикреплении файла к задаче в Bitrix24: {e}")
                    # Не прерываем выполнение, просто логируем ошибку

        except Exception as e:
            await update.message.reply_text(f"Ошибка при создании задачи в Bitrix24: {e}")
            return ConversationHandler.END

    keyboard = [
        ["Все задачи"],
        ["Новая задача", "Удалить задачу", "Изменить задачу"],
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text(
        f"Задача '{title}' создана с дедлайном "
        f"{deadline_str if deadline_datetime else 'без срочности'}.",
        reply_markup=reply_markup,
    )

    return ConversationHandler.END


# ---------- Изменение задачи ----------

async def collect_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.message.from_user.id

    try:
        tasks = bitrix24_manager.list_tasks()
        user_tasks = [
            t
            for t in tasks
            if f"{user_id}" in (t.get("description", "") or "")
               and int(t.get("status", 0)) != BITRIX24_STATUS_COMPLETED
        ]

        if not user_tasks:
            await update.message.reply_text("Нет задач, созданных вами и не выполненных.")
            keyboard = [
                ["Все задачи"],
                ["Новая задача", "Удалить задачу", "Изменить задачу"],
            ]
            reply_markup = ReplyKeyboardMarkup(
                keyboard, one_time_keyboard=True, resize_keyboard=True
            )
            await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
            return ConversationHandler.END

        keyboard = [[t.get("title", "Нет названия")] for t in user_tasks]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

        await update.message.reply_text("Выберите задачу для изменения:", reply_markup=reply_markup)
        return TASK_SELECTION

    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении задач из Bitrix24: {e}")
        return ConversationHandler.END


async def select_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    selected_title = update.message.text
    context.user_data["selected_title"] = selected_title

    keyboard = [["Изменить название", "Изменить сроки"]]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text("Выберите действие:", reply_markup=reply_markup)
    return ACTION_SELECTION


async def select_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    action = update.message.text

    if action == "Изменить название":
        await update.message.reply_text("Сформулируйте новое название задачи:")
        return NEW_TASK_TITLE
    elif action == "Изменить сроки":
        keyboard = [
            ["Сегодня", "Завтра"],
            ["2 дня", "Нет срочности"],
            ["Назад"],
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Пожалуйста, выберите дату дедлайна:", reply_markup=reply_markup)
        return NEW_DEADLINE
    else:
        await update.message.reply_text(
            "Неверный выбор. Пожалуйста, выберите действие из предложенных вариантов."
        )
        return ACTION_SELECTION


async def update_task_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    new_title = update.message.text
    selected_title = context.user_data["selected_title"]

    try:
        tasks = bitrix24_manager.list_tasks()
        task_id = None

        for task in tasks:
            if task.get("title") == selected_title:
                task_id = task.get("id")
                break

        if task_id:
            bitrix24_manager.update_task_fields(task_id, {"TITLE": new_title})

            current_time = datetime.now().strftime("%d.%m.%Y %H:%M:%S")

            target_chat_id = -1002355504995
            message_text = (
                f"Задача '{selected_title}' изменилась пользователем на '{new_title}'.\n"
                f"Время изменения: {current_time}"
            )
            await context.bot.send_message(chat_id=target_chat_id, text=message_text)

            await update.message.reply_text("Название задачи обновлено✅")
        else:
            await update.message.reply_text("Задача с указанным названием не найдена.")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при обновлении задачи в Bitrix24: {e}")

    keyboard = [
        ["Все задачи"],
        ["Новая задача", "Удалить задачу", "Изменить задачу"],
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
    await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)

    return ConversationHandler.END


async def update_task_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deadline_choice = update.message.text
    selected_title = context.user_data["selected_title"]

    today = datetime.now().date()

    if deadline_choice == "Сегодня":
        deadline_date = today
    elif deadline_choice == "Завтра":
        deadline_date = today + timedelta(days=1)
    elif deadline_choice == "2 дня":
        deadline_date = today + timedelta(days=2)
    elif deadline_choice == "Нет срочности":
        deadline_date = today + timedelta(days=5)
    else:
        await update.message.reply_text(
            "Неверный выбор. Пожалуйста, выберите дату дедлайна из предложенных вариантов🛑"
        )
        return NEW_DEADLINE

    deadline_str = f"{deadline_date.strftime('%d.%m.%Y')} 12:00"
    deadline_datetime = datetime.strptime(deadline_str, "%d.%m.%Y %H:%M")

    if deadline_datetime <= datetime.now():
        await update.message.reply_text(
            "Дедлайн должен быть в будущем. Пожалуйста, выберите корректный дедлайн🛑"
        )
        return NEW_DEADLINE

    try:
        tasks = bitrix24_manager.list_tasks()
        task_id = None
        old_deadline_str = None

        for task in tasks:
            if task.get("title") == selected_title:
                task_id = task.get("id")
                old_deadline_dt = _parse_bitrix_datetime(task.get("deadline"))
                if old_deadline_dt:
                    old_deadline_str = old_deadline_dt.strftime("%d.%m.%Y %H:%M")
                break

        if task_id:
            bitrix24_manager.update_task_fields(
                task_id,
                {
                    "DEADLINE": deadline_datetime.isoformat(),
                },
            )

            new_deadline = deadline_datetime.strftime("%d.%m.%Y %H:%M")
            target_chat_id = -1002355504995
            message_text = (
                f"Пользователь изменил дедлайн по задаче '{selected_title}'\n"
                f"С {old_deadline_str}\n"
                f"На {new_deadline}"
            )
            await context.bot.send_message(chat_id=target_chat_id, text=message_text)
            await update.message.reply_text("Сроки задачи обновлены ✅")

            keyboard = [
                ["Все задачи"],
                ["Новая задача", "Удалить задачу", "Изменить задачу"],
            ]
            reply_markup = ReplyKeyboardMarkup(
                keyboard, one_time_keyboard=True, resize_keyboard=True
            )
            await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
        else:
            await update.message.reply_text("Задача с указанным названием не найдена.")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при обновлении срока задачи в Bitrix24: {e}")

    return ConversationHandler.END


# ---------- Удаление задачи (фактически завершение + пометка) ----------

async def delete_task_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.message.from_user.id

    try:
        tasks = bitrix24_manager.list_tasks()
        user_tasks = [
            t
            for t in tasks
            if f"{user_id}" in (t.get("description", "") or "")
               and int(t.get("status", 0)) != BITRIX24_STATUS_COMPLETED
        ]

        if not user_tasks:
            await update.message.reply_text("Нет задач, созданных вами и не выполненных.")
            return ConversationHandler.END

        keyboard = [[t.get("title", "Нет названия")] for t in user_tasks]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

        await update.message.reply_text("Выберите задачу для удаления:", reply_markup=reply_markup)
        return DELETE_TASK_SELECTION

    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении задач из Bitrix24: {e}")
        return ConversationHandler.END


async def delete_task_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    selected_title = update.message.text
    context.user_data["selected_title"] = selected_title

    try:
        tasks = bitrix24_manager.list_tasks()
        task_id = None
        current_description = ""

        for task in tasks:
            if task.get("title") == selected_title:
                task_id = task.get("id")
                current_description = task.get("description", "") or ""
                break

        if task_id:
            new_description = current_description + " Удалена пользователем"
            bitrix24_manager.update_task_fields(
                task_id,
                {
                    "STATUS": BITRIX24_STATUS_COMPLETED,
                    "DESCRIPTION": new_description,
                },
            )

            await update.message.reply_text(f"Задача '{selected_title}' успешно удалена.")

            target_chat_id = -1002355504995
            message_text = f"Задача '{selected_title}' удалена пользователем‼️"
            await context.bot.send_message(chat_id=target_chat_id, text=message_text)
        else:
            await update.message.reply_text("Задача с указанным названием не найдена.")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при удалении задачи в Bitrix24: {e}")

    keyboard = [
        ["Все задачи"],
        ["Новая задача", "Удалить задачу", "Изменить задачу"],
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
    await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)

    return ConversationHandler.END


# ---------- main ----------

def main() -> None:
    application = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    job_queue = application.job_queue

    application.add_handler(CommandHandler("start", start))

    task_conv_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Новая задача$"), start_task_creation)],
        states={
            TASK_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_task_title)],
            TASK_FILE: [
                MessageHandler(
                    filters.Document.ALL | filters.PHOTO | filters.TEXT,
                    save_task_file,
                )
            ],
            TASK_DEADLINE: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_task_deadline)],
            TASK_TIME: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_task_time)],
        },
        fallbacks=[],
    )

    delete_conv_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Удалить задачу$"), delete_task_start)],
        states={
            DELETE_TASK_SELECTION: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, delete_task_confirm)
            ],
        },
        fallbacks=[],
    )

    collect_conv_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Изменить задачу$"), collect_tasks)],
        states={
            TASK_SELECTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, select_task)],
            ACTION_SELECTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, select_action)],
            NEW_TASK_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, update_task_title)],
            NEW_DEADLINE: [MessageHandler(filters.TEXT & ~filters.COMMAND, update_task_deadline)],
        },
        fallbacks=[],
    )

    application.add_handler(MessageHandler(filters.Regex("^Все задачи$"), get_user_tasks_summary))
    application.add_handler(task_conv_handler)
    application.add_handler(delete_conv_handler)
    application.add_handler(collect_conv_handler)

    # Периодическая проверка задач в Bitrix24
    job_queue.run_repeating(check_task_completion, interval=60, first=0)

    application.run_polling()


if __name__ == "__main__":
    main()