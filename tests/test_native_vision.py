import io
import json

import pytest
from PIL import Image

from twin.agent import Agent, Decision
from twin.config import Config
from twin.events import Message
from twin.llm.api_backends import OpenAICompatAPI
from twin.llm.base import LLMError
from twin.memory.store import Store
from twin.vision import image_block


def make_image(path):
    raw = io.BytesIO()
    Image.new("RGB", (12, 12), "magenta").save(raw, format="PNG")
    path.write_bytes(raw.getvalue())


async def test_native_vision_uses_content_type_and_message_label(tmp_path, monkeypatch):
    image = tmp_path / "image.jpg"
    make_image(image)
    model = OpenAICompatAPI("https://example.com", None, "deepseek-flash")
    expected = image_block(image)
    assert expected["image_url"]["url"].startswith("data:image/png;base64,")

    async def chat(messages):
        assert messages[-1]["content"] == [
            {"type": "text", "text": "What is the color?"},
            {"type": "text", "text": "消息 p1 的图片"},
            expected,
        ]
        return {"content": "magenta"}

    monkeypatch.setattr(model, "chat", chat)
    assert await model.complete_with_images("Read the image", "What is the color?", [
        ("消息 p1 的图片", image),
    ]) == "magenta"


@pytest.mark.parametrize("vision_fails", [False, True])
async def test_persona_reply_attaches_only_local_wechat_media(tmp_path, vision_fails):
    cfg = Config(tmp_path, {})
    cfg.agent.independent_persona = True
    cfg.agent.persona = "水草"
    cfg.wechat.native_vision_reply = True
    store = Store(cfg.data_dir / "messages.sqlite3")
    media = cfg.data_dir / "media"
    media.mkdir()
    image, outside = media / "in.jpg", tmp_path / "outside.jpg"
    make_image(image)
    make_image(outside)

    class Model:
        async def complete_with_images(self, system, prompt, images):
            assert "AI 角色" in system and "模仿" not in system
            assert json.loads(prompt)["persona"] == "水草"
            assert images == [("消息 p1 的图片", image)]
            if vision_fails:
                raise LLMError("image unavailable")
            return "洋红色"

        async def complete(self, system, prompt):
            assert vision_fails
            assert json.loads(prompt)["incoming"][0]["text"] == "[图片：这是一张带圆形的图]"
            return "是圆形"

    try:
        agent = Agent(cfg, store, Model())
        scene = agent.observe([
            Message("wechat", "peer", "p1", "peer", "朋友", "这是一张带圆形的图", kind="image", media=str(image)),
            Message("wechat", "peer", "p2", "peer", "朋友", "附件", kind="image", media=str(outside)),
        ], preview=True)
        lines = await agent.express(scene, Decision("answer", "p1"))
        assert lines == (["是圆形"] if vision_fails else ["洋红色"])
    finally:
        store.db.close()


async def test_vision_describes_through_codex_when_primary_is_codex(tmp_path, monkeypatch):
    from twin.vision import Vision

    cfg = Config(tmp_path, {})
    cfg.llm.backend, cfg.llm.model = "codex_cli", "gpt-x"
    cfg.llm.fallback = ["deepseek:deepseek-flash", "claude_cli"]
    image = tmp_path / "pic.jpg"
    make_image(image)
    vision = Vision(cfg, cache_path=tmp_path / "descriptions.json")
    assert vision.candidates() == [("codex_cli", "gpt-x"), ("deepseek", "deepseek-flash")]
    calls = []

    async def codex(self, system, prompt, images):
        calls.append((self.model, images))
        raise LLMError("codex down")

    async def api(self, prompt, block, backend, model):
        calls.append((backend, model))
        return "一个洋红色的圆"

    monkeypatch.setattr("twin.llm.cli_backends.CodexCLI.complete_with_images", codex)
    monkeypatch.setattr(Vision, "_call", api)
    assert await vision.describe(image) == "一个洋红色的圆"
    assert calls == [("gpt-x", [("图片", image)]), ("deepseek", "deepseek-flash")]
    assert vision.cached(image, "image") == "一个洋红色的圆"
