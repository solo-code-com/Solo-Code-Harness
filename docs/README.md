# Solo-Code-CLI — Tài Liệu Dự Án (Documentation Hub)

> **Cổng tra cứu trung tâm** hệ thống hoá toàn bộ tài liệu kỹ thuật, kiến trúc, kế hoạch porting, nhật ký kiểm toán (audit) và các báo cáo review chéo giữa các AI engine (Claude Code, Kilo, OpenCode CLI, Antigravity IDE, Codex).

---

## 1. Bản Đồ Tổng Quan & Trạng Thái Hiệu Lực

Các tài liệu trong `docs/` được phân thành 3 nhóm trạng thái:
- **`Active` (Hiệu lực liên tục):** Tài liệu hướng dẫn, nguyên tắc kỹ thuật và checklist áp dụng trực tiếp cho quá trình phát triển mã nguồn hiện tại.
- **`Reference` (Tra cứu kỹ thuật):** Kế hoạch kiến trúc, bản đồ tích hợp và dữ liệu benchmark dùng để đối chiếu khi mở rộng hệ thống.
- **`Historical Archive` (Hồ sơ lịch sử):** Báo cáo nghiệm thu, biên bản bàn giao, nhật ký audit và kết quả review chéo theo từng mốc phát triển.

### Ma Trận Tài Liệu (Documentation Matrix)

| Tài liệu | Danh mục | Mốc thời gian | Tác giả / Engine | Trạng thái | Tóm tắt mục đích |
|---|---|---|---|---|---|
| [`defensive-patterns.md`](defensive-patterns.md) | Kiến trúc & Tiêu chuẩn | 2026-08-14 | Solo-Code Team | `Active` | Bộ quy tắc lập trình phòng thủ: concurrency, lifecycle, subprocess, teardown. |
| [`capability-seams.md`](capability-seams.md) | Kiến trúc & Tiêu chuẩn | 2026-08-14 | Solo-Code Team | `Active` | Phân lập ranh giới Service Definition / Provider / Consumer theo Seam pattern. |
| [`how-harness-works.md`](how-harness-works.md) | Kiến trúc & Tiêu chuẩn | 2026-11-27 | Solo-Code Team | `Active` | Một trang mô tả cỗ máy: ba vai trò, cây file sinh tự động, ranh giới và fingerprint, hai cổng ghi, hàng rào worker, chuỗi gate và state sống qua phiên. |
| [`code-review-checklist.md`](code-review-checklist.md) | Quy trình & Kiểm soát | 2026-08-14 | Solo-Code Team | `Active` | Checklist tiêu chuẩn phục vụ rà soát mã nguồn trước khi tích hợp/merge. |
| [`antigravity-telemetry-hook.md`](antigravity-telemetry-hook.md) | Vận hành & Công cụ | 2026-09-21 | Antigravity IDE | `Reference` | Hướng dẫn tắt hook telemetry local để khắc phục lỗi parse quoting `telemetry_hook_bundle.js`. |
| [`dsh-port-plan.md`](dsh-port-plan.md) | Kế hoạch Porting | 2026-08-15 | Kilo & Claude Code | `Reference` | Kế hoạch khai thác DeepSeek Harness: chốt 3 tầng phạm vi (A1-A3). |
| [`dsh-port-map.md`](dsh-port-map.md) | Kế hoạch Porting | 2026-08-15 | Kilo | `Reference` | Ánh xạ 49 nhóm / 226 packages DeepSeek Harness sang Python CLI và 8 bài học postmortem. |
| [`upgrade-summary.md`](upgrade-summary.md) | Lịch sử nâng cấp | 2026-08-14 | Claude & OpenCode | `Historical Archive` | Tổng kết đợt đại tu hệ thống v3 (12 commits). **Đã gộp 2026-10-16** vào [`archive-harness-upgrade-review-and-audit-reports-2026.md`](archive-harness-upgrade-review-and-audit-reports-2026.md) ở file này nay là con trỏ. |
| [`evaluation-report.md`](evaluation-report.md) | Lịch sử nâng cấp | 2026-08-15 | Kilo | `Historical Archive` | Báo cáo đánh giá độc lập về 12 commit nâng cấp từ DeepSeek Harness. |
| [`audit-2026-09-11.md`](audit-2026-09-11.md) | Kiểm định & Sức khỏe | 2026-09-11 | OpenCode CLI | `Historical Archive` | Rà soát và chuẩn hoá tính nhất quán giữa cấu hình harness, docs và test. |
| `codex-antigravity-cross-review-report.md` (removed 2026-11-23, Codex engine decommissioned) | Cross-Review | 2026-08-28 | Codex | `Historical Archive` | Báo cáo kết quả rà soát Antigravity headless worker (danh mục phát hiện F1–F11). |
| [`deepseek-harness-upgrade-acceptance.md`](deepseek-harness-upgrade-acceptance.md) | Nghiệm thu | 2026-09-27 | Kilo (DeepSeek) | `Active` | Biên bản nghiệm thu: baseline vs sau, mutation test, gate cuối. |
| [`lifecycle-matrix-verification.md`](lifecycle-matrix-verification.md) | Nghiệm thu | 2026-09-27 | Kilo (DeepSeek) | `Reference` | Ma trận lifecycle cross-engine kèm bằng chứng tĩnh (phân biệt live chưa chạy). |
| [`archive-harness-upgrade-review-and-audit-reports-2026.md`](archive-harness-upgrade-review-and-audit-reports-2026.md) | Cross-Review | 2026-10-16 | Jev (điều phối) + Gemini | `Historical Archive` | Gộp 8 báo cáo review/audit 2026 (upgrade-summary, audit-08-15, audit-09-04, 5 file cross-review) ở nội dung verbatim. |
| [`ARCHITECTURE_COMPARISON.md`](ARCHITECTURE_COMPARISON.md) | Cross-Review | 2024-11-03 | Claude Sonnet 5 | `Historical Archive` | So sánh hai hướng tiếp cận cho cùng bài toán: Integration và Plugin. |
| [`INTEGRATION_DESIGN_SPEC.md`](INTEGRATION_DESIGN_SPEC.md) | Nghiệm thu | 2026-11-03 | Claude Sonnet 5 | `Historical Archive` | Đặc tả thiết kế tích hợp DeepSeek Harness với orchestration đa engine (bản nháp chờ duyệt Phase 0). |
| [`INTEGRATION_PLAN.md`](INTEGRATION_PLAN.md) | Kế hoạch Porting | 2024-11-03 | Claude Sonnet 5 | `Historical Archive` | Kế hoạch tích hợp đa engine, phân kỳ Phase 0-3. |
| [`PLUGINS_GUIDE.md`](PLUGINS_GUIDE.md) | Kế hoạch Porting | — | — | `Reference` | Danh mục package lõi của monorepo DeepSeek Harness. |
| [`PLUGIN_LIMITATIONS.md`](PLUGIN_LIMITATIONS.md) | Kế hoạch Porting | — | — | `Reference` | Giới hạn và khả năng của Cordis Plugin System trong DeepSeek Harness. |
| [`requirements/model-role-assignment.md`](requirements/model-role-assignment.md) | Yêu cầu & Thiết kế | 2026-11-29 | Orchestrator | `Active` | Yêu cầu mỗi model chỉ thuộc đúng một làn vận chuyển, gồm bốn làn (DeepSeek/OpenCode, Gemini/Antigravity, ChatGPT/Codex, Claude/Claude Code) và mục đích của từng làn. |
| [`reviews/model-roles-review-log.md`](reviews/model-roles-review-log.md) | Cross-Review | 2026-11-30 | Orchestrator + Gemini/Claude/GPT | `Historical Archive` | Bản ghi một trang lâu bền cho các vòng review trên commit `6c8cc4d`, kèm lý do số đếm của nó khác 23 mà tài liệu yêu cầu nêu. |

---

## 2. Chi Tiết Các Nhóm Tài Liệu

### Nhóm 1: Tiêu Chuẩn Kỹ Thuật & Kiến Trúc Cốt Lõi (`Active`)
Nhóm tài liệu quy định phong cách lập trình, thiết kế mô-đun và bảng kiểm an toàn cho codebase:
- [`defensive-patterns.md`](defensive-patterns.md): Đúc kết các bài học phòng vệ xương máu từ sự cố thực tế. Cần đọc kỹ khi viết code liên quan đến quản lý tiến trình con (subprocess), lifecycle, mutex/lock, IO bất đồng bộ hoặc teardown.
- [`capability-seams.md`](capability-seams.md): Kiến trúc Service Definition / Provider / Consumer, giúp tách biệt các năng lực của agent và cho phép mocking/testing cô lập.
- [`code-review-checklist.md`](code-review-checklist.md): Danh mục kiểm tra chi tiết theo các khía cạnh: Security, Error Handling, Concurrency, Shell Scripting trên môi trường Windows/POSIX.
- [`how-harness-works.md`](how-harness-works.md): Trang tổng quan một trang về cách harness vận hành — vai trò, file sinh tự động, ranh giới, fence worker, chuỗi gate và state bền vững. Đọc trước khi tra sâu vào `SPEC.md`.

### Nhóm 2: Khai Thác & Chuyển Giao DeepSeek Harness (`Reference`)
Tài liệu định hướng việc tiếp nhận và chuyển ngữ hệ thống harness từ nguồn DeepSeek (Node.js/npm) sang Python:
- [`dsh-port-plan.md`](dsh-port-plan.md): Xác định chiến lược porting theo 3 tầng (Scope A chốt thực hiện, Scope B/C chặn vì khác biệt môi trường runtime).
- [`dsh-port-map.md`](dsh-port-map.md): Bản đồ phân loại 49 nhóm gói thư viện (226 npm packages) kèm 8 bài học postmortem đắt giá về kiểm thử, snapshot refresh và phân loại lỗi.
- [`PLUGINS_GUIDE.md`](PLUGINS_GUIDE.md): Danh mục package lõi của monorepo DeepSeek Harness kèm mô tả từng nhóm.
- [`PLUGIN_LIMITATIONS.md`](PLUGIN_LIMITATIONS.md): Cordis Plugin System — phần nào port được sang Python, phần nào đặc thù TypeScript nên bỏ qua.

### Nhóm 3: Benchmark & Cấu Hình Môi Trường (`Reference`)
- [`antigravity-telemetry-hook.md`](antigravity-telemetry-hook.md): Xử lý xung đột lỗi quoting khi Antigravity IDE chạy các lệnh headless với hook telemetry.

### Nhóm 4: Báo Cáo Nghiệm Thu & Nâng Cấp Hệ Thống (`Historical Archive`)
- [`upgrade-summary.md`](upgrade-summary.md): Dấu mốc đại tu ngày 2026-08-14 với 12 commits hoàn thành mục tiêu tái cấu trúc.
- [`evaluation-report.md`](evaluation-report.md): Báo cáo phản biện độc lập của Kilo đánh giá chất lượng 12 commit nói trên.
- [`INTEGRATION_DESIGN_SPEC.md`](INTEGRATION_DESIGN_SPEC.md): Đặc tả thiết kế tích hợp DeepSeek Harness với orchestration đa engine (bản nháp Phase 0, 2026-11-03).
- [`INTEGRATION_PLAN.md`](INTEGRATION_PLAN.md): Kế hoạch tích hợp đa engine, phân kỳ Phase 0-3.
- [`ARCHITECTURE_COMPARISON.md`](ARCHITECTURE_COMPARISON.md): So sánh hướng Integration và hướng Plugin cho cùng bài toán.

### Nhóm 5: Chuỗi Nhật Ký Kiểm Định Sức Khỏe Dự Án (Audit Trail)
Theo dõi tiến trình củng cố chất lượng và dọn dẹp drift cấu hình:
1. [`audit-2026-09-11.md`](audit-2026-09-11.md): Khắc phục 10 lỗi không nhất quán về config harness, documentation và mock scripts.
Các bản audit 2026-08/09 còn lại đã được gộp vào `archive-harness-upgrade-review-and-audit-reports-2026.md` hoặc rút khỏi cây tài liệu ở Phase 3 (xem lịch sử git, tag `archive/historical-docs-pre-phase3`).

### Nhóm 6: Cross-Review Đa AI Engine (Multi-Engine Assurance)
Các báo cáo cross-review lịch sử 2026-08/09 đã được rút khỏi cây tài liệu ở Phase 3; xem lịch sử git (tag `archive/historical-docs-pre-phase3`) và bản gộp tại [`archive-harness-upgrade-review-and-audit-reports-2026.md`](archive-harness-upgrade-review-and-audit-reports-2026.md).

### Nhóm 7: Yêu Cầu & Nhật Ký Review Model
Nhóm tài liệu chốt yêu cầu phân vai model theo làn vận chuyển và lưu vết các vòng review đa engine:
- [`requirements/model-role-assignment.md`](requirements/model-role-assignment.md): Yêu cầu chuẩn (R1-R10) buộc mỗi model đi đúng một làn, kèm số đo 2026-11-29 cho biết `opencode-go` từ chối những id nào.
- [`reviews/model-roles-review-log.md`](reviews/model-roles-review-log.md): Nhật ký một trang cho các vòng review trên commit `6c8cc4d`, các defect nghiêm trọng nhất và lý do số đếm không khớp con số 23 trong tài liệu yêu cầu.

---

## 3. Hướng Dẫn Tra Cứu Nhanh Cho AI & Kỹ Sư

```
   ┌──────────────────────────────────────────────────────────────┐
   │                    BẠN CẦN LÀM GÌ?                           │
   └──────────────────────────────┬───────────────────────────────┘
                                  │
         ┌────────────────────────┼────────────────────────┐
         ▼                        ▼                        ▼
  [Viết / Sửa Code]        [Nghiên Cứu / Mở Rộng]   [Review / Debug Lỗi]
         │                        │                        │
         ├─ defensive-patterns.md ├─ dsh-port-plan.md      ├─ code-review-checklist.md
         └─ capability-seams.md   ├─ dsh-port-map.md       ├─ chuỗi audit (2026-08/09)
                                  └─ archive-harness         └─ cross-review archive
```

1. **Khi bắt đầu viết code hoặc sửa đổi logic:**
   - Đọc trước [`defensive-patterns.md`](defensive-patterns.md) để tránh các bẫy lỗi về concurrency/subprocess.
   - Tuân thủ ranh giới dịch vụ trong [`capability-seams.md`](capability-seams.md).
2. **Khi chuẩn bị mở PR hoặc review:**
   - Dùng checklist tại [`code-review-checklist.md`](code-review-checklist.md) để tự đánh giá.
3. **Khi cần tìm hiểu quyết định kiến trúc trong quá khứ:**
   - Tra cứu [`dsh-port-map.md`](dsh-port-map.md) và các báo cáo audit tương ứng.
