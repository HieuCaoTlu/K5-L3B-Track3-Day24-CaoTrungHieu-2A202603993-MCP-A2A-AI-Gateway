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
