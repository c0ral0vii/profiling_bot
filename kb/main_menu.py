from aiogram.types import KeyboardButton, ReplyKeyboardMarkup

ENGINE_LABELS = {"paddle": "PaddleOCR", "rapidocr": "RapidOCR 🧪"}


async def main_menu_keyboard(
    status: bool = False, engine: str = "paddle"
) -> ReplyKeyboardMarkup:
    """
    Creates a main menu keyboard with buttons for 'Start', 'Help', and 'Settings'.
    """
    label = ENGINE_LABELS.get(engine, ENGINE_LABELS["paddle"])
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="Включить/выключить проверку Тайланда")], [KeyboardButton(text=f"Тайланд: {'✅' if status else '❌'}")], [KeyboardButton(text=f"Движок OCR: {label}")]], resize_keyboard=True)


    return kb
