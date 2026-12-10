# Bài nâng cao (bonus)

Cả hai chỉ dùng thêm nhóm phụ thuộc `advanced`; không sửa `solve_case` hay file nộp.

```sh
python -m pip install -e ".[dev,advanced]"
pytest advanced -q          # 7 test, không cần .env hay inputs
```

## 1. MCP Apps: `mcp_apps/`

Server `case-review` chỉ đọc `outputs/` và `traces/`, ghi duy nhất `review/flags.jsonl`. Cần chạy
`day24 run` trước.

```sh
python advanced/mcp_apps/review_server.py            # http://127.0.0.1:3001/mcp
```

Mở bằng một host hỗ trợ MCP Apps, ví dụ `examples/basic-host` của
[ext-apps](https://github.com/modelcontextprotocol/ext-apps) (mặc định kết nối cổng 3001):

Các bước đã chạy khi demo (không cần `bun`):

```sh
git clone --depth 1 https://github.com/modelcontextprotocol/ext-apps
cp -r ext-apps/examples/basic-host ./basic-host      # đặt ngoài repo này
cd basic-host
npm install
npm install --no-save tsx cross-env
INPUT=index.html npx vite build
INPUT=sandbox.html npx vite build
npx tsx serve.ts                                     # http://localhost:8080
```

Chọn tool `review_case`, nhập `{"case_id": "L3A_MOCK_021"}`.

## 2. AG-UI: `agui/`

```sh
day24 mock-server --fault-rate 0.05                  # terminal 1
python advanced/agui/agui_app.py                     # terminal 2, http://127.0.0.1:8010
```

Nhập `case_id`, bấm **Điều tra**, rồi hỏi tiếp trong khung chat ("hoàn bao nhiêu?", "ai chịu trách
nhiệm?", "bằng chứng nào?"). Trace của demo ghi vào `traces/agui-trace.jsonl`.
