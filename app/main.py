from __future__ import annotations

import asyncio
import os
from dotenv import load_dotenv
from loguru import logger

from app.orchestration.daily_voice_transport import DailyVoiceAgent, DailyVoiceTransportConfig, SharedConversationState

from pathlib import Path
load_dotenv(dotenv_path=Path(__file__).resolve().parents[1] / ".env", override=True)


OUTRIVAL_MODE = os.getenv("OUTRIVAL_MODE", "text")
logger.info(f"[boot] OUTRIVAL_MODE={OUTRIVAL_MODE}")


def _teller_prompt() -> str:
    return (
        "You are a bank teller in a voice call with a customer.\n"
        "Be concise, natural, and helpful.\n"
        "Ask 1 question at a time.\n"
        "Do not reveal any sensitive data.\n"
        "Keep the conversation to a handful of turns, then politely wrap up.\n"
    )


def _customer_prompt() -> str:
    return (
        "You are a customer calling your bank.\n"
        "Be concise and realistic.\n"
        "You want to check your balance and ask about overdraft fees.\n"
        "Answer questions briefly.\n"
        "After a few exchanges, thank the teller and end the call.\n"
    )


async def run_audio() -> None:
    room_url = os.getenv("DAILY_ROOM_URL", "")
    token = os.getenv("DAILY_TOKEN", "")
    if not room_url:
        raise RuntimeError("Missing DAILY_ROOM_URL in env.")
    token = os.getenv("DAILY_TOKEN", "")


    openai_key = os.getenv("OPENAI_API_KEY", "")
    if not openai_key:
        raise RuntimeError("Missing OPENAI_API_KEY in env.")

    shared_state = SharedConversationState()

    teller = DailyVoiceAgent(
        DailyVoiceTransportConfig(
            room_url=room_url,
            token=token,
            bot_name="Bank Teller Bot",
            system_prompt=_teller_prompt(),
            openai_api_key=openai_key,
            max_assistant_turns=4,
            max_wallclock_seconds=120,
            transcription_enabled=False,
            tts_voice="shimmer",
        ),
        shared_state=shared_state,
    )
# 1 second to respond
# try to use diff sst and tts if necessary
    # cortesia
# leave based on cue not based on time or number of turns
    customer = DailyVoiceAgent(
        DailyVoiceTransportConfig(
            room_url=room_url,
            token=token,
            bot_name="Customer Bot",
            system_prompt=_customer_prompt(),
            openai_api_key=openai_key,
            max_assistant_turns=4,
            max_wallclock_seconds=120,
            transcription_enabled=False,
        ),
        shared_state=shared_state,
    )

    results = await asyncio.gather(teller.run(), customer.run(), return_exceptions=True)

    logger.info("=== RUN SUMMARY ===")
    for r in results:
        logger.info(r)


async def async_main() -> None:
    if OUTRIVAL_MODE == "audio":
        await run_audio()
    else:
        raise RuntimeError("This snippet only covers audio mode. Keep your Phase 1 text path as-is.")


# Your CLI entrypoint should call a SYNC function, not an async coroutine.
def main() -> None:
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
