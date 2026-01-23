from datetime import datetime, timedelta, timezone
import base64
import os
import httpx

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
BITRIX24_PROJECT_ID = 32  # GROUP_ID
BITRIX24_DEFAULT_RESPONSIBLE_ID = 2  # при необходимости можно поменять

# Статус задачи "завершена" (в Bitrix24 по умолчанию 5)
BITRIX24_STATUS_COMPLETED = 5


class Bitrix24Manager:
    async def upload_file_to_disk(self, folder_id: int, file_data: bytes, file_name: str, user_id: str = None):
        name_part, extension = os.path.splitext(file_name)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        new_file_name = f"{name_part[:50]}_{timestamp}{extension}"

        payload = {
            "id": folder_id,
            "data": {"NAME": new_file_name},
            # Декодируем байты в строку для JSON, это операция CPU-bound, но быстрая
            "fileContent": base64.b64encode(file_data).decode("utf-8"),
        }

        try:
            url = f"{self.webhook_url}/disk.folder.uploadfile"
            async with httpx.AsyncClient() as client:
                response = await client.post(url, json=payload, timeout=60.0)  # Для файлов таймаут побольше

                if response.status_code != 200:
                    raise Exception(f"Status {response.status_code}")

                result_json = response.json()
                result = result_json.get("result")
                return result.get("ID") if result else None
        except httpx.RequestError as e:
            print(f"Ошибка сети при загрузке на диск: {e}")
            return None
        except Exception as e:
            print(f"Ошибка загрузки на диск: {e}")
            return None

    def __init__(self, webhook_url: str, project_id: int):
        self.webhook_url = webhook_url.rstrip("/")
        self.project_id = project_id

    async def call_method(self, method: str, params=None):
        """Асинхронный вызов метода API Битрикс24"""
        if params is None:
            params = {}

        url = f"{self.webhook_url}/{method}"

        # Создаем асинхронного клиента
        async with httpx.AsyncClient() as client:
            try:
                # Ключевое отличие: используем await
                response = await client.post(url, json=params, timeout=30.0)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as e:
                raise Exception(f"HTTP ошибка {e.response.status_code}: {e.response.text}")
            except httpx.RequestError as e:
                raise Exception(f"Ошибка сети: {e}")

    # ---- Утилиты для задач ----

    async def list_tasks(self):
        result = await self.call_method(
            "tasks.task.list",
            {
                "filter": {"GROUP_ID": self.project_id},
                "select": [
                    "ID", "TITLE", "DESCRIPTION", "CREATED_DATE",
                    "CREATED_BY", "RESPONSIBLE_ID", "DEADLINE",
                    "STATUS", "CLOSED_DATE",
                ],
                "order": {"ID": "desc"},
            },
        )
        tasks = result.get("result", {}).get("tasks", [])
        return tasks

    async def create_task(self, title: str, description: str, deadline_dt: datetime | None):
        fields = {
            "TITLE": title,
            "DESCRIPTION": description,
            "GROUP_ID": self.project_id,
            "RESPONSIBLE_ID": BITRIX24_DEFAULT_RESPONSIBLE_ID
        }

        if deadline_dt is not None:
            fields["DEADLINE"] = deadline_dt.isoformat()

        # Добавляем await
        result = await self.call_method("tasks.task.add", {"fields": fields})

        if "error" in result:
            raise Exception(f"Ошибка при создании задачи: {result['error']}")

        task_id = result.get("result", {}).get("task", {}).get("id") or result.get("result")
        return task_id

    async def update_task_fields(self, task_id: int | str, fields: dict):
        """
        Обновление полей задачи.
        """
        result = await self.call_method(
            "tasks.task.update",
            {
                "taskId": int(task_id),
                "fields": fields,
            },
        )
        if "error" in result:
            raise Exception(f"Ошибка при обновлении задачи: {result['error']}")
        return result

    async def attach_file_to_task(self, task_id: int | str, file_data: bytes, file_name: str):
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
        result = await self.call_method(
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

    async def get_task_comments(self, task_id: int | str):
        """
        Получить комментарии к задаче.
        """
        try:
            result = await self.call_method(
                "task.commentitem.getlist",
                {
                    "TASKID": int(task_id),
                    "ORDER": {"POST_DATE": "desc"}
                }
            )

            if "error" in result:
                print(f"Ошибка при получении комментариев: {result['error']}")
                return []

            return result.get("result", [])
        except Exception as e:
            print(f"Ошибка при получении комментариев: {e}")
            return []

    async def add_task_comment(self, task_id: int | str, text: str, author_id: str = None):
        """
        Добавить комментарий к задаче.
        """
        try:
            fields = {
                "POST_MESSAGE": text
            }

            # Проверяем, что author_id не None и не пустая строка
            if author_id and author_id.strip():
                try:
                    fields["AUTHOR_ID"] = int(author_id)
                except (ValueError, TypeError):
                    # Если не удалось преобразовать в число, не добавляем AUTHOR_ID
                    print(f"Не удалось преобразовать author_id '{author_id}' в число")

            result = await self.call_method(
                "task.commentitem.add",
                {
                    "TASKID": int(task_id),
                    "ARFIELDS": fields,
                }
            )

            if "error" in result:
                raise Exception(f"Ошибка при добавлении комментария: {result['error']}")

            return result.get("result", {}).get("ID")
        except Exception as e:
            print(f"Ошибка при добавлении комментария: {e}")
            raise e

    async def delete_task(self, task_id: int | str):
        """
        Удалить задачу полностью.
        """
        try:
            result = await self.call_method(
                "tasks.task.delete",
                {
                    "taskId": int(task_id),
                }
            )

            if "error" in result:
                raise Exception(f"Ошибка при удалении задачи: {result['error']}")

            return True
        except Exception as e:
            print(f"Ошибка при удалении задачи: {e}")
            raise e


# Инициализация менеджера Bitrix24
bitrix24_manager = Bitrix24Manager(BITRIX24_WEBHOOK, BITRIX24_PROJECT_ID)

# ---------------------- Telegram состояния ----------------------

TASK_TITLE = 1
TASK_FILE = 2
TASK_DESCRIPTION = 3  # Изменено с TASK_COMMENT
TASK_DEADLINE = 4
TASK_TIME = 5
TASK_SELECTION = 6
NEW_TASK_TITLE = 7
ACTION_SELECTION = 8
NEW_DEADLINE = 9
DELETE_TASK_SELECTION = 10
TASK_ACTION = 11
ADD_DESCRIPTION_COMMENT = 12  # Для добавления комментария (отдельно от описания)
VIEW_COMMENTS = 13
CHANGE_DESCRIPTION = 14  # Изменено с CHANGE_COMMENT
TASK_DETAILS = 15
SELECT_TASK_FOR_COMMENT = 16
WRITE_COMMENT_TEXT = 17


# ---------------------- Вспомогательные функции ----------------------

def _get_main_menu_keyboard():
    return [
        ["Все задачи"],
        ["Новая задача", "Удалить задачу", "Изменить задачу"],
    ]


def _parse_bitrix_datetime(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    try:
        # Bitrix обычно возвращает в виде '2026-01-15T13:45:00+03:00'
        # Убираем миллисекунды если они есть
        if '.' in dt_str:
            dt_str = dt_str.split('.')[0] + dt_str[-6:]  # Сохраняем таймзону
        return datetime.fromisoformat(dt_str)
    except Exception:
        return None


def _format_task_info(task: dict, include_comments: bool = False, comments: list = None) -> str:
    """Форматирует информацию о задаче для отображения"""
    title = task.get("title", "Нет названия")
    created_str = task.get("createdDate")
    created_dt = _parse_bitrix_datetime(created_str)
    readable_time = created_dt.strftime("%d.%m.%Y %H:%M") if created_dt else "Неизвестно"

    deadline_dt = _parse_bitrix_datetime(task.get("deadline"))
    deadline_time = deadline_dt.strftime("%d.%m.%Y %H:%M") if deadline_dt else "Нет дедлайна"

    status = int(task.get("status", 0))
    status_text = "✅ Выполнена" if status == BITRIX24_STATUS_COMPLETED else "🔄 В работе"

    description = task.get("description", "") or ""

    message = (
        f"📋 Задача: {title}\n"
        f"📅 Создана: {readable_time}\n"
        f"⏰ Дедлайн: {deadline_time}\n"
        f"📊 Статус: {status_text}\n"
    )

    # Добавляем описание
    if description:
        # Убираем Telegram ID из отображения описания
        if "Telegram ID:" in description:
            desc_parts = description.split("Telegram ID:")
            main_desc = desc_parts[0].strip()
            message += f"📝 Описание: {main_desc}\n"
        else:
            message += f"📝 Описание: {description[:100]}{'...' if len(description) > 100 else ''}\n"

    # Добавляем комментарии если запрошено
    if include_comments and comments:
        message += f"\n💬 Комментарии ({len(comments)}):\n"
        for i, comment in enumerate(comments[:3], 1):  # Показываем последние 3 комментария
            post_message = comment.get("POST_MESSAGE", "")
            author_id = comment.get("AUTHOR_ID", "")
            post_date = comment.get("POST_DATE", "")

            post_dt = _parse_bitrix_datetime(post_date)
            date_str = post_dt.strftime("%d.%m.%Y %H:%M") if post_dt else "Неизвестно"

            comment_preview = post_message[:50] + "..." if len(post_message) > 50 else post_message
            message += f"{i}. {comment_preview} (автор: {author_id}, {date_str})\n"

        if len(comments) > 3:
            message += f"... и ещё {len(comments) - 3} комментариев\n"

    message += f"{'=' * 40}"
    return message


# ---------------------- Хендлеры Telegram-бота ----------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text(
        "Добро пожаловать! Выберите команду из меню ниже:",
        reply_markup=reply_markup,
    )


async def start_add_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.message.from_user.id

    tasks = await bitrix24_manager.list_tasks()

    user_tasks = [
        t for t in tasks
        if f"{user_id}" in (t.get("description", "") or "")
    ]

    if not user_tasks:
        await update.message.reply_text("У вас нет задач для комментирования.")
        return ConversationHandler.END

    keyboard = [
        [f"{t.get('title')} (ID: {t.get('id')})"]
        for t in user_tasks
    ]
    keyboard.append(["Назад в меню"])

    reply_markup = ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

    await update.message.reply_text(
        "Выберите задачу, к которой хотите добавить комментарий:",
        reply_markup=reply_markup
    )

    context.user_data["comment_tasks"] = user_tasks
    return SELECT_TASK_FOR_COMMENT


# ---------- Просмотр задач ----------

async def get_tasks_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Аналог прежнего get_tasks_summary, но по Bitrix24.
    Выводит все активные задачи (не завершённые) в проекте.
    """
    try:
        tasks = await bitrix24_manager.list_tasks()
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


async def get_user_tasks_summary(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Выводит задачи, в DESCRIPTION которых содержится Telegram ID пользователя.
    """
    user_id = update.message.from_user.id

    try:
        tasks = await bitrix24_manager.list_tasks()
        user_tasks = []

        for task in tasks:
            description = task.get("description", "") or ""
            if f"{user_id}" in description:
                user_tasks.append(task)

        if not user_tasks:
            await update.message.reply_text("Нет задач, созданных вами 🛑")
            reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
            await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
            return ConversationHandler.END

        keyboard = []
        for task in user_tasks:
            title = task.get("title", "Нет названия")[:30]  # Обрезаем длинные названия
            task_id = task.get("id")
            keyboard.append([f"{title} (ID: {task_id})"])

        keyboard.append(["Назад в меню"])

        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

        message = "📋 Ваши задачи:\n\n"
        for task in user_tasks[:10]:  # Показываем первые 10 задач
            message += _format_task_info(task) + "\n"

        if len(user_tasks) > 10:
            message += f"\n... и ещё {len(user_tasks) - 10} задач"

        await update.message.reply_text(message, reply_markup=reply_markup)

        # Сохраняем задачи в context для последующего использования
        context.user_data["user_tasks"] = user_tasks
        return TASK_DETAILS

    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении задач из Bitrix24: {e}")
        reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
        return ConversationHandler.END


async def show_task_details(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Показывает детали выбранной задачи и предлагает действия.
    """
    user_input = update.message.text

    if user_input == "Назад в меню":
        reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
        return ConversationHandler.END

    # Извлекаем ID задачи из текста
    try:
        if "(ID:" in user_input:
            task_id = int(user_input.split("(ID:")[1].split(")")[0].strip())
        else:
            await update.message.reply_text("Пожалуйста, выберите задачу из списка.")
            return TASK_DETAILS
    except Exception as e:
        print(f"Ошибка при извлечении ID задачи: {e}")
        await update.message.reply_text("Не удалось распознать задачу. Пожалуйста, выберите из списка.")
        return TASK_DETAILS

    try:
        # Получаем все задачи снова
        tasks = await bitrix24_manager.list_tasks()
        selected_task = None

        for task in tasks:
            if task.get("id") == task_id:
                selected_task = task
                break

        if not selected_task:
            await update.message.reply_text("Задача не найдена.")
            return ConversationHandler.END

        # Сохраняем выбранную задачу в context
        context.user_data["selected_task_id"] = task_id
        context.user_data["selected_task_title"] = selected_task.get("title", "Без названия")

        # Получаем комментарии к задаче
        comments = await bitrix24_manager.get_task_comments(task_id)

        # Формируем информацию о задаче с комментариями
        message = _format_task_info(selected_task, include_comments=True, comments=comments)

        # Клавиатура действий
        keyboard = [
            ["💬 Добавить комментарий", "👁️ Просмотреть все комментарии"],
            ["✏️ Изменить название", "📅 Изменить дедлайн", "📝 Изменить описание"],
            ["🗑️ Удалить задачу", "↩️ Назад к списку"]
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

        await update.message.reply_text(message, reply_markup=reply_markup)
        return TASK_ACTION

    except Exception as e:
        print(f"Ошибка при получении деталей задачи: {e}")
        await update.message.reply_text(f"Ошибка: {e}")
        return ConversationHandler.END


async def handle_task_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Обрабатывает выбор действия с задачей.
    """
    action = update.message.text
    task_id = context.user_data.get("selected_task_id")
    task_title = context.user_data.get("selected_task_title", "Задача")

    if action == "↩️ Назад к списку":
        # Возвращаемся к списку задач пользователя
        user_id = update.message.from_user.id
        try:
            tasks = await bitrix24_manager.list_tasks()
            user_tasks = []

            for task in tasks:
                description = task.get("description", "") or ""
                if f"{user_id}" in description:
                    user_tasks.append(task)

            if not user_tasks:
                await update.message.reply_text("Нет задач, созданных вами 🛑")
                reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True,
                                                   resize_keyboard=True)
                await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
                return ConversationHandler.END

            keyboard = []
            for task in user_tasks:
                title = task.get("title", "Нет названия")[:30]
                task_id = task.get("id")
                keyboard.append([f"{title} (ID: {task_id})"])

            keyboard.append(["Назад в меню"])

            reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
            await update.message.reply_text("Выберите задачу для просмотра:", reply_markup=reply_markup)
            return TASK_DETAILS

        except Exception as e:
            await update.message.reply_text(f"Ошибка: {e}")
            return ConversationHandler.END

    elif action == "💬 Добавить комментарий":
        await update.message.reply_text(
            f"Напишите комментарий для задачи '{task_title}':",
            reply_markup=ReplyKeyboardRemove()
        )
        return ADD_DESCRIPTION_COMMENT

    elif action == "📝 Изменить описание":
        await update.message.reply_text(
            f"Напишите новое описание для задачи '{task_title}':",
            reply_markup=ReplyKeyboardRemove()
        )
        return CHANGE_DESCRIPTION

    elif action == "👁️ Просмотреть все комментарии":
        try:
            comments = await bitrix24_manager.get_task_comments(task_id)

            if not comments:
                await update.message.reply_text("Комментариев к этой задаче пока нет.")

                # Возвращаем к действиям
                keyboard = [
                    ["💬 Добавить комментарий", "👁️ Просмотреть все комментарии"],
                    ["✏️ Изменить название", "📅 Изменить дедлайн", "📝 Изменить описание"],
                    ["🗑️ Удалить задачу", "↩️ Назад к списку"]
                ]
                reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
                await update.message.reply_text("Выберите действие:", reply_markup=reply_markup)
                return TASK_ACTION

            message = f"💬 Все комментарии к задаче '{task_title}':\n\n"

            for i, comment in enumerate(comments, 1):
                post_message = comment.get("POST_MESSAGE", "")
                author_id = comment.get("AUTHOR_ID", "")
                post_date = comment.get("POST_DATE", "")

                post_dt = _parse_bitrix_datetime(post_date)
                date_str = post_dt.strftime("%d.%m.%Y %H:%M") if post_dt else "Неизвестно"

                message += f"{i}. 👤 Автор {author_id} ({date_str}):\n"
                message += f"   {post_message}\n"
                message += f"   {'─' * 30}\n"

            # Разбиваем длинное сообщение на части
            if len(message) > 4000:
                parts = [message[i:i + 4000] for i in range(0, len(message), 4000)]
                for part in parts:
                    await update.message.reply_text(part)
            else:
                await update.message.reply_text(message)

            # Возвращаем к действиям
            keyboard = [
                ["💬 Добавить комментарий", "👁️ Просмотреть все комментарии"],
                ["✏️ Изменить название", "📅 Изменить дедлайн", "📝 Изменить описание"],
                ["🗑️ Удалить задачу", "↩️ Назад к списку"]
            ]
            reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
            await update.message.reply_text("Выберите действие:", reply_markup=reply_markup)
            return TASK_ACTION

        except Exception as e:
            await update.message.reply_text(f"Ошибка при получении комментариев: {e}")
            return TASK_ACTION

    elif action == "✏️ Изменить название":
        await update.message.reply_text(
            "Сформулируйте новое название задачи:",
            reply_markup=ReplyKeyboardRemove()
        )
        context.user_data["action"] = "change_title"
        return NEW_TASK_TITLE

    elif action == "📅 Изменить дедлайн":
        keyboard = [
            ["Сегодня", "Завтра"],
            ["2 дня", "Нет срочности"],
            ["Назад"],
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Пожалуйста, выберите дату дедлайна:", reply_markup=reply_markup)
        context.user_data["action"] = "change_deadline"
        return NEW_DEADLINE

    elif action == "🗑️ Удалить задачу":
        try:
            task_id = context.user_data.get("selected_task_id")
            task_title = context.user_data.get("selected_task_title")

            # Удаляем задачу полностью
            await bitrix24_manager.delete_task(task_id)

            await update.message.reply_text(f"Задача '{task_title}' успешно удалена.")

            # Возвращаем в главное меню
            reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
            await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
            return ConversationHandler.END

        except Exception as e:
            await update.message.reply_text(f"Ошибка при удалении задачи: {e}")
            return TASK_ACTION

    else:
        await update.message.reply_text("Пожалуйста, выберите действие из предложенных вариантов.")
        return TASK_ACTION


async def add_description_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Добавляет комментарий к задаче через Bitrix24 API.
    """
    comment_text = update.message.text
    task_id = context.user_data.get("selected_task_id")
    task_title = context.user_data.get("selected_task_title")

    if not comment_text or comment_text.strip() == "":
        await update.message.reply_text("Комментарий не может быть пустым. Пожалуйста, введите текст комментария:")
        return ADD_DESCRIPTION_COMMENT

    try:
        # Добавляем комментарий через API Bitrix24
        user_id = update.message.from_user.id
        user_name = update.message.from_user.full_name

        # Добавляем информацию о пользователе в комментарий
        full_comment = f"{comment_text}\n\n(Добавлено через Telegram: {user_name})"

        await bitrix24_manager.add_task_comment(task_id, full_comment, str(user_id))

        await update.message.reply_text(f"✅ Комментарий добавлен к задаче '{task_title}'")

        # Возвращаем к действиям с задачей
        keyboard = [
            ["💬 Добавить комментарий", "👁️ Просмотреть все комментарии"],
            ["✏️ Изменить название", "📅 Изменить дедлайн", "📝 Изменить описание"],
            ["🗑️ Удалить задачу", "↩️ Назад к списку"]
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Выберите следующее действие:", reply_markup=reply_markup)
        return TASK_ACTION

    except Exception as e:
        await update.message.reply_text(f"Ошибка при добавлении комментария: {e}")
        return TASK_ACTION


async def select_task_for_comment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text

    if text == "Назад в меню":
        await update.message.reply_text(
            "Выберите команду:",
            reply_markup=ReplyKeyboardMarkup(_get_main_menu_keyboard(), resize_keyboard=True)
        )
        return ConversationHandler.END

    try:
        task_id = int(text.split("(ID:")[1].split(")")[0])
    except:
        await update.message.reply_text("Пожалуйста, выберите задачу из списка.")
        return SELECT_TASK_FOR_COMMENT

    context.user_data["comment_task_id"] = task_id

    await update.message.reply_text(
        "Введите текст комментария:",
        reply_markup=ReplyKeyboardRemove()
    )

    return WRITE_COMMENT_TEXT


async def save_comment_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text
    task_id = context.user_data.get("comment_task_id")

    if not text.strip():
        await update.message.reply_text("Комментарий не может быть пустым.")
        return WRITE_COMMENT_TEXT

    user = update.message.from_user
    full_comment = f"{text}\n\n(Добавлено через Telegram: {user.full_name})"

    try:
        await bitrix24_manager.add_task_comment(
            task_id=task_id,
            text=full_comment,
            author_id=str(user.id)
        )

        await update.message.reply_text(
            "Комментарий успешно добавлен ✅",
            reply_markup=ReplyKeyboardMarkup(_get_main_menu_keyboard(), resize_keyboard=True)
        )
    except Exception as e:
        await update.message.reply_text(f"Ошибка при добавлении комментария: {e}")

    return ConversationHandler.END


async def change_task_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Изменяет описание задачи (поле DESCRIPTION).
    """
    new_description = update.message.text
    task_id = context.user_data.get("selected_task_id")
    task_title = context.user_data.get("selected_task_title", "Задача")

    if not new_description or new_description.strip() == "":
        await update.message.reply_text("Описание не может быть пустым. Пожалуйста, введите новое описание:")
        return CHANGE_DESCRIPTION

    try:
        # Получаем текущую задачу для сохранения Telegram ID
        tasks = await bitrix24_manager.list_tasks()
        current_description = ""

        for task in tasks:
            if task.get("id") == task_id:
                current_description = task.get("description", "") or ""
                break

        # Извлекаем Telegram ID из текущего описания
        telegram_id = ""
        if "Telegram ID:" in current_description:
            parts = current_description.split("Telegram ID:")
            if len(parts) > 1:
                telegram_id = parts[-1].strip()

        # Формируем новое описание с сохранением Telegram ID
        user_name = update.message.from_user.full_name
        user_id = update.message.from_user.id

        if telegram_id:
            updated_description = f"{new_description}\n\n(Обновлено через Telegram: {user_name})\nTelegram ID: {telegram_id}"
        else:
            updated_description = f"{new_description}\n\n(Обновлено через Telegram: {user_name})\nTelegram ID: {user_id}"

        # Обновляем описание задачи
        await bitrix24_manager.update_task_fields(task_id, {"DESCRIPTION": updated_description})

        await update.message.reply_text(f"✅ Описание задачи '{task_title}' обновлено")

        # Возвращаем к действиям с задачей
        keyboard = [
            ["💬 Добавить комментарий", "👁️ Просмотреть все комментарии"],
            ["✏️ Изменить название", "📅 Изменить дедлайн", "📝 Изменить описание"],
            ["🗑️ Удалить задачу", "↩️ Назад к списку"]
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Выберите следующее действие:", reply_markup=reply_markup)
        return TASK_ACTION

    except Exception as e:
        print(f"Ошибка при изменении описания: {e}")
        await update.message.reply_text(f"Ошибка при изменении описания: {str(e)}")
        return CHANGE_DESCRIPTION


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
        tasks = await bitrix24_manager.list_tasks()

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
                        # Приводим оба времени к UTC для сравнения
                        if deadline_dt.tzinfo is None:
                            deadline_dt_utc = deadline_dt.replace(tzinfo=timezone.utc)
                        else:
                            deadline_dt_utc = deadline_dt.astimezone(timezone.utc)

                        if closed_dt.tzinfo is None:
                            closed_dt = closed_dt.replace(tzinfo=timezone.utc)

                        if closed_dt < deadline_dt_utc:
                            time_diff = deadline_dt_utc - closed_dt
                            total_hours = time_diff.total_seconds() / 3600
                            days = int(total_hours // 24)
                            hours = round(total_hours % 24, 2)

                            if days > 0:
                                message += f"\nЗадача выполнена на {days} дн. {hours} ч. раньше срока! 🎉"
                            else:
                                message += f"\nЗадача выполнена на {hours} ч. раньше срока! 🎉"
                        elif closed_dt > deadline_dt_utc:
                            time_diff = closed_dt - deadline_dt_utc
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
        context.user_data["file_name"] = file_name

    elif update.message.photo:
        photo = update.message.photo[-1]
        file_id = photo.file_id
        context.user_data["file_id"] = file_id
        context.user_data["file_type"] = "photo"
        context.user_data["file_name"] = "photo.jpg"

    elif update.message.text and update.message.text.lower() == "пропустить":
        context.user_data["file_id"] = None
        context.user_data["file_type"] = None
        context.user_data["file_name"] = None
    else:
        await update.message.reply_text(
            "Пожалуйста, прикрепите файл документа или фото, или введите 'пропустить'."
        )
        return TASK_FILE

    keyboard = [["Пропустить"]]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text(
        "Теперь добавьте описание к задаче, "
        "или нажмите 'Пропустить', чтобы продолжить без описания.",
        reply_markup=reply_markup,
    )
    return TASK_DESCRIPTION


async def save_task_description(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if update.message.text.lower() == "пропустить":
        context.user_data["description"] = ""
    else:
        context.user_data["description"] = update.message.text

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
            "Теперь добавьте описание к задаче, "
            "или нажмите 'Пропустить', чтобы продолжить без описания.",
            reply_markup=reply_markup,
        )
        return TASK_DESCRIPTION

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
        # Устанавливаем время по умолчанию и переходим к сохранению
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
    # Получаем time_choice из context.user_data или из сообщения
    if "time_choice" in context.user_data:
        time_choice = context.user_data["time_choice"]
        # Удаляем, чтобы не мешало в следующий раз
        del context.user_data["time_choice"]
    else:
        time_choice = update.message.text

    if time_choice == "Другой день":
        keyboard = [
            ["Сегодня", "Завтра"],
            ["2 дня", "Нет срочности"],
        ]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Пожалуйста, выберите дату дедлайна:", reply_markup=reply_markup)
        return TASK_DEADLINE

    title = context.user_data["title"]
    description = context.user_data.get("description", "")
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

        # Добавляем текущую таймзону для корректного сравнения
        now = datetime.now()
        if deadline_datetime.replace(tzinfo=now.tzinfo) <= now:
            await update.message.reply_text(
                "Дедлайн должен быть в будущем. Пожалуйста, выберите корректный дедлайн 🛑"
            )
            return TASK_TIME
    else:
        deadline_datetime = None
        deadline_str = None

    # Формируем описание: описание + ФИО + Telegram ID
    description_parts = []
    if description:
        description_parts.append(description)
    description_parts.append(f"Создано {name_id}")
    description_parts.append(f"Telegram ID: {user_id}")

    full_description = "\n".join(description_parts)

    try:
        # 1. Создаем задачу
        task_id = await bitrix24_manager.create_task(
            title=title,
            description=full_description,
            deadline_dt=deadline_datetime
        )

        file_id = context.user_data.get("file_id")
        file_name = context.user_data.get("file_name")

        # 2. Если есть файл, загружаем его в Bitrix24 Disk и привязываем к задаче
        if file_id and task_id and file_name:
            try:
                # Скачиваем файл из Telegram
                file = await context.bot.get_file(file_id)
                file_data = await file.download_as_bytearray()

                # Загружаем в папку на Диск (ID 240658)
                folder_id = 240658
                disk_file_id = await bitrix24_manager.upload_file_to_disk(
                    folder_id=folder_id,
                    file_data=bytes(file_data),
                    file_name=file_name or "file_from_tg",
                    user_id=str(user_id)  # Передаем user_id для формирования имени
                )

                if disk_file_id:
                    # Привязываем файл к задаче
                    # ВАЖНО: префикс 'n' перед ID файла (зависит от версии API)
                    await bitrix24_manager.update_task_fields(
                        task_id=task_id,
                        fields={
                            "UF_TASK_WEBDAV_FILES": [f"n{disk_file_id}"]
                        }
                    )
                    print(f"Файл привязан к задаче {task_id} через Диск (ID файла: {disk_file_id})")

            except Exception as file_err:
                print(f"Ошибка при обработке файла: {file_err}")
                # Не прерываем выполнение, задача уже создана

        # 3. Уведомляем пользователя об успешном создании
        # Создаем клавиатуру для основного меню
        main_menu_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)

        deadline_info = deadline_datetime.strftime('%d.%m.%Y %H:%M') if deadline_datetime else 'Нет'
        description_info = f"\nОписание: {description}" if description else ""

        await update.message.reply_text(
            f"✅ Задача создана!\n"
            f"ID: {task_id}\n"
            f"Заголовок: {title}"
            f"{description_info}\n"
            f"Дедлайн: {deadline_info}",
            reply_markup=main_menu_markup,
        )

    except Exception as e:
        print(f"Ошибка при создании задачи: {e}")
        await update.message.reply_text(f"Произошла ошибка при создании задачи в Битрикс24: {e}")

        # Даже в случае ошибки показываем основное меню
        main_menu_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)

        await update.message.reply_text(
            "Выберите команду из меню ниже:",
            reply_markup=main_menu_markup,
        )

        return ConversationHandler.END

    # Очищаем user_data после успешного создания
    context.user_data.clear()

    return ConversationHandler.END


# ---------- Изменение задачи (старая версия) ----------

async def collect_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.message.from_user.id

    try:
        tasks = await bitrix24_manager.list_tasks()
        user_tasks = [
            t
            for t in tasks
            if f"{user_id}" in (t.get("description", "") or "")
               and int(t.get("status", 0)) != BITRIX24_STATUS_COMPLETED
        ]

        if not user_tasks:
            await update.message.reply_text("Нет задач, созданных вами и не выполненных.")
            reply_markup = ReplyKeyboardMarkup(
                _get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True
            )
            await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
            return ConversationHandler.END

        keyboard = [[t.get("title", "Нет названия")] for t in user_tasks]
        keyboard.append(["Назад в меню"])
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

        await update.message.reply_text("Выберите задачу для изменения:", reply_markup=reply_markup)
        return TASK_SELECTION

    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении задач из Bitrix24: {e}")
        return ConversationHandler.END


async def select_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    selected_title = update.message.text

    if selected_title == "Назад в меню":
        reply_markup = ReplyKeyboardMarkup(
            _get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True
        )
        await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
        return ConversationHandler.END

    context.user_data["selected_title"] = selected_title

    keyboard = [["Изменить название", "Изменить сроки", "Изменить описание"], ["Назад в меню"]]
    reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

    await update.message.reply_text("Выберите действие:", reply_markup=reply_markup)
    return ACTION_SELECTION


async def select_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    action = update.message.text

    if action == "Назад в меню":
        reply_markup = ReplyKeyboardMarkup(
            _get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True
        )
        await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
        return ConversationHandler.END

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
    elif action == "Изменить описание":
        await update.message.reply_text("Введите новое описание для задачи:")
        return CHANGE_DESCRIPTION
    else:
        await update.message.reply_text(
            "Неверный выбор. Пожалуйста, выберите действие из предложенных вариантов."
        )
        return ACTION_SELECTION


async def update_task_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    new_title = update.message.text
    selected_title = context.user_data["selected_title"]

    try:
        tasks = await bitrix24_manager.list_tasks()
        task_id = None

        for task in tasks:
            if task.get("title") == selected_title:
                task_id = task.get("id")
                break

        if task_id:
            await bitrix24_manager.update_task_fields(task_id, {"TITLE": new_title})

            current_time = datetime.now().strftime("%d.%m.%Y %H:%M:%S")

            target_chat_id = -1002355504995
            message_text = (
                f"Задача '{selected_title}' изменилась пользователем на '{new_title}'.\n"
                f"Время изменения: {current_time}"
            )
            try:
                await context.bot.send_message(chat_id=target_chat_id, text=message_text)
            except Exception as e:
                print(f"Не удалось отправить уведомление в групповой чат: {e}")

            await update.message.reply_text("Название задачи обновлено✅")
        else:
            await update.message.reply_text("Задача с указанным названием не найдена.")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при обновлении задачи в Bitrix24: {e}")

    reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
    await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)

    return ConversationHandler.END


async def update_task_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    deadline_choice = update.message.text
    selected_title = context.user_data["selected_title"]

    if deadline_choice == "Назад":
        keyboard = [["Изменить название", "Изменить сроки", "Изменить описание"]]
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Выберите действие:", reply_markup=reply_markup)
        return ACTION_SELECTION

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

    # Добавляем текущую таймзону для корректного сравнения
    now = datetime.now()
    if deadline_datetime.replace(tzinfo=now.tzinfo) <= now:
        await update.message.reply_text(
            "Дедлайн должен быть в будущем. Пожалуйста, выберите корректный дедлайн🛑"
        )
        return NEW_DEADLINE

    try:
        tasks = await bitrix24_manager.list_tasks()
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
            await bitrix24_manager.update_task_fields(
                task_id,
                {
                    "DEADLINE": deadline_datetime.isoformat(),
                },
            )

            new_deadline = deadline_datetime.strftime("%d.%m.%Y %H:%M")
            target_chat_id = -1002355504995
            message_text = (
                f"Пользователь изменил дедлайн по задаче '{selected_title}'\n"
                f"С {old_deadline_str or 'Нет дедлайна'}\n"
                f"На {new_deadline}"
            )
            try:
                await context.bot.send_message(chat_id=target_chat_id, text=message_text)
            except Exception as e:
                print(f"Не удалось отправить уведомление в групповой чат: {e}")

            await update.message.reply_text("Сроки задачи обновлены ✅")

            reply_markup = ReplyKeyboardMarkup(
                _get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True
            )
            await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
        else:
            await update.message.reply_text("Задача с указанным названием не найдена.")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при обновлении срока задачи в Bitrix24: {e}")

    return ConversationHandler.END


async def change_description_old(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """
    Изменение описания задачи в старой версии (через меню "Изменить задачу").
    """
    new_description = update.message.text
    selected_title = context.user_data.get("selected_title")

    if not new_description or new_description.strip() == "":
        await update.message.reply_text("Описание не может быть пустым. Пожалуйста, введите новое описание:")
        return CHANGE_DESCRIPTION

    try:
        tasks = await bitrix24_manager.list_tasks()
        task_id = None
        current_description = ""

        for task in tasks:
            if task.get("title") == selected_title:
                task_id = task.get("id")
                current_description = task.get("description", "") or ""
                break

        if not task_id:
            await update.message.reply_text("Задача не найдена.")
            reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
            await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
            return ConversationHandler.END

        # Извлекаем Telegram ID из текущего описания
        telegram_id = ""
        if "Telegram ID:" in current_description:
            parts = current_description.split("Telegram ID:")
            if len(parts) > 1:
                telegram_id = parts[-1].strip()

        # Формируем новое описание с сохранением Telegram ID
        user_name = update.message.from_user.full_name
        user_id = update.message.from_user.id

        if telegram_id:
            updated_description = f"{new_description}\n\n(Обновлено через Telegram: {user_name})\nTelegram ID: {telegram_id}"
        else:
            updated_description = f"{new_description}\n\n(Обновлено через Telegram: {user_name})\nTelegram ID: {user_id}"

        # Обновляем описание задачи
        await bitrix24_manager.update_task_fields(task_id, {"DESCRIPTION": updated_description})

        await update.message.reply_text(f"✅ Описание задачи '{selected_title}' обновлено")

    except Exception as e:
        print(f"Ошибка при изменении описания: {e}")
        await update.message.reply_text(f"Ошибка при изменении описания: {str(e)}")
        return CHANGE_DESCRIPTION

    reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
    await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)

    return ConversationHandler.END


# ---------- Удаление задачи (фактически завершение + пометка) ----------

async def delete_task_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.message.from_user.id

    try:
        tasks = await bitrix24_manager.list_tasks()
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
        keyboard.append(["Назад в меню"])
        reply_markup = ReplyKeyboardMarkup(keyboard, one_time_keyboard=True, resize_keyboard=True)

        await update.message.reply_text("Выберите задачу для удаления:", reply_markup=reply_markup)
        return DELETE_TASK_SELECTION

    except Exception as e:
        await update.message.reply_text(f"Ошибка при получении задач из Bitrix24: {e}")
        return ConversationHandler.END


async def delete_task_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    selected_title = update.message.text

    if selected_title == "Назад в меню":
        reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
        await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)
        return ConversationHandler.END

    try:
        tasks = await bitrix24_manager.list_tasks()
        task_id = None

        for task in tasks:
            if task.get("title") == selected_title:
                task_id = task.get("id")
                break

        if task_id:
            # Удаляем задачу полностью
            await bitrix24_manager.delete_task(task_id)

            await update.message.reply_text(f"Задача '{selected_title}' успешно удалена.")

            target_chat_id = -1002355504995
            message_text = f"Задача '{selected_title}' удалена пользователем‼️"
            try:
                await context.bot.send_message(chat_id=target_chat_id, text=message_text)
            except Exception as e:
                print(f"Не удалось отправить уведомление в групповой чат: {e}")
        else:
            await update.message.reply_text("Задача с указанным названием не найдена.")

    except Exception as e:
        await update.message.reply_text(f"Ошибка при удалении задачи в Bitrix24: {e}")

    reply_markup = ReplyKeyboardMarkup(_get_main_menu_keyboard(), one_time_keyboard=True, resize_keyboard=True)
    await update.message.reply_text("Выберите команду из меню ниже:", reply_markup=reply_markup)

    return ConversationHandler.END


# ---------- main ----------

def main() -> None:
    application = ApplicationBuilder().token(TELEGRAM_TOKEN).build()

    job_queue = application.job_queue

    application.add_handler(CommandHandler("start", start))

    # ConversationHandler для создания задач (с описанием)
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
            TASK_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_task_description)],
            TASK_DEADLINE: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_task_deadline)],
            TASK_TIME: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_task_time)],
        },
        fallbacks=[],
    )

    # ConversationHandler для просмотра и управления задачами
    tasks_management_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Все задачи$"), get_user_tasks_summary)],
        states={
            TASK_DETAILS: [MessageHandler(filters.TEXT & ~filters.COMMAND, show_task_details)],
            TASK_ACTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_task_action)],
            ADD_DESCRIPTION_COMMENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, add_description_comment)],
            CHANGE_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, change_task_description)],
            NEW_TASK_TITLE: [MessageHandler(filters.TEXT & ~filters.COMMAND, update_task_title)],
            NEW_DEADLINE: [MessageHandler(filters.TEXT & ~filters.COMMAND, update_task_deadline)],
        },
        fallbacks=[],
    )

    # ConversationHandler для добавления комментариев
    comment_conv_handler = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Добавить комментарий$"), start_add_comment)],
        states={
            SELECT_TASK_FOR_COMMENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, select_task_for_comment)],
            WRITE_COMMENT_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, save_comment_text)],
        },
        fallbacks=[],
    )

    # Старые ConversationHandler для обратной совместимости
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
            CHANGE_DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, change_description_old)],
        },
        fallbacks=[],
    )

    application.add_handler(tasks_management_handler)
    application.add_handler(task_conv_handler)
    application.add_handler(comment_conv_handler)  # Добавлен обработчик комментариев
    application.add_handler(delete_conv_handler)
    application.add_handler(collect_conv_handler)

    # Периодическая проверка задач в Bitrix24
    job_queue.run_repeating(check_task_completion, interval=60, first=0)

    application.run_polling()


if __name__ == "__main__":
    main()