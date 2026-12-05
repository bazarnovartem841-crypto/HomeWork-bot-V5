import logging
from io import BytesIO

from aiohttp import ClientError, ClientTimeout, FormData

from moderation import MAX_MEDIA_BYTES


logger = logging.getLogger(__name__)


class MediaBuffer(BytesIO):
    def __init__(self, budget):
        super().__init__()
        self.budget = budget

    def write(self, chunk):
        if self.tell() + len(chunk) > self.budget:
            raise ValueError("Файлы слишком большие для обработки.")
        return super().write(chunk)


async def read_media(bot, file_ids):
    sizes = 0
    result = []
    for file_id in file_ids:
        info = await bot.get_file(file_id)
        if not info.file_path or sizes + (info.file_size or 0) > MAX_MEDIA_BYTES:
            raise ValueError("Файлы слишком большие для обработки.")
        with MediaBuffer(MAX_MEDIA_BYTES - sizes) as buffer:
            await bot.download_file(info.file_path, destination=buffer, timeout=10)
            content = buffer.getvalue()
        sizes += len(content)
        result.append(content)
    return tuple(result)


async def transcribe_voice(moderator, audio: bytes) -> str | None:
    if not moderator.available or not 0 < len(audio) <= MAX_MEDIA_BYTES:
        return None
    data = FormData()
    data.add_field("model", "openai/whisper-large-v3")
    data.add_field("language", "ru")
    data.add_field("file", audio, filename="voice.ogg", content_type="audio/ogg")
    try:
        async with moderator.session.post(
            "https://gen.pollinations.ai/v1/audio/transcriptions", data=data,
            headers={"Authorization": f"Bearer {moderator.api_key}"}, timeout=ClientTimeout(total=30),
        ) as response:
            response.raise_for_status()
            result = (await response.json())["text"].strip()
            return result[:4000] or None
    except (ClientError, TimeoutError, ValueError, TypeError, KeyError, AttributeError) as error:
        logger.warning("Pollinations не расшифровал голосовое: %s (%s).",
                       type(error).__name__, getattr(error, "status", "без HTTP-статуса"))
        return None
