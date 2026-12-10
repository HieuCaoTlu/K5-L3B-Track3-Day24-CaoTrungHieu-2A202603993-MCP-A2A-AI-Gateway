# Báo cáo Day 24 · Track 3 · Cao Trung Hiếu · 2A202603993

Fork: https://github.com/HieuCaoTlu/K5-L3B-Track3-Day24-CaoTrungHieu-2A202603993-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Cơ sở dự đoán: lần chạy `--note dev` ở `fault=0` có `requests` = 416, `server_calls` = 416.
`RetryPolicy` mặc định cho `max_attempts` = 3. Giả sử lỗi tiêm độc lập theo từng lời gọi với xác suất p:
kỳ vọng `retries` ≈ 416 × (p + p²), số lời gọi hỏng cả 3 lần ≈ 416 × p³.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | không có lỗi tiêm, server chạy local |
| `fault=0.05` | khoảng 22 | 0 | 416 × 0,0525 ≈ 22; 416 × 0,05³ ≈ 0,05 case |
| `fault=0.2` | khoảng 100 | khoảng 3 | 416 × 0,24 ≈ 100; 416 × 0,2³ ≈ 3,3 lời gọi hỏng hẳn, mỗi lời làm 1 case fallback |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: đúng (`retries` 0, `fallback_cases` 0).
- `fault=0.05`: `retries` đo được 27, dự đoán 22; `fallback_cases` 0, đúng. Lỗi tiêm ngẫu nhiên không
  cố định seed nên số lời gọi lỗi dao động quanh kỳ vọng (độ lệch chuẩn khoảng 5).
- `fault=0.2`: `retries` đo được 96, dự đoán khoảng 100; `fallback_cases` 4, dự đoán khoảng 3. Một phần
  chênh của `retries` do `requests` giảm còn 411: case fallback dừng sớm nên không gọi các tool còn lại.
  Chênh 1 case fallback nằm trong dao động ngẫu nhiên của biến cố hiếm (kỳ vọng 3,3).

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv`.

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | 5581b09ff6d6 | 416 | 416 | 0 | 0 | 0 |
| `fault=0.05` | 5581b09ff6d6 | 416 | 443 | 27 | 0 | 0 |
| `fault=0.2` | 5581b09ff6d6 | 411 | 507 | 96 | 4 | 4 |

Giải thích bằng số:

- Retry che hết lỗi ở `fault=0.05`: `fallback_cases` = 0 với `retries` = 27. Ở `fault=0.2` bắt đầu có
  fallback: `fallback_cases` = 4 trên 100 case, vì 4 lời gọi hỏng cả 3 lần liên tiếp (xác suất mỗi lời
  0,2³ = 0,008). Ba điều kiện đã đo không cho biết ngưỡng chính xác giữa 0,05 và 0,2.
- Mỗi retry là một lời gọi thật tới server, nên ở cả ba điều kiện `server_calls` = `requests` +
  `retries`: nhiều hơn 0 ở `fault=0`, 27 ở `fault=0.05` (443 so với 416), 96 ở `fault=0.2` (507 so với
  411). `cache_hits` = 0 ở cả ba vì workflow không gọi trùng một request trong cùng case.
- Ở `fault=0.2`, 4 case bị fallback là `L3A_MOCK_015`, `L3A_MOCK_087` (hỏng ở `get_order_items`) và
  `L3A_MOCK_063`, `L3A_MOCK_099` (hỏng ở `get_policy`). Cả 4 thành `insufficient_evidence`, confidence
  0,2, hoàn 0 BRL. Trong lần chạy `final` (`fault=0`) chúng lần lượt là `late_delivery_seller`,
  `valid_split_payment`, `late_delivery_seller`, `refund_failed`; riêng `L3A_MOCK_099` mất đề xuất hoàn
  lại 119,30 BRL.

Sau thí nghiệm, server được khởi động lại không lỗi và chạy `--note "final"` (`requests` 416,
`retries` 0, `fallback_cases` 0). Không có lần chạy thí nghiệm nào bị chạy lại.

## 2. Naive so với resilient (`day24 simulate`)

| Kịch bản | Naive | Số gọi | Resilient | Số gọi | `retry` | `dedup` |
|---|---|---|---|---|---|---|
| `happy_path` | OK | 4 | OK | 4 | 0 | 0 |
| `transient_timeout` | CRASH | 2 | OK | 3 | 1 | 0 |
| `server_503_twice` | CRASH | 1 | OK | 4 | 2 | 0 |
| `hung_call` | OK | 2 | OK | 3 | 1 | 0 |
| `full_outage` | CRASH | 2 | FALLBACK | 4 | 2 | 0 |
| `not_found` | CRASH | 1 | FALLBACK | 1 | 0 | 0 |
| `bad_response` | CRASH | 2 | FALLBACK | 2 | 0 | 0 |
| `duplicate_calls` | OK | 5 | OK | 2 | 0 | 3 |
| `llm_primary_down` | CRASH | 1 | OK (provider phụ) | 1 | 0 | 0 |
| `llm_bad_json` | CRASH | 1 | OK (provider phụ) | 1 | 0 | 0 |
| `llm_all_down` | CRASH | 1 | FALLBACK (luật) | 1 | 0 | 0 |

Kịch bản `server_503_twice`: naive crash ngay ở lời gọi đầu (`get_order` trả 503). `ResilientGateway`
sửa bằng `classify` (xếp "503" vào `transient`) và vòng `_call_with_retry` (tối đa 3 lần, backoff có
jitter): kết quả OK sau 4 lời gọi, 2 retry. Kịch bản `duplicate_calls`: naive gọi server 5 lần,
resilient 2 lần nhờ idempotency key `(case_id, tool, args)` và gộp lời gọi đang chạy.

## 3. Phân tích 3 case

`evidence_ref` lấy từ lần chạy `final`.

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- Lời khách: đã trả tiền cho đơn và không nhận được phản hồi.
- order-agent gọi `get_order`, nhận `found=false`, ref `ev_MOCK_P4sv8_jmwi2SdnyfO2Q_foQCHSb2VinD`.
- Coordinator dừng, không gọi thêm tool. Kết luận `insufficient_evidence`, `needs_investigation`,
  confidence 0,4, hoàn 0 BRL, hành động `ESCALATE_TO_MANUAL_REVIEW`.
- Vì sao không phải `unsupported_claim`: không có dữ liệu nào nói ngược lời khách; chỉ có bằng chứng
  rằng hệ thống không tìm thấy đơn.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`

- Lời khách: giao trễ 22 ngày, đòi bồi thường.
- order-agent: `get_order` (`ev_MOCK_fWL0U8F-ZQiEeb5Hr98T6qovsVfo4OXE`), `get_order_items`
  (`ev_MOCK_X-KFCP6nrNICWeU61HrirA79353qJ0w_`). shipment-agent: `get_shipment`
  (`ev_MOCK_fLTC3u6tiXoc-3nz80geLQEFljTqYVfG`).
- Xung đột: đơn ghi giao 2018-01-08 17:35:24, tracking của hãng ghi 2018-01-09 19:35:24.
  policy-agent gọi `get_policy(data_sources)` (`ev_MOCK_Sm2nhOxU6-nvG41upBX7OUNfqrsssxSs`): tin
  `shipment`. So ngày hẹn 2017-12-18, trễ là 22 ngày theo `shipment` (21 ngày theo `order`).
- Hãng nhận hàng không muộn hơn `shipping_limit_date`, nên theo `get_policy(late_delivery)`
  (`ev_MOCK_0_7JWH52kwyJe3GtdAQ_pe-t422N68fJ`) kết luận `late_delivery_logistics`, bên chịu trách
  nhiệm `carrier_loggi`, hoàn phí ship 14,10 BRL, confidence 0,9.

### 3.3 Một case không chắc: `L3A_MOCK_005`

- Lời khách: hàng hết nhưng vẫn bị trừ tiền.
- Evidence: `get_order` trạng thái `unavailable` (`ev_MOCK_8t3fPPtmetAb-Drnnmg23X2ZD32zpACF`),
  `get_payments` một capture 245,66 BRL (`ev_MOCK_1G5VIIrt6nsr2IWTyAT0Fmg4f4xC9VMe`),
  `get_order_items` rỗng (`ev_MOCK_Hq36XijT94MbV1MAxAV7MsVC3zWPdOaP`), `get_policy(refund)`
  (`ev_MOCK_CORlIzcCBroeWb6NZa11jqp30vOGNVef`).
- Kết luận `unavailable_order_paid`, hoàn 245,66 BRL, confidence 0,95.
- Chỗ không chắc: `responsible_parties` = `platform`. Chính sách `refund` chỉ nói số tiền hoàn,
  không nói ai chịu trách nhiệm; đơn không có item nên không xác định được seller. Đây là suy đoán của
  thiết kế, và confidence 0,95 chỉ phản ánh `primary_issue` và số tiền, không phản ánh bên chịu trách
  nhiệm. Nếu có đáp án chấm cho thấy khác, cần sửa quy tắc trong `judge_terminated_order`.

## 4. Giới hạn

Bài là **mô phỏng**.

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Dấu hiệu trừ trùng (cùng `authorization_id`, cùng số tiền) là dữ liệu sinh sạch; luật này chưa được kiểm trên giao dịch thật có capture một phần hay làm tròn |
| Lời khiếu nại sinh từ mẫu câu | `classify_claim` chỉ dùng vài regex tiếng Anh; tin nhắn tiếng Việt hoặc diễn đạt khác sẽ rơi vào `insufficient_evidence` với đơn đã giao |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi độc lập giữa các lời gọi nên 3 lần thử đủ ở `fault=0.05`; sự cố thật kéo dài thành chùm thì `fallback_cases` có thể cao hơn nhiều so với 4 case ở `fault=0.2` |
| Chấm bằng scorer so với đáp án có sẵn | Tôi không có đáp án: 0 fallback và 100/100 case `PASS` ở verifier trong lần chạy `final` chỉ chứng tỏ output nhất quán nội bộ, không chứng tỏ đúng nghiệp vụ |

## 5. Ghi nhận hỗ trợ

- AI: Claude Code (Anthropic) đã đọc tài liệu, cài môi trường, viết `workflow.py`, chạy các lệnh và thí
  nghiệm, và soạn `ARCHITECTURE.md` cùng báo cáo này, kể cả các dự đoán ở mục 0; viết code, test và
  chạy demo, chụp ảnh cho phần bonus ở mục 6.
- Tài liệu: `README.md`, `docs/GUIDE.md`, `docs/resilience.md`, `docs/mock-server.md`, `RUBRIC.md`,
  `RULES.md` của repo.
- Người đã trao đổi: không.

## 6. Bonus

Code ở `advanced/`, cách chạy trong `advanced/README.md`. `pytest advanced -q`: 7 test qua (client MCP
in-process cho MCP Apps; mock gateway qua HTTP cho AG-UI).

### 6.1 MCP Apps (`advanced/mcp_apps/`)

Demo trong `examples/basic-host` của ext-apps: duyệt 3 case (`L3A_MOCK_021`, `L3A_MOCK_007`,
`L3A_MOCK_005`) và đánh dấu 1 case (`L3A_MOCK_021`, `CHECK_RESPONSIBILITY`).

![MCP Apps: duyệt L3A_MOCK_021](images/mcp-apps-L3A_MOCK_021.png)
![MCP Apps: L3A_MOCK_007](images/mcp-apps-L3A_MOCK_007.png)
![MCP Apps: L3A_MOCK_005](images/mcp-apps-L3A_MOCK_005.png)

### 6.2 AG-UI (`advanced/agui/`)

Demo với mock server `--fault-rate 0.05`, case `L3A_MOCK_021`: chạy lại nhiều lần cho tới khi có một
lần có lời gọi bị retry; ảnh là lần đó, timeline ghi `(retry N)` và lần điều tra vẫn hoàn tất. Chat trả
lời 3 câu hỏi tiếp chỉ từ output vừa có, không dùng LLM.

![AG-UI: timeline và chat](images/agui-timeline-chat.png)
