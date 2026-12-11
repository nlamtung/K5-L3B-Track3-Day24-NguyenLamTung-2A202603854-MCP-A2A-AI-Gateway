# Báo cáo Day 24 · Track 3 · Nguyễn Lâm Tùng · 2A202603854

Fork: https://github.com/nlamtung/K5-L3B-Track3-Day24-NguyenLamTung-2A202603854-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit sau khi commit>

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503 (`p = 0`), mọi lời gọi MCP đều thành công ngay lần đầu tiên (`attempt 1`), nên không phát sinh retry và không có case fallback (`server_calls = requests ≈ 527`). |
| `fault=0.05` | `~28` (khoảng 22–34) | `0` (tối đa 1) | Với `RetryPolicy(max_attempts=3)` (tối đa 2 lần retry) và ~527 lời gọi độc lập ở xác suất lỗi `p = 0,05`: kỳ vọng số lần retry là `527 × (0,05 + 0,05²) ≈ 27,7`. Xác suất một lời gọi thất bại cả 3 lần chỉ là `0,05³ = 0,000125`, nên kỳ vọng số case fallback là `527 × 0,000125 ≈ 0,07` (gần như chắc chắn bằng 0). |
| `fault=0.2` | `~125` (khoảng 110–140) | `~4` (khoảng 2–6) | Ở `p = 0,2`, xác suất hỏng cả 3 lần thử tăng gấp 64 lần lên `0,2³ = 0,008`. Trên ~527 lời gọi, kỳ vọng có `527 × 0,008 ≈ 4,2` lần cạn retry gây `GatewayError(transient)` và CLI chuyển case sang fallback `insufficient_evidence`. Kỳ vọng số lần retry là `527 × (0,2 + 0,2²) ≈ 126` (thực tế thấp hơn nhẹ nếu case dừng sớm khi fallback). |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

Không làm phần bonus trong đợt nộp này.
