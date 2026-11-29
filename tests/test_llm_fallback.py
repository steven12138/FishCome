import pytest

from twin.config import Config
from twin.llm import build_llm
from twin.llm.base import LLMError
from twin.llm.fallback import FallbackLLM


class Broke:
    name = "deepseek"

    def __init__(self, message="https://api.deepseek.com -> 402: Insufficient Balance"):
        self.calls, self.message = 0, message

    async def complete(self, system, prompt):
        self.calls += 1
        raise LLMError(self.message)


class Fine:
    name = "claude_cli"
    last_reasoning = "thought"

    def __init__(self):
        self.calls = 0

    async def complete(self, system, prompt):
        self.calls += 1
        return "ok"


async def test_hard_failure_falls_through_and_opens_circuit():
    broke, fine = Broke(), Fine()
    llm = FallbackLLM([broke, fine])
    assert await llm.complete("s", "p") == "ok"
    assert llm.last_used == "claude_cli" and llm.last_reasoning == "thought"
    assert "402" in llm.last_errors[0]
    assert await llm.complete("s", "p") == "ok"
    assert broke.calls == 1 and fine.calls == 2      # circuit open: primary skipped
    assert llm.last_errors == []


async def test_transient_failure_retries_primary_next_time():
    broke, fine = Broke("timeout after 60s"), Fine()
    llm = FallbackLLM([broke, fine])
    await llm.complete("s", "p")
    await llm.complete("s", "p")
    assert broke.calls == 2


async def test_image_error_uses_text_backup_without_resending_attachments(tmp_path):
    class ImageBackend(Broke):
        async def complete_with_images(self, system, prompt, images):
            assert images == [("图", tmp_path / "image.png")]
            raise LLMError("image request failed")

    primary, backup = ImageBackend(), Fine()
    llm = FallbackLLM([primary, backup])
    assert await llm.complete_with_images("s", "p", [("图", tmp_path / "image.png")]) == "ok"
    assert primary.calls == 0 and backup.calls == 1
    assert llm.last_used == backup.name and "image request failed" in llm.last_errors[0]


async def test_all_failing_raises_with_every_reason():
    llm = FallbackLLM([Broke(), Broke("401 unauthorized")])
    with pytest.raises(LLMError, match="402.*401"):
        await llm.complete("s", "p")
    with pytest.raises(LLMError):          # all circuits open: still tries
        await llm.complete("s", "p")


def test_build_llm_wraps_only_when_fallback_configured(tmp_path):
    cfg = Config(tmp_path, {})
    cfg.llm.backend = "echo"
    assert build_llm(cfg).name == "echo"
    cfg.llm.backend, cfg.llm.fallback = "openai_compat", ["echo", "openai_compat"]
    cfg.llm.base_url, cfg.llm.model = "http://127.0.0.1:9", "m"
    llm = build_llm(cfg)
    assert isinstance(llm, FallbackLLM) and [b.name for b in llm.backends][1] == "echo"
    assert len(llm.backends) == 2
