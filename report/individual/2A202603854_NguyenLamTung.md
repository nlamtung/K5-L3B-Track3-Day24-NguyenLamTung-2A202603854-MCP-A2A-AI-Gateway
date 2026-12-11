# Báo cáo Day 24 · Track 3 · Nguyễn Lâm Tùng · 2A202603854

Fork: https://github.com/nlamtung/K5-L3B-Track3-Day24-NguyenLamTung-2A202603854-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `a4eac2c` (commit trước lần chạy `fault=0` đầu tiên trong `results/runs.csv`).

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503 (`p = 0`), mọi lời gọi MCP đều thành công ngay lần đầu tiên (`attempt 1`), nên không phát sinh retry và không có case fallback (`server_calls = requests ≈ 527`). |
| `fault=0.05` | `~28` (khoảng 22–34) | `0` (tối đa 1) | Với `RetryPolicy(max_attempts=3)` (tối đa 2 lần retry) và ~527 lời gọi độc lập ở xác suất lỗi `p = 0,05`: kỳ vọng số lần retry là `527 × (0,05 + 0,05²) ≈ 27,7`. Xác suất một lời gọi thất bại cả 3 lần chỉ là `0,05³ = 0,000125`, nên kỳ vọng số case fallback là `527 × 0,000125 ≈ 0,07` (gần như chắc chắn bằng 0). |
| `fault=0.2` | `~125` (khoảng 110–140) | `~4` (khoảng 2–6) | Ở `p = 0,2`, xác suất hỏng cả 3 lần thử tăng gấp 64 lần lên `0,2³ = 0,008`. Trên ~527 lời gọi, kỳ vọng có `527 × 0,008 ≈ 4,2` lần cạn retry gây `GatewayError(transient)` và CLI chuyển case sang fallback `insufficient_evidence`. Kỳ vọng số lần retry là `527 × (0,2 + 0,2²) ≈ 126` (thực tế thấp hơn nhẹ nếu case dừng sớm khi fallback). |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- Ở `fault=0`: dự đoán `retries=0`, `fallback_cases=0` khớp tuyệt đối với thực đo (`retries=0`, `fallback_cases=0`, `requests=527`, `server_calls=527`).
- Ở `fault=0.05`: dự đoán `retries ≈ 28`, `fallback_cases=0` rất sát thực đo (`retries=29`, `fallback_cases=0`; lệch +1 retry hoàn toàn nằm trong dao động ngẫu nhiên nhị thức quanh kỳ vọng 27,7).
- Ở `fault=0.2`: dự đoán `retries ≈ 125`, `fallback_cases ≈ 4` rất sát thực đo (`retries=128`, `fallback_cases=4`, `failures=4`). Một điểm tinh tế quan sát được là `requests` ở `fault=0.2` giảm từ `527` (ở `fault=0` và `fault=0.05`) xuống còn `514` (giảm 13 lời gọi logic), vì 4 case fallback (`L3A_MOCK_006`, `L3A_MOCK_012`, `L3A_MOCK_029`, `L3A_MOCK_068`) gặp `GatewayError` ngay ở bước `get_order_items` / specialist đầu và dừng sớm, không phát tiếp các lời gọi `get_payments` / `get_refunds` / `get_shipment` / `get_policy` phía sau. Dù `requests` giảm 13, `retries=128` vẫn cao hơn nhẹ so với kỳ vọng `514 × (0,2 + 0,04) = 123,4` (+4,6 retry) do phương sai của phân phối ngẫu nhiên tiêm lỗi độc lập trên từng lần gọi.

## 1. Thí nghiệm độ bền

Số liệu trích nguyên văn từ `results/runs.csv` (cùng một phiên bản mã nguồn `workflow_sha = 7aee7d725217`, 100 case mỗi lần chạy):

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `7aee7d725217` | `527` | `527` | `0` | `0` | `0` |
| `fault=0.05` | `7aee7d725217` | `527` | `556` | `29` | `0` | `0` |
| `fault=0.2` | `7aee7d725217` | `514` | `642` | `128` | `4` | `4` |

*(Ghi chú: lần chạy cuối cùng nộp bài là `note=final` ở `fault=0`, `workflow_sha=7aee7d725217`, cho `requests=527`, `server_calls=527`, `retries=0`, `failures=0`, `fallback_cases=0`.)*

Giải thích bằng số (nêu rõ metric và điều kiện):

- **Retry che được lỗi tới mức `fault` nào?** Với `RetryPolicy(max_attempts=3)`, ở điều kiện `fault=0.05`, hệ thống thực hiện `29` lần retry nhưng che kín toàn bộ lỗi tạm thời (`failures=0`, `fallback_cases=0` trên 100 case, giảm 0 case so với mốc chuẩn `fault=0`). Khi tăng lên điều kiện `fault=0.2`, tỷ lệ lỗi vượt ngưỡng che phủ của 3 lần thử (`0,2³ = 0,8%` mỗi lời gọi), làm xuất hiện `failures=4` (`transient`) và `fallback_cases=4` trên 100 case (tăng từ `0` ở `fault=0.05` lên `4` ở `fault=0.2`), trong khi vẫn che được `128 - 4 × 2 = 120` lần lỗi tạm thời khác mà không hỏng case.
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** `requests` đếm số lời gọi logic từ các agent, còn `server_calls` đếm tổng số lần gửi thực tế tới MCP server (bao gồm lần thử đầu và mọi lần thử lại). Vì trong một case không có lời gọi trùng nhau (`cache_hits=0`, `inflight_joins=0`), ta có đẳng thức chính xác `server_calls - requests = retries`:
  - ở `fault=0`: `server_calls = 527`, `requests = 527`, chênh lệch `0` (`retries = 0`);
  - ở `fault=0.05`: `server_calls = 556`, `requests = 527`, lớn hơn đúng `29` lời gọi (`+5,50%`, đúng bằng `retries = 29`);
  - ở `fault=0.2`: `server_calls = 642`, `requests = 514`, lớn hơn đúng `128` lời gọi (`+24,90%`, đúng bằng `retries = 128`).
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?** Ở điều kiện `fault=0.2`, 4 case bị fallback là `L3A_MOCK_006`, `L3A_MOCK_012`, `L3A_MOCK_029` và `L3A_MOCK_068` (ví dụ `L3A_MOCK_006` và `L3A_MOCK_012` đều gặp `503 service unavailable, try again` 3 lần liên tiếp ở `get_order_items`). Khi `GatewayError(transient)` nổ ra, `cli.py` giữ cho 96 case còn lại tiếp tục chạy thay vì crash toàn bộ pipeline, nhưng 4 case fallback bị ép về `primary_issue="insufficient_evidence"`, `case_status="needs_investigation"`, `confidence=0.2`, `recommended_refund_brl=0.0`, `evidence_refs=[]`. Kết quả là dù không bịa dữ liệu, cả 4 case này đều mất kết luận nghiệp vụ đúng (ví dụ `L3A_MOCK_006` vốn là `valid_split_payment` ở `fault=0`) và có thể nhận 0 điểm chấm nghiệp vụ nếu không chạy lại lần cuối ở `fault=0`.

## 2. Naive so với resilient (`day24 simulate`)

Bảng kết quả chạy `day24 simulate` (11 kịch bản giả lập offline):

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -             
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -             
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -             
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Phân tích cơ chế sửa lỗi trong `src/student_agent/resilience.py`:

- **Kịch bản `server_503_twice` (naive CRASH ở call 1 → resilient OK sau 4 calls, 2 retries)**: Đường naive gọi thẳng gateway không xử lý ngoại lệ nên crash ngay ở lần gọi `get_order` đầu tiên khi nhận `"503 service unavailable"`. Trong `resilience.py`, hàm `classify()` khớp chuỗi `"503"` / `"unavailable"` trong `TRANSIENT_MARKERS` thành `ErrorKind.TRANSIENT`, sau đó `ResilientGateway._call_with_retry()` thực hiện tối đa `max_attempts=3` lần thử với exponential backoff + jitter (`RetryPolicy.delay()`), giúp lần thử thứ 3 thành công và case hoàn tất `OK`.
- **Kịch bản `duplicate_calls` (naive 5 server calls → resilient 2 server calls, `dedup=3`)**: 3 agent cùng gọi `get_order` song song rồi gọi lại tuần tự. `ResilientGateway.call()` tính `idempotency_key(case_id, tool_name, arguments)` bằng SHA-256: 2 lời gọi song song dùng chung 1 `asyncio.Future` đang chạy trong `self._inflight` (`inflight_joins=2`), và lời gọi tuần tự sau đó đọc lại từ `self._results` (`cache_hits=1`), giảm số lời gọi thực tới server từ `5` xuống `2` (giảm 60% ở kịch bản này).

## 3. Phân tích 3 case

*(Toàn bộ `evidence_ref` và số liệu dưới đây lấy từ lần chạy cuối `note=final` ở điều kiện `fault=0`.)*

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`

- **Lời khách**: *"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"*
- **Luồng agent & tool**: `coordinator` giao `LOOKUP_ORDER` cho `order-agent`. `order-agent` gọi `get_order(case_id="L3A_MOCK_007", order_id="17730abfa8d9d28e57620c6e99043790")` và nhận `data.found = false` kèm cảnh báo `"entity not found in source system"`, với `evidence_ref = ev_MOCK_xv8ipqbkM7lU4YdFEKEmxSBlpiiQdQ5K`. `order-agent` bàn giao `ORDER_NOT_FOUND` và dừng sớm (không gọi thêm payment/shipment/refund).
- **Kết luận & confidence**: `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `confidence = 0.25`, `recommended_refund_brl = 0.0`, `responsible_parties = [{"party_type": "unknown", "party_id": null}]`, `resolution_actions = ["REQUEST_ORDER_VERIFICATION"]`, trích dẫn chính `ev_MOCK_xv8ipqbkM7lU4YdFEKEmxSBlpiiQdQ5K` làm bằng chứng của sự vắng mặt. Khác với `unsupported_claim` (có đầy đủ dữ liệu đơn hàng và dữ liệu phủ nhận lời khách), ở đây hệ thống không có bản ghi đơn hàng để xác minh hay bác bỏ lời khai nên bắt buộc hạ cấp về `insufficient_evidence` với confidence thấp.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`

- **Lời khách**: *"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."*
- **Luồng agent, tool & `evidence_ref`**:
  - `order-agent`: `get_order` (`ev_MOCK_GLG5cqhs5EhGioZrS-9eBFIKDqadgBa7`), `get_order_items` (`ev_MOCK_DQ9kzmIBuD8_6qTm9W1DixpiY2HKbDWw`).
  - `payment-agent`: `get_payments` (`ev_MOCK_yWaaY2LPHikpIV12-lp6u25iYikPPcDA`) → `PAYMENT_NORMAL`.
  - `refund-agent`: `get_refunds` (`ev_MOCK_pZDKs8d393ALG7e1atuyM2_L97ZL831O`) → `NO_REFUNDS_FOUND`.
  - `shipment-agent`: `get_shipment` (`ev_MOCK_NeMlcyQkzTiumvGJVMxtNuwxpb0X23BE`, `shipment_id = shp_e7b02ba14ca27a5b`, `carrier_id = carrier_loggi`). Phát hiện `order.order_delivered_customer_date` khác `shipment.delivered_at` → ghi nhận `data_conflicts` cho trường `delivered_at` giữa `["order", "shipment"]`.
  - `policy-agent`: gọi `get_policy(topic="data_sources")` (`ev_MOCK_xBFuTfgunr5dS7vXOsD6kfq6c6XSqKai`) xác nhận nguồn `shipment` có quyền ưu tiên (`selected_source = "shipment"`, `resolution_code = "POLICY_SHIPMENT_AUTHORITATIVE"`), và gọi `get_policy(topic="late_delivery")` (`ev_MOCK_mHJnaRWKIFcCq10UJ8jA3YmXBRK3rJg1`).
- **Kết luận & confidence**: Theo nguồn `shipment`, đơn giao sau ngày lịch `order_estimated_delivery_date`, trong khi seller đã bàn giao cho `carrier_loggi` đúng trước mốc `shipping_limit_date`. Do đó kết luận `primary_issue = "late_delivery_logistics"`, `case_status = "action_required"`, hoàn toàn bộ phí ship `recommended_refund_brl = 14.1` BRL (dòng `LATE_DELIVERY_FREIGHT_REFUND` cho `order_id`), bên chịu trách nhiệm `logistics_provider` (`carrier_loggi`), `confidence = 0.90` (hạ từ `0.95` xuống `0.90` do tồn tại xung đột nguồn dữ liệu).

### 3.3 Một case ban đầu làm sai ở vòng phát triển đầu: `L3A_MOCK_004`

- **Lời khách**: *"My order cdcdab9c657011a188471120c6c6accf was canceled and I still haven't received my refund."*
- **Vì sao từng làm sai**: Ở vòng Checkpoint 3 (khi mới có `order-agent` và `payment-agent`, chưa có `refund-agent`), hệ thống chỉ thấy `order_status = "canceled"` và khoản thu `payment_value = 276.48` BRL (`pay_9264a0ec3b42d1a6`) nên kết luận nhầm là `canceled_order_paid` và đề xuất hoàn mới `276.48` BRL — điều này sẽ dẫn tới hoàn tiền trùng nếu đã có lệnh hoàn đang xử lý.
- **Cách sửa & kết quả ở phiên bản cuối**: Bổ sung `refund-agent` chạy song song ngay cả với đơn `canceled`/`unavailable` và ưu tiên kiểm tra kết quả `get_refunds` trước nhánh `canceled_order_paid`. Ở `L3A_MOCK_004`:
  - `order-agent`: `get_order` (`ev_MOCK_HMYgDN537IzR65x1eKEf4tE47F5CHEaS`), `get_order_items` (`ev_MOCK_QYHRYyfkWcSaPpMs-Ql-DfD1V6bsAXAo`).
  - `payment-agent`: `get_payments` (`ev_MOCK_8BUPEkwNQvEjyf8iLO6k1R3mVQ5iyIXw`).
  - `refund-agent`: `get_refunds` (`ev_MOCK_4tPW_5CwlcSgjfqAzt-mTNNMTBqhkONA`) trả về bản ghi hoàn tiền `rf_ae86a1be1a1e77d0` (`amount = 276.48`, `status = "pending"`, `expected_by = 2017-10-02 20:50:12`).
  - `policy-agent`: `get_policy(topic="refund_sla")` (`ev_MOCK_1_R8yB8u9sxTr3XGtsHQzcGKRaUt2ePG`) quy định hạn xử lý 15 ngày, không tạo lệnh hoàn mới khi đang trong hạn SLA.
  - Kết luận cuối: `primary_issue = "refund_pending"`, `case_status = "no_action"`, `recommended_refund_brl = 0.0`, `resolution_actions = ["INFORM_CUSTOMER_REFUND_EXPECTED_DATE"]`, `confidence = 0.94`, `verifier` báo `PASS`.

## 4. Giới hạn

Bài tập này là một hệ **mô phỏng**. Mỗi thành phần mô phỏng tạo ra một giới hạn cụ thể cho khả năng khái quát hóa kết luận:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist (2016–2018), có tình huống được tiêm thêm (refund, trừ tiền trùng, thu thừa, xung đột nguồn) | Luật nghiệp vụ khớp tốt với 11 mẫu tình huống có cấu trúc gọn và phân phối đều (9–10 case/nhóm), nhưng chưa đối mặt với các trường hợp giao thoa phức tạp ngoài thực tế như hoàn tiền một phần (partial refund), tranh chấp chargeback ngân hàng, hay đơn nhiều kiện hàng giao tách đợt. |
| Lời khiếu nại sinh từ mẫu câu tiếng Anh chuẩn | Bộ phân loại bằng từ khóa (`_classify_complaint`) hoạt động chính xác mà không cần LLM; nếu triển khai với tin nhắn khách hàng thật (đa ngôn ngữ, sai chính tả, mỉa mai hoặc khiếu nại nhiều vấn đề trong một đoạn), bộ luật từ khóa sẽ dễ phân loại sai ý định ban đầu nếu không có tầng NLU/LLM dự phòng. |
| Gateway chạy local (`day24 mock-server`), lỗi tiêm ngẫu nhiên độc lập theo `--fault-rate` | Mô hình lỗi độc lập Bernoulli giúp kiểm chứng `ResilientGateway` (`retries=29` ở `fault=0.05`, `retries=128` và `fallback_cases=4` ở `fault=0.2`), nhưng không phản ánh lỗi có tương quan thời gian (correlated outage, cascading timeout, nghẽn mạng kéo dài), nơi retry 3 lần trong vài giây sẽ thất bại hàng loạt hơn nhiều so với ước lượng `p³`. |
| Chấm bằng scorer tự động so với đáp án có sẵn | Điểm cao phản ánh sự nhất quán với bộ luật và schema trong bài (`l3a-output-v2`), chưa đánh giá được trải nghiệm chăm sóc khách hàng thực tế, tính hợp lý của câu trả lời giao tiếp với khách, hay chi phí vận hành của việc xử lý thủ công các case hạ cấp `needs_investigation`. |

## 5. Ghi nhận hỗ trợ

- **Tài liệu đã đọc**: `README.md`, `CHECKPOINTS.md`, `RULES.md`, `RUBRIC.md`, `SUBMISSION.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, các JSON Schema trong `contracts/schemas/`, và mã hạ tầng có sẵn trong `src/student_agent/`.
- **Công cụ AI đã sử dụng**: Sử dụng trợ lý lập trình AI (Antigravity / Gemini) để hỗ trợ thiết kế cấu trúc multi-agent trong `src/student_agent/workflow.py`, kiểm tra lỗi lint (`ruff`), chạy và đối chiếu thí nghiệm độ bền, và rà soát trình bày cho `ARCHITECTURE.md` cùng báo cáo này. Mọi dòng code trong `workflow.py` và mọi số đo trong báo cáo đã được kiểm tra và xác minh trực tiếp từ kết quả chạy thực tế trên máy.
- **Trao đổi**: Làm bài cá nhân độc lập, không sao chép code, số đo hay báo cáo từ người khác.

## 6. Bonus (nếu làm)

Không thực hiện phần bonus (MCP Apps / AG-UI) trong đợt nộp này.
