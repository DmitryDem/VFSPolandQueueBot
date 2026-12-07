"""Справочник «Документы и цены» (/docs) — доступен всем в личке с ботом.

Контент — config/faq.json (правится без изменения кода).
"""
import json
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

router = Router()
router.message.filter(F.chat.type == "private")

FAQ_PATH = Path(__file__).resolve().parent.parent / "config" / "faq.json"

MENU = [
    ("FAQ", "❓ Частые вопросы"),
    ("D_WORK", "📄 D (работа)"),
    ("D_CHILD", "👶 D (ребёнок к родителю)"),
    ("D_DRIVER", "📄 D (водители)"),
    ("D_STUDENT", "📄 D (учёба)"),
    ("D_KARTA", "📄 D (Карта поляка)"),
    ("D_KARTA_CHILD", "👶 D (ребёнок по КП родителя)"),
    ("D_OTHER", "📄 D (иные цели)"),
    ("C_OTHER", "📄 Шенген C"),
    ("C_GUEST", "📄 Шенген C — гостевая"),
    ("PHOTO", "📷 Требования к фото"),
    ("FEES", "💰 Сборы"),
    ("SERVICES", "🧾 Доп. услуги"),
]

TITLE = "📋 <b>Документы, сборы, порядок и частые вопросы</b>\nВыберите раздел:"


def _faq() -> dict:
    return json.loads(FAQ_PATH.read_text("utf-8"))


def _menu_kb() -> InlineKeyboardMarkup:
    rows, row = [], []
    for key, label in MENU:
        row.append(InlineKeyboardButton(text=label, callback_data=f"docs:{key}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _section_kb(faq: dict, key: str) -> InlineKeyboardMarkup:
    rows = []
    # файлы раздела (бланки/образцы): по кнопке бот присылает PDF (file_id из faq.json)
    for i, f in enumerate(faq["sections"].get(key, {}).get("files", [])):
        rows.append([InlineKeyboardButton(text=f["title"], callback_data=f"docs:file:{key}:{i}")])
    if faq.get("anket_url"):
        rows.append([InlineKeyboardButton(text="📝 Анкета онлайн — e-Konsulat", url=faq["anket_url"])])
    if faq.get("eforms_url"):
        rows.append([InlineKeyboardButton(text="📝 Анкета онлайн — VFS eForms", url=faq["eforms_url"])])
    if faq.get("pdf_forms_url"):
        rows.append([InlineKeyboardButton(text="📄 Бланки анкет (PDF, VFS)", url=faq["pdf_forms_url"])])
    if key == "FEES" and faq.get("fee_url"):
        rows.append([InlineKeyboardButton(text="💱 Актуальные сборы (VFS)", url=faq["fee_url"])])
    if key == "SERVICES" and faq.get("services_url"):
        rows.append([InlineKeyboardButton(text="💱 Тарифы на услуги (VFS)", url=faq["services_url"])])
    rows.append([InlineKeyboardButton(text="🌐 Официальная страница VFS", url=faq["source_url"])])
    rows.append([InlineKeyboardButton(text="⬅️ К разделам", callback_data="docs:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("docs"))
async def cmd_docs(message: Message) -> None:
    await message.answer(TITLE, reply_markup=_menu_kb())


@router.message(CommandStart(deep_link=True, magic=F.args == "docs"))
async def docs_deeplink(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    await message.answer(TITLE, reply_markup=_menu_kb())


@router.callback_query(F.data == "docs:menu")
async def docs_menu(callback: CallbackQuery) -> None:
    await callback.message.edit_text(TITLE, reply_markup=_menu_kb())
    await callback.answer()


@router.callback_query(F.data.startswith("docs:file:"))
async def docs_file(callback: CallbackQuery) -> None:
    """Прислать файл раздела (бланк/образец анкеты) отдельным сообщением."""
    try:
        _, _, key, idx = callback.data.split(":", 3)
        f = _faq()["sections"][key]["files"][int(idx)]
    except (ValueError, KeyError, IndexError):
        await callback.answer("Файл не найден", show_alert=True)
        return
    await callback.message.answer_document(f["file_id"], caption=f.get("caption"))
    await callback.answer()


@router.callback_query(F.data.startswith("docs:"))
async def docs_section(callback: CallbackQuery) -> None:
    key = callback.data.split(":", 1)[1]
    faq = _faq()
    section = faq["sections"].get(key)
    if not section:
        await callback.answer("Раздел не найден", show_alert=True)
        return
    lines = [f"<b>{section['title']}</b>", ""]
    if section.get("faq"):
        lines.append("\n\n".join(f"❓ <b>{qa['q']}</b>\n{qa['a']}" for qa in section["faq"]))
    else:
        if section.get("with_base"):
            lines += [f"• {item}" for item in faq["base_items"]]
            lines.append("")
            lines.append("<b>Дополнительно под цель:</b>")
        lines += [f"• {item}" for item in section["items"]]
    await callback.message.edit_text(
        "\n".join(lines), reply_markup=_section_kb(faq, key),
        disable_web_page_preview=True,
    )
    await callback.answer()
