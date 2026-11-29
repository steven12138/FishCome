# Third-party notices

FishCome is released under the MIT License (see [LICENSE](LICENSE)). The parts below come from, or
are credited to, other projects.

## MaiBot

- https://github.com/Mai-with-u/MaiBot — Copyright © MaiBot 项目团队 and contributors (GPL-3.0)
- The main loop borrows from MaiBot's Focus mode (Maisaka): the planner / replyer split, the
  reply / wait tools, per-chat debounce and context compaction. Files that drew on it say so in
  their headers (`src/twin/focus/debounce.py`, `prompts.py`, `context.py`, `loop.py`).

## humanizer rules — MIT

`src/twin/focus/humanize.py` condenses and adapts writing rules from:

- humanizer-zh — https://github.com/wangyuanchuan2022/humanizer-zh — Copyright (c) 2026 wangyuanchuan2022
- humanizer-zh-cn — https://github.com/holygeek00/humanizer-zh-cn — Copyright (c) 2025 Siqi Chen
- humanizer — https://github.com/blader/humanizer — Copyright (c) 2025 Siqi Chen

```
MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Character sheet — CC BY-NC-SA 4.0

`profiles/sandbox-agent/references/self.png` is community fan art under CC BY-NC-SA 4.0
(non-commercial) and is not covered by the MIT License; attribution is in
[profiles/sandbox-agent/references/ATTRIBUTION.md](profiles/sandbox-agent/references/ATTRIBUTION.md).

## Not in this repository

- **Console** — a modified [Open WebUI](https://github.com/open-webui/open-webui), kept in a
  separate repository under the Open WebUI License (BSD-3-Clause terms plus a branding clause:
  the "Open WebUI" name and marks stay; a custom `WEBUI_NAME` is shown as "<name> (Open WebUI)").
  It talks to FishCome over HTTP only.
- **Runtime services** — SearXNG and Playwright run from their own container images; only
  configuration and a Dockerfile are included here.
- **Ideas** — Generative Agents, Inner Thoughts, HUMA, MemGPT/Letta, aurabot, dsh-fish-soul,
  browser-use, opencode-openai-codex-auth and ChatMock are credited for designs this project follows.
