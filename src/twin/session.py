"""One serial outbox per chat. Ingress can invalidate work at every await boundary."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from uuid import uuid4

from .agent import Agent, Decision
from .channels.base import DeliveryError
from .events import Message
from .group import EXCHANGE_GAP
from .rhythm import Rhythm

log = logging.getLogger(__name__)


class SessionActor:
    def __init__(self, agent: Agent, rhythm: Rhythm, preview: bool,
                 deliver: Callable[[Message, str], Awaitable[None]]):
        self.agent, self.rhythm, self.preview, self.deliver = agent, rhythm, preview, deliver
        self.pending: list[Message] = []
        self.current: list[Message] = []
        self.deadline = self.first = 0.0
        self.last_arrival = float("-inf")
        self.version = 0
        self.in_send = False
        self.drawing = False
        self.sent_in_turn = False
        self.worker: asyncio.Task | None = None
        self.driver: asyncio.Task | None = None
        self.changed = asyncio.Event()
        self.active_turn = ""
        self.reflection: asyncio.Task | None = None

    def invalidate(self, *, cancel_drawing: bool = False):
        self.version += 1
        if self.worker and not self.worker.done() and not self.in_send and (cancel_drawing or not self.drawing):
            self.worker.cancel()

    def takeover(self):
        self.pending.clear()
        self.current = []
        self.invalidate(cancel_drawing=True)
        self.changed.set()

    def has_group_turn(self, msg: Message) -> bool:
        tail = self.pending[-1] if self.pending else self.current[-1] if self.current else None
        return tail is not None and 0 <= msg.ts - tail.ts <= EXCHANGE_GAP

    def put(self, msg: Message, *, group_turn: bool = False):
        now = asyncio.get_running_loop().time()
        if not self.pending:
            self.first = now
        continuing_group = group_turn and self.has_group_turn(msg)
        if (self.current and self.worker and not self.worker.done()
                and (not msg.is_group or continuing_group
                     or (msg.channel == "wechat" and (msg.mentions_me or msg.reply_to_me)))):
            if not self.drawing:
                if msg.channel != "wechat" or (not self.in_send and not self.sent_in_turn):
                    self.pending = self.current + self.pending
                self.current = []
            self.invalidate()
        self.pending.append(msg)
        quiet = (self.rhythm.quiet(True, False) if group_turn
                 else self.rhythm.quiet(now - self.last_arrival < 30, msg.mentions_me or msg.reply_to_me))
        self.deadline = min(self.first + self.rhythm.seconds("cap", 10), now + quiet)
        self.last_arrival = now
        self.changed.set()
        if self.driver is None or self.driver.done():
            self.driver = asyncio.create_task(self.run())

    async def run(self):
        while self.pending:
            self.changed.clear()
            delay = self.deadline - asyncio.get_running_loop().time()
            if delay > 0:
                try:
                    await asyncio.wait_for(self.changed.wait(), delay)
                    continue
                except TimeoutError:
                    pass
            batch, self.pending = self.pending, []
            if not batch:
                continue
            batch.sort(key=lambda m: m.ts)
            self.current = batch
            self.sent_in_turn = False
            self.worker = asyncio.create_task(self._run_turn(batch, self.version))
            try:
                await self.worker
            except asyncio.CancelledError:
                self.agent.store.trace(self.active_turn, batch[-1].key, "turn_end",
                                       {"status": "interrupted"})
                if asyncio.current_task().cancelling():
                    raise
            except Exception as exc:
                log.error("Turn failed (%s) in %s", type(exc).__name__, batch[-1].key)
                self.agent.store.fail_turn(self.active_turn, batch[-1].key, exc)
                self.agent.store.turn(batch[-1].key, batch[-1].msg_id, "error",
                                      type(exc).__name__, self.preview, turn_id=self.active_turn)
                self.agent.store.finish_reply(batch)
            else:
                self.agent.store.finish_reply(batch)
            finally:
                self.current = []
                self.worker = None
                self.active_turn = ""
            self._reflect(batch[-1].key)

    def _reflect(self, key):
        """Refresh relationship memory off the reply path; failures only log."""
        if self.reflection and not self.reflection.done():
            return

        async def run():
            try:
                await self.agent.conversation.compact(key, self.agent.llm)
                await self.agent.reflect(key)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("relationship memory refresh failed for %s: %s", key, exc)
        self.reflection = asyncio.create_task(run())

    async def _run_turn(self, batch: list[Message], version: int):
        if batch[-1].channel == "wechat":
            await self.turn(batch, version)
        else:
            async with self.agent.focus:
                if version == self.version:
                    await self.turn(batch, version)

    async def turn(self, batch: list[Message], version: int):
        key = batch[-1].key
        turn_id = uuid4().hex
        self.active_turn = turn_id
        self.agent.store.trace(turn_id, key, "turn_start", {
            "preview": self.preview,
            "batch": [asdict(message) for message in batch],
        })
        scene = self.agent.observe(batch, self.preview, turn_id)
        due = self.rhythm.latency(scene.style, scene.active) - max(0, time.time() - batch[-1].ts)
        loop = asyncio.get_running_loop()
        earliest = loop.time() + max(0, due)
        self.agent.store.trace(turn_id, key, "rhythm", {
            "latency_due": round(due, 3), "conversation_active": scene.active,
            "style_scope": scene.style.scope,
            "style_latencies": (scene.style.active_latencies if scene.active else scene.style.latencies)[-8:],
        })
        group_decision = await self._decide(scene) if scene.data.get("group_turn") else None
        if version != self.version:
            self.agent.store.trace(turn_id, key, "turn_end", {"status": "interrupted"})
            return
        if (self.agent.cfg.agent.core_loop and hasattr(self.agent.llm, "chat") and not scene.data.get("image_requested")
                and (group_decision is None or group_decision.action not in {"listen", "research", "draw"})):
            from .core import core_turn
            if group_decision is not None:
                scene.data["group_decision"] = asdict(group_decision)
            try:
                status = await core_turn(self.agent, self, batch, turn_id, scene, earliest, version)
            except Exception as error:   # no tool calling right now: use the plain pipeline
                log.warning("core loop failed (%s); falling back", type(error).__name__)
                self.agent.store.trace(turn_id, key, "core_fallback", {"error": f"{type(error).__name__}: {error}"[:300]})
            else:
                self.agent.store.turn(key, batch[-1].msg_id, "core", status, self.preview, turn_id=turn_id)
                self.agent.store.trace(turn_id, key, "turn_end", {"status": status, "action": "core"})
                return
        decision = group_decision if group_decision is not None else await self._decide(scene)
        if version != self.version:
            self.agent.store.trace(turn_id, key, "turn_end", {"status": "interrupted"})
            return
        self.agent.store.observe_tone(key, self.preview, decision.tone)
        if decision.action == "draw":
            status = await self.draw_picture(batch, decision.cue, earliest, version)
            if status not in {"unavailable", "failed"}:
                self.agent.store.turn(key, decision.focus, "draw", status, self.preview,
                                      strength=decision.strength, tone=decision.tone, cue=decision.cue, turn_id=turn_id)
                self.agent.store.trace(turn_id, key, "turn_end", {"status": status, "action": "draw"})
                return
            scene.data["drawing_outcome"] = status
            decision = Decision("ack", decision.focus, "用一句短话自然接梗，合适也可以不发。图还没画出来。",
                                3, decision.tone)
        if decision.action == "listen":
            self.agent.store.turn(key, decision.focus, "listen", "silent", self.preview,
                                  strength=decision.strength, tone=decision.tone,
                                  cue=decision.cue, turn_id=turn_id)
            self.agent.store.trace(turn_id, key, "turn_end",
                                   {"status": "listen", "action": decision.action})
            return
        lines = await self.agent.express(scene, decision)
        if not lines:
            self.agent.store.turn(key, decision.focus, decision.action, "silent", self.preview,
                                  strength=decision.strength, tone=decision.tone,
                                  cue=decision.cue, turn_id=turn_id)
            self.agent.store.trace(turn_id, key, "turn_end",
                                   {"status": "silent", "action": decision.action})
            return
        target = next((m for m in batch if m.msg_id == decision.focus), batch[-1])
        if target.channel == "wechat":
            target = batch[-1]  # native freshness is measured against the entire turn
        for i, line in enumerate(lines):
            delay = self.rhythm.gap(line, scene.style) if i else earliest - loop.time()
            await asyncio.sleep(max(0, delay))
            if version != self.version or self.agent.store.muted(key):
                self.agent.store.trace(turn_id, key, "delivery_skipped", {
                    "index": i, "text": line,
                    "reason": "interrupted" if version != self.version else "takeover",
                })
                self.agent.store.trace(turn_id, key, "turn_end",
                                       {"status": "interrupted", "action": decision.action, "sent": i})
                return
            if i == 0:
                # Once delivery starts, a restart must not replay a potentially sent reply.
                self.agent.store.finish_reply(batch)
            self.in_send = True
            try:
                await self.deliver(target, line)
                self.sent_in_turn = True
                if i == 0:
                    self.agent.store.turn(key, decision.focus, decision.action,
                                          "preview" if self.preview else "sent", self.preview,
                                          strength=decision.strength, tone=decision.tone,
                                          cue=decision.cue, turn_id=turn_id)
                self.agent.store.trace(turn_id, key, "delivery", {
                    "index": i, "text": line,
                    "outcome": "preview" if self.preview else "sent",
                })
            except DeliveryError as error:
                if error.code == "stale_reply":
                    self.agent.store.trace(turn_id, key, "delivery_skipped", {
                        "index": i, "text": line, "reason": "newer_message", "sent_chunks": error.sent})
                    self.agent.store.trace(turn_id, key, "turn_end", {
                        "status": "interrupted_after_delivery" if i or error.sent else "interrupted",
                        "action": decision.action, "sent": i})
                    return
                self.agent.store.fail_turn(turn_id, key, error, sent=i, action=decision.action,
                                           code=error.code, draft=line, sent_chunks=error.sent)
                self.agent.store.turn(key, decision.focus, decision.action, error.code, self.preview,
                                      strength=decision.strength, tone=decision.tone,
                                      cue=str(error), turn_id=turn_id)
                log.warning("微信回复处理结束 (%s): %s", error.code, error)
                return
            finally:
                self.in_send = False
            if version != self.version:
                self.agent.store.trace(turn_id, key, "turn_end",
                                       {"status": "interrupted_after_delivery"})
                return
        self.agent.store.trace(turn_id, key, "turn_end",
                               {"status": "complete", "action": decision.action,
                                "sent": len(lines)})

    async def _decide(self, scene):
        decision = await self.agent.decide(scene, followup=False)
        if decision.action != "wait":
            return decision
        self.agent.store.turn(scene.key, decision.focus, "wait", "deferred", self.preview,
                              strength=decision.strength, tone=decision.tone,
                              cue=decision.cue, turn_id=self.active_turn)
        pause = self.rhythm.seconds("followup", 4)
        self.agent.store.trace(self.active_turn, scene.key, "wait", {"seconds": pause})
        await asyncio.sleep(pause)
        return await self.agent.decide(scene, followup=True)

    async def draw_picture(self, batch: list[Message], concept: str, earliest: float, version: int) -> str:
        from .tools import draw

        target = batch[-1]
        key = target.key
        store = self.agent.store
        if version != self.version or store.muted(key):
            return "interrupted"
        if not concept.strip() or not self.agent.cfg.agent.draw_memes or (job := draw.reserve(store, self.agent.cfg)) is None:
            return "unavailable"
        store.trace(self.active_turn, key, "tool", {"name": "draw_meme"})
        self.drawing = True
        generated = False
        try:
            path = await draw.generate(self.agent.cfg, concept)
            generated = True
            checked_version = self.version
            target = await self._picture_target(batch, concept)
        except (OSError, TimeoutError, RuntimeError) as error:
            store.trace(self.active_turn, key, "tool_result", {"tool": "draw_meme", "error": str(error)[:200]})
            return "failed"
        finally:
            draw.finish(store, job, generated)
            self.drawing = False
        await asyncio.sleep(max(0, earliest - asyncio.get_running_loop().time()))
        if (target is None or checked_version != self.version or store.muted(key)
                or store.owner_paused_until(key)):
            store.trace(self.active_turn, key, "delivery_skipped", {"reason": "newer_message_or_takeover", "kind": "image"})
            return "interrupted"
        store.finish_reply(batch)
        self.in_send = True
        try:
            await self.agent.hub.deliver_image(target, str(path), concept[:180])
        except DeliveryError as error:
            if error.code == "stale_reply":
                store.trace(self.active_turn, key, "delivery_skipped", {"reason": "newer_message", "kind": "image"})
                return "interrupted"
            store.fail_turn(self.active_turn, key, error, action="draw", code=error.code)
            return "blocked"
        finally:
            self.in_send = False
        self.sent_in_turn = True
        if target.msg_id != batch[-1].msg_id:
            matching = next((i for i, m in enumerate(self.pending) if m.msg_id == target.msg_id), None)
            if matching is not None:
                store.finish_reply(self.pending[:matching + 1])
                del self.pending[:matching + 1]
        outcome = "preview" if self.preview else "sent"
        store.trace(self.active_turn, key, "delivery", {"kind": "image", "text": concept[:180], "outcome": outcome})
        return outcome

    async def _picture_target(self, batch: list[Message], concept: str) -> Message | None:
        """Keep a slower image draft only if it still fits what people are saying."""
        from .tools.draw import still_relevant

        original = batch[-1]
        store = self.agent.store
        if store.muted(original.key) or store.owner_paused_until(original.key):
            return None
        timeline = store.recent(original.key, 40)
        index = next((i for i, message in enumerate(timeline) if message.msg_id == original.msg_id), None)
        if index is None:
            return None
        followups = [m for m in timeline[index + 1:] if not m.outgoing and m.kind not in {"system", "notification"}]
        if not followups:
            return original
        fits = await still_relevant(self.agent.llm, concept, batch, followups)
        store.trace(self.active_turn, original.key, "tool_result", {
            "tool": "draw_meme", "still_relevant": fits, "new_messages": len(followups)})
        return followups[-1] if fits else None
