# Project Architecture (v5.1.1)

> Tài liệu mô tả kiến trúc hệ thống, luồng sinh mã nguồn và ranh giới vận hành của Solo-Code Harness (`v5.1.1`).

## Tech Stack Core

- **Python CLI & Gates (`tools/`, `.github/scripts/`):** Thuần Python stdlib (`P2`), đóng gói thành zipapp đơn file `.solocode/dist/solocode.pyz`.
- **Hooks & Plugins:** Node.js (`eslint` kiểm tra) cho `.kilo/hooks/`, `.opencode/plugins/harness/index.js`, và plugin adapter opt-in tại `.gemini/antigravity/plugin/`.
- **Canonical Source (`P4`):** Mọi agent, command, instruction và skill gốc nằm tại `.kilo/`.

## Luồng Hoạt động (Data Flow)

```
[Canonical source: .kilo/]
              │
              ▼
[python tools/generate_harness.py --harness all]
      ┌───────┼──────────────┐
      ▼       ▼              ▼
[opencode_engine] [gemini_engine] [skills_engine]
      │               │              │
      ▼               ▼              ▼
 [.opencode/] [.gemini/antigravity/] [.agents/skills/]
```

## Delegation Lanes & Goals (`G1`–`G5`)

- **OpenCode / Kilo (`tools/config/model-roles.json`):** Thuần DeepSeek (`opencode-go/deepseek-v4.1-flash`, `R2`), điều phối qua `tools/opencode_delegate.py`.
- **Antigravity / Gemini (`tools/config/gemini-roles.json`):** Mặc định `gemini-helium-medium` / `gemini-helium-high` (hỗ trợ `SOLOCODE_MODEL_ANTIGRAVITY`), điều phối headless qua `tools/antigravity_delegate.py` (`--sandbox`, `--agent`, `--effort`, `--record-receipt`, `--task-key`) và GUI handoff qua `.gemini/antigravity/handoff/`.
- **Cross-Engine Safety:** Dùng chung `SharedState` directory lock (`exit 3`) và `SOLOCODE_DELEGATE_DEPTH` recursion guard (`exit 2`), tuân thủ `G1`–`G5` trong `docs/GOALS.md`.

## Các điểm cần lưu ý (Gotchas)

- **Không sửa trực tiếp file sinh tự động:** Mọi thay đổi agent/skill/instruction phải sửa tại `.kilo/` rồi chạy `python tools/generate_harness.py --harness all` và `python tools/deploy.py --root-lock`.
- **Ngoại lệ:** `.gemini/antigravity/knowledge/`, `.gemini/antigravity/handoff/`, `.gemini/antigravity/plugin/` và các command viết tay (`remember.md`, `code-review.md`) được giữ nguyên khi chạy generator.
