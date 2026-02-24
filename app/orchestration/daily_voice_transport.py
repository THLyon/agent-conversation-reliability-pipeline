from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Callable, Optional

from loguru import logger

from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    EndFrame,
    SystemFrame,
    TextFrame,
    TranscriptionFrame,
    UserAudioRawFrame,
    StartFrame,
    LLMRunFrame, 
    LLMMessagesAppendFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
    AssistantTurnStoppedMessage,
    UserTurnStoppedMessage,
)
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.openai.tts import OpenAITTSService
from pipecat.transports.daily.transport import DailyParams, DailyTransport, DailyOutputTransportMessageFrame


class SharedConversationState:
    """
    Shared between the Teller and Customer agents (same process).

    teller_turn=True  → Bank Teller Bot may listen/respond
    teller_turn=False → Customer Bot may listen/respond

    Starts with teller_turn=True so Teller speaks first.
    """

    def __init__(self) -> None:
        self._teller_turn: bool = True

    @property
    def teller_turn(self) -> bool:
        return self._teller_turn

    def after_teller_spoke(self) -> None:
        """Teller finished speaking — hand off to Customer."""
        self._teller_turn = False
        logger.debug("[SharedConversationState] → Customer's turn")

    def after_customer_spoke(self) -> None:
        """Customer finished speaking — hand off to Teller."""
        self._teller_turn = True
        logger.debug("[SharedConversationState] → Teller's turn")


def _participant_id(frame) -> Optional[str]:
    return (
        getattr(frame, "participant_id", None)
        or getattr(frame, "user_id", None)
        or getattr(frame, "participantId", None)
        or getattr(frame, "user", None)
    )

class OnlyOtherParticipantTranscription(FrameProcessor):
    def __init__(self, get_other_id, is_my_turn, counters: "ConversationCounters"):
        super().__init__()
        self._get_other_id = get_other_id
        self._is_my_turn = is_my_turn
        self._counters = counters
        self._started = False

    async def process_frame(self, frame, direction):
        # Always let SystemFrames through (Start/End/etc)
        if isinstance(frame, SystemFrame):
            await super().process_frame(frame, direction)
            if isinstance(frame, StartFrame):
                self._started = True
            await self.push_frame(frame, direction)
            return

        # Drop everything until StartFrame is observed
        if not self._started:
            self._counters.dropped_frames_pre_start += 1
            return

        await super().process_frame(frame, direction)

        # Kickoff TextFrames always flow
        if isinstance(frame, TextFrame):
            await self.push_frame(frame, direction)
            return

        # Transcription: forward once we know who "other" is (don’t gate on turn)
        if isinstance(frame, TranscriptionFrame):
            other_id = self._get_other_id()
            if other_id is None:
                return
            pid = _participant_id(frame)
            if pid is not None and pid != other_id:
                return
            self._counters.transcription_frames_seen += 1
            await self.push_frame(frame, direction)
            return

        # Raw audio: gate on turn, filter by participant
        if isinstance(frame, UserAudioRawFrame):
            other_id = self._get_other_id()
            if other_id is None:
                return
            pid = _participant_id(frame)
            if pid is not None and pid != other_id:
                return
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)



class TurnChangeObserver(FrameProcessor):
    """
    Sits at the end of the pipeline and watches for BotStoppedSpeakingFrame.
    When detected, calls the callback to hand the turn to the other bot.
    All frames are forwarded unchanged.
    """

    def __init__(self, on_bot_stopped_speaking: Callable, on_turn_completed: Callable[[], None]):
        super().__init__()
        self._callback = on_bot_stopped_speaking
        self._on_turn_completed = on_turn_completed

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)

        if isinstance(frame, BotStoppedSpeakingFrame):
            await self._callback()
            self._on_turn_completed()
            


@dataclass(frozen=True)
class DailyVoiceTransportConfig:
    room_url: str
    token: str
    bot_name: str

    system_prompt: str
    max_assistant_turns: int = 4
    max_wallclock_seconds: int = 120

    openai_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    tts_model: str = "gpt-4o-mini-tts"
    tts_voice: str = "alloy"

    transcription_enabled: bool = True
    enable_counters: bool = True
    enable_metrics: bool = True



class ConversationCounters:
    def __init__(self) -> None:
        self.assistant_messages_appended = 0
        self.llm_runs_queued = 0
        self.turns_spoken = 0
        self.dropped_frames_pre_start = 0
        self.dropped_frames_not_my_turn = 0
        self.transcription_frames_seen = 0


class DailyVoiceAgent:
    def __init__(
        self,
        cfg: DailyVoiceTransportConfig,
        shared_state: SharedConversationState,
    ) -> None:
        self.cfg = cfg
        self._shared = shared_state
        self._runner = PipelineRunner()
        self._task: Optional[PipelineTask] = None
        self._transport: Optional[DailyTransport] = None

        self._start_ts = 0.0
        self._stop_reason: str = "unknown"
        self._other_participant_id: Optional[str] = None
        self._counters = ConversationCounters()
        self._did_kickoff = False
        self._conversation_ended = False      # set when this bot has sent its final utterance
        self._received_final_utterance = False # set when we receive is_final=True from other bot

        self._done = asyncio.Event()

    @property
    def done(self) -> asyncio.Event:
        return self._done

    def _is_my_turn(self) -> bool:
        if self.cfg.bot_name == "Bank Teller Bot":
            return self._shared.teller_turn
        return not self._shared.teller_turn

    async def _on_bot_stopped_speaking(self) -> None:
        """Switch turns after this bot's TTS finishes."""
        logger.debug(f"[{self.cfg.bot_name}] BotStoppedSpeakingFrame — switching turn")
        if self.cfg.bot_name == "Bank Teller Bot":
            self._shared.after_teller_spoke()
        else:
            self._shared.after_customer_spoke()
    
    async def _start_conversation(self, kickoff_user_text: str) -> None:
        """
        Pipecat-native kickoff:
        1) Append a user message into the LLM context
        2) Trigger the LLM explicitly with LLMRunFrame()
        """
        if not self._task:
            return

        self._counters.llm_runs_queued += 1

        await self._task.queue_frames([
            LLMMessagesAppendFrame(
                [{"role": "user", "content": kickoff_user_text}],
                run_llm=False,
            ),
            LLMRunFrame(),
        ])

        logger.info(
            f"[{self.cfg.bot_name}] kickoff queued via LLMMessagesAppendFrame + LLMRunFrame "
            f"llm_runs_queued={self._counters.llm_runs_queued}"
        )


    async def run(self) -> dict:
        self._start_ts = time.time()

        api_key = self.cfg.openai_api_key or os.getenv("OPENAI_API_KEY", "")
        if not api_key:
            raise RuntimeError("Missing OPENAI_API_KEY (env or config).")

        transport = DailyTransport(
            self.cfg.room_url,
            self.cfg.token,
            self.cfg.bot_name,
            DailyParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                transcription_enabled=self.cfg.transcription_enabled,
            ),
        )
        self._transport = transport

        llm = OpenAILLMService(api_key=api_key, model=self.cfg.llm_model)
        self._llm = llm
        tts = OpenAITTSService(api_key=api_key, model=self.cfg.tts_model, voice=self.cfg.tts_voice)

        context = LLMContext(
            [{"role": "system", "content": self.cfg.system_prompt}]
        )
        user_agg, assistant_agg = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                vad_analyzer=SileroVADAnalyzer(),
            ),
        )

        @transport.event_handler("on_app_message")
        async def _on_app_message(_transport, msg, sender):
            # Expect: {"type": "bot_utterance", "text": "..."}
            if not isinstance(msg, dict):
                return
            if msg.get("type") != "bot_utterance":
                return

            # If we've already sent our final utterance, ignore incoming messages
            if self._conversation_ended:
                return

            text = (msg.get("text") or "").strip()
            if not text:
                return

            if msg.get("is_final"):
                self._received_final_utterance = True
                logger.info(f"[{self.cfg.bot_name}] received final utterance from other bot — will stop after responding")

            if not self._task:
                return

            self._counters.llm_runs_queued += 1
            logger.info(f"[{self.cfg.bot_name}] received bot_utterance -> queue LLMRunFrame llm_runs_queued={self._counters.llm_runs_queued}")

            await self._task.queue_frames([
                LLMMessagesAppendFrame([{"role": "user", "content": text}], run_llm=False),
                LLMRunFrame(),
            ])

        @assistant_agg.event_handler("on_assistant_turn_stopped")
        async def _on_assistant_turn_stopped(_agg, message: AssistantTurnStoppedMessage):
            self._counters.assistant_messages_appended += 1
            is_final_turn = (self._counters.assistant_messages_appended >= self.cfg.max_assistant_turns)

            spoken = (message.content or "").strip()
            if spoken and self._other_participant_id:
                try:
                    await self._task.queue_frame(
                        DailyOutputTransportMessageFrame(
                            message={"type": "bot_utterance", "text": spoken, "is_final": is_final_turn},
                            participant_id=self._other_participant_id,
                        )
                    )
                    logger.info(f"[{self.cfg.bot_name}] sent bot_utterance to other len={len(spoken)} is_final={is_final_turn}")
                except Exception as e:
                    logger.warning(f"[{self.cfg.bot_name}] send_app_message failed: {e}")

            if is_final_turn:
                # Mark ourselves as done sending — don't respond to the other bot's goodbye
                self._conversation_ended = True
                logger.info(f"[{self.cfg.bot_name}] final utterance sent — waiting for other bot to finish and leave")


        def _on_turn_completed():
            self._counters.turns_spoken += 1
            logger.info(f"[{self.cfg.bot_name}] turns_spoken={self._counters.turns_spoken}")

            # Customer Bot: stop after its goodbye response to Teller's final utterance
            # Teller: stays alive until on_participant_left fires when Customer Bot leaves
            if self._received_final_utterance:
                logger.info(f"[{self.cfg.bot_name}] goodbye spoken — leaving")
                self._stop_reason = "conversation_complete"
                asyncio.create_task(self.stop())



        tx_filter = OnlyOtherParticipantTranscription(
            get_other_id=lambda: self._other_participant_id,
            is_my_turn=self._is_my_turn,
            counters=self._counters,
        )


        turn_observer = TurnChangeObserver(
            on_bot_stopped_speaking=self._on_bot_stopped_speaking,
            on_turn_completed=_on_turn_completed,
        )

        in_proc = transport.input()
        out_proc = transport.output()

        pipeline = Pipeline([
            in_proc,
            tx_filter,
            user_agg,
            llm,
            tts,
            out_proc,
            assistant_agg,   # append what was actually spoken
            turn_observer,
        ])





        self._task = PipelineTask(
            pipeline,
            enable_rtvi=False,
            params=PipelineParams(
                enable_metrics=self.cfg.enable_metrics,
                enable_usage_metrics=True,
            ),
        )

        @transport.event_handler("on_error")
        async def _on_error(_transport, error):
            # Transcription permission failures are non-fatal — the bots can still
            # converse via raw audio + VAD.  Don't kill the pipeline over them.
            if "transcription" in str(error).lower():
                logger.warning(f"[{self.cfg.bot_name}] transcription_error (non-fatal): {error}")
                return
            logger.error(f"[{self.cfg.bot_name}] transport_error: {error}")
            self._stop_reason = "transport_error"
            await self.stop()

        @transport.event_handler("on_participant_joined")
        async def _on_participant_joined(_transport, participant):
            pid = participant.get("id")
            info = participant.get("info") or {}
            pname = (
                info.get("userName")
                or info.get("user_name")
                or participant.get("userName")
                or participant.get("user_name")
                or participant.get("name")
                or ""
            )

            logger.info(f"[{self.cfg.bot_name}] participant_joined id={pid} name={pname}")

            BOT_NAMES = {"Bank Teller Bot", "Customer Bot"}
            if pname not in BOT_NAMES:
                logger.info(f"[{self.cfg.bot_name}] ignoring non-bot participant id={pid} name={pname}")
                return

            if pname == self.cfg.bot_name:
                return

            did_set_other = False

            if self._other_participant_id is None and pid:
                self._other_participant_id = pid
                did_set_other = True
                logger.info(f"[{self.cfg.bot_name}] other_participant_id={pid} name={pname}")

                if self.cfg.transcription_enabled:
                    try:
                        await transport.capture_participant_transcription(pid)
                    except Exception as e:
                        logger.warning(f"[{self.cfg.bot_name}] capture_participant_transcription failed (non-fatal): {e}")

            if did_set_other:
                self._maybe_kickoff()


        @transport.event_handler("on_participant_left")
        async def _on_participant_left(_transport, participant, reason):
            pid = participant.get("id")
            logger.info(f"[{self.cfg.bot_name}] participant_left id={pid} reason={reason}")
            if pid and pid == self._other_participant_id:
                self._stop_reason = "other_left"
                await self.stop()

        asyncio.create_task(self._wallclock_guard())

        try:
            await self._runner.run(self._task)
        finally:
            await self._leave_transport_safely()
            self._done.set()

        return self._summary()

    async def _wallclock_guard(self) -> None:
        await asyncio.sleep(self.cfg.max_wallclock_seconds)
        if not self._done.is_set():
            self._stop_reason = "wallclock_timeout"
            await self.stop()
    
    def _maybe_kickoff(self) -> None:
        if self._did_kickoff:
            return
        if not self._task:
            return
        if not self._other_participant_id:
            return
        if self.cfg.bot_name != "Bank Teller Bot":
            return

        self._did_kickoff = True
        asyncio.create_task(self._start_conversation(
            "Greet the customer warmly and ask how you can help them today."
        ))


    async def stop(self) -> None:
        if self._done.is_set():
            return

        try:
            if self._task:
                await self._task.queue_frame(EndFrame())
        except Exception as e:
            logger.warning(f"[{self.cfg.bot_name}] failed to queue EndFrame: {e}")

        try:
            if self._task:
                await self._task.cancel()
        except Exception as e:
            logger.warning(f"[{self.cfg.bot_name}] failed to cancel task: {e}")

        await self._leave_transport_safely()
        self._done.set()

    async def _leave_transport_safely(self) -> None:
        try:
            if self._transport:
                await self._transport.leave()
        except AttributeError:
            try:
                await self._transport.disconnect()
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"[{self.cfg.bot_name}] transport leave error: {e}")

    def _summary(self) -> dict:
        dur_ms = int((time.time() - self._start_ts) * 1000)
        return {
            "bot": self.cfg.bot_name,
            "stop_reason": self._stop_reason,
            "duration_ms": dur_ms,
            "llm_runs_queued": self._counters.llm_runs_queued,
            "assistant_messages_appended": self._counters.assistant_messages_appended,
            "transcription_frames_seen": self._counters.transcription_frames_seen,
            "dropped_frames_pre_start": self._counters.dropped_frames_pre_start,
            "dropped_frames_not_my_turn": self._counters.dropped_frames_not_my_turn,
            "other_participant_id": self._other_participant_id,
        }
