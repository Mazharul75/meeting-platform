"""The company vocabulary for transcripts, kept in app_settings (no extra table)."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.clock import utcnow
from app.models import AppSetting
from app.services.transcript_tools import Vocabulary, parse_vocabulary

KEY = "transcript_vocabulary"
MAX_TEXT = 20_000

EXAMPLE = """# One rule per line. Lines starting with # are ignored.
# Fix a word the speech model keeps getting wrong:
see soft => CSoft
# A name or product word to listen for (helps the English model):
Confidence Software"""


async def load_text(db: AsyncSession) -> str:
    row = await db.get(AppSetting, KEY)
    return row.value if row is not None else ""


async def load(db: AsyncSession) -> Vocabulary:
    vocabulary, _problems = parse_vocabulary(await load_text(db))
    return vocabulary


async def save_text(db: AsyncSession, text: str) -> None:
    text = text.replace("\r\n", "\n")[:MAX_TEXT]
    row = await db.get(AppSetting, KEY)
    if row is None:
        db.add(AppSetting(key=KEY, value=text, updated_at=utcnow()))
    else:
        row.value = text
        row.updated_at = utcnow()
    await db.flush()
