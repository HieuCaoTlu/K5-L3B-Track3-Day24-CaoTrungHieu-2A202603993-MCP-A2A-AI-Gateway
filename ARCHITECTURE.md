# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py`: coordinator + 5 specialist agent + verifier, chạy hoàn
toàn bằng luật xác định (không dùng LLM).

## 1. System overview

```text
inputs/<case_id>.json
        │
        ▼
Coordinator ── classify_claim(lời khách): delivery | payment | other
        │
        ├─► order-agent     get_order ─── found=false ─────────────► insufficient_evidence
        │                   get_order_items
        │
        ├─ status canceled/unavailable ─► payment-agent (get_payments) + refund-agent (get_refunds)
        ├─ claim = payment ─────────────► payment-agent (get_payments)
        ├─ claim = delivery ────────────► shipment-agent (get_shipment) ─ lệch nguồn ─► policy-agent (data_sources)
        │
        ▼
policy-agent (get_policy theo topic) ─► Verdict ─► Verifier ─► output + trace
```

Mọi lời gọi MCP đi qua `ResilientGateway` (idempotency, retry, timeout). Lời khách chỉ dùng để chọn
specialist; trạng thái đơn lấy từ evidence được xét trước lời khách (đơn canceled/unavailable luôn đi
nhánh payment + refund). Kết luận và số tiền chỉ tính từ evidence.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Tool được gọi | Output/handoff |
| --- | --- | --- | --- | --- |
| Coordinator | case | phân loại lời khách, giao việc, chọn nhánh | không | `task_assigned` |
| order-agent | order_id | đơn có tồn tại không, trạng thái, item, seller, giá + phí ship | `get_order`, `get_order_items` | `LOOKUP_ORDER_DONE`, `LOOKUP_ITEMS_DONE` |
| payment-agent | order_id | các lần capture, trùng, thu thừa | `get_payments` | `CHECK_CAPTURES_DONE` |
| refund-agent | order_id | refund pending/failed, hạn xử lý | `get_refunds` | `CHECK_REFUNDS_DONE` |
| shipment-agent | order_id | ngày giao, ngày bàn giao hãng | `get_shipment` | `CHECK_DELIVERY_DONE` |
| policy-agent | topic | lấy chính sách của loại vấn đề và nguồn được tin | `get_policy` | `APPLY_POLICY_DONE`, `policy_decided` |
| Verifier | output nháp + evidence của case | kiểm invariant ở mục 6 | không | `verification_completed` |

Quyền gọi tool khai báo trong `TOOL_OWNER`; `Investigation.delegate` raise `ValueError` nếu một agent
gọi tool không thuộc mình. `get_seller`, `get_customer`, `get_product` không được dùng vì không luật
nào cần.

## 3. Giao tiếp giữa các agent

- Message envelope: coordinator giao `(agent, task_code, {tool: arguments})`; agent trả evidence
  envelope vào `Investigation.evidence` (khoá `tool` hoặc `get_policy:<topic>`).
- Correlation: mỗi case một đối tượng `Investigation`, mọi event và lời gọi mang `case_id`.
- Handoff: chỉ sau khi mọi tool của task đã trả evidence; lỗi tool làm cả case chuyển sang fallback.
- Điều kiện nhánh: `found=false` thì dừng sau order-agent; trạng thái canceled/unavailable gọi
  payment + refund; ngược lại theo loại lời khai; lời khai không nhận ra thì
  `insufficient_evidence`.
- Timeout: `call_timeout` 60 giây mỗi lời gọi.
- Tránh vòng lặp: luồng là đồ thị không chu trình, không agent nào giao lại việc, mỗi tool gọi tối đa
  một lần cho một bộ tham số.

## 4. Evidence lifecycle

1. `EvidenceGateway.call` validate response theo `mcp-evidence-response-v1`.
2. `delegate` lưu envelope và emit ngay `tool_result_consumed` kèm `evidence_ref`.
3. `Verdict.cites` liệt kê đúng các evidence hỗ trợ kết luận (cộng policy, và policy `data_sources`
   khi có xung đột). `get_refunds` rỗng được đọc nhưng không trích trong kết luận
   `canceled_order_paid` / `unavailable_order_paid`.
4. `Investigation` bị bỏ khi xong case và CLI gọi `forget_case`, nên evidence không dùng chéo case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, backoff 0,5 s × 2ⁿ ± 25 %, `call_timeout` 60 s | Hết retry: `GatewayError(transient)`, CLI ghi `insufficient_evidence` | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found (lỗi tool) | Không, cache âm theo idempotency key | Fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Entity không tồn tại (`found=false`) | Không phải lỗi | `insufficient_evidence`, trích chính ref đó | `PASS` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| Ngoài scope của case / sai tham số | Không | Fallback | `FALLBACK_TOOL_INVALID_REQUEST` |
| LLM | Không áp dụng: workflow không gọi LLM | | |
| Source conflict (`order` khác `shipment`) | Không | Hỏi `get_policy(data_sources)`, tin `shipment`, ghi `data_conflicts`, confidence 0,9 | `RESOLVE_SOURCE_CONFLICT_DONE` |
| Invalid specialist result (thiếu item, payment, ngày giao) | Không | `insufficient_evidence`, confidence 0,4 | `PASS` |
| Output nháp vi phạm invariant | Không | Verifier thay bằng output fallback | tên invariant bị vi phạm |

Chuỗi lỗi quan sát được khi chạy `--fault-rate 0.2`: `503 service unavailable, try again`, đã khớp
`TRANSIENT_MARKERS` nên `resilience.py` được giữ nguyên.

`workflow.py` dùng `gateway.call` (không dùng `try_call`) để case thiếu nguồn được CLI đếm vào
`fallback_cases`.

## 6. Verification invariants

| Mã | Kiểm tra |
| --- | --- |
| `REFUND_SUM` | tổng `refund_lines` bằng `recommended_refund_brl` |
| `STATUS_REFUND` | `action_required` khi và chỉ khi tiền hoàn > 0 |
| `FOREIGN_REF` | có ít nhất một ref và mọi ref là của case này |
| `ENTITY_SCOPE` | `order_ids` nằm trong `referenced_order_ids` |
| `REFUND_ABOVE_CAPTURED` | tiền hoàn không vượt tổng capture (khi đã đọc payment) |
| `INSUFFICIENT_OVERCONFIDENT` | `insufficient_evidence` không có tiền hoàn, confidence ≤ 0,5 |

Schema output và trace được CLI kiểm thêm sau khi `solve_case` trả về. Confidence cố định theo mức
chắc chắn: 0,95 (luật khớp trực tiếp), 0,9 (có xung đột nguồn), 0,6 (refund pending quá hạn), 0,4
(`insufficient_evidence`).

## 7. Reproducibility

- Model: không có. Không cần GPU hay API LLM.
- Dependency: khoảng phiên bản trong `pyproject.toml`; chạy trên Python 3.12, Windows 11.
- Concurrency: 100 case chạy tuần tự.
- Seed: workflow không dùng ngẫu nhiên; lỗi tiêm của mock server và jitter của backoff không cố định
  seed, nên số `retries` thay đổi giữa các lần chạy.
- Lệnh:

```sh
day24 mock-server                 # terminal riêng
day24 run --note "final"
day24 package
day24 verify --mssv 2A202603993
```
