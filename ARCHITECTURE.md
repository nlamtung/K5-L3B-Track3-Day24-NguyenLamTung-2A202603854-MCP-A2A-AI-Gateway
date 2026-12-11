# Architecture Record · Day 24 · Track 3

Tài liệu mô tả thiết kế hệ thống multi-agent trong `src/student_agent/workflow.py` cho bài điều tra khiếu nại thương mại điện tử qua MCP Evidence Gateway. Mọi quyết định dưới đây đều ánh xạ trực tiếp tới mã nguồn và có thể kiểm chứng qua trace/output.

## 1. System overview

Luồng xử lý từng case đi từ file khiếu nại đầu vào `inputs/<case_id>.json` qua `Coordinator`, các specialist agent chuyên biệt theo miền dữ liệu, đến `Verifier` kiểm tra bất biến rồi ghi ra `outputs/<case_id>.json` và `traces/trace.jsonl`.

```mermaid
flowchart TB
    IN[/"inputs/<case_id>.json"/] --> COORD["Coordinator (solve_case)<br/>phân loại sơ bộ, điều phối, tổng hợp"]
    COORD -- "task_assigned" --> ORD["order-agent<br/>get_order, get_order_items"]
    ORD -- "handoff (ORDER_NOT_FOUND)" --> VER["verifier<br/>kiểm 7 bất biến, không gọi MCP"]
    ORD -- "handoff (ORDER_AND_ITEMS_FOUND)" --> COORD

    COORD -- "task_assigned (song song asyncio.gather)" --> PAY["payment-agent<br/>get_payments"]
    COORD -- "task_assigned (song song asyncio.gather)" --> REF["refund-agent<br/>get_refunds"]
    COORD -- "task_assigned (song song nếu cần)" --> SHIP["shipment-agent<br/>get_shipment"]

    PAY & REF & SHIP -- "handoff + evidence_ref" --> COORD
    COORD -- "task_assigned (khi có conflict / cần luật)" --> POL["policy-agent<br/>get_policy"]
    POL -- "policy_decided + handoff" --> COORD

    ORD & PAY & REF & SHIP & POL -- "gateway.call()" --> RG["ResilientGateway<br/>idempotency · retry(3) · timeout(60s)"]
    RG -- "MCP HTTP + Bearer" --> SRV["day24 mock-server"]

    COORD -- "draft output + InvestigationContext" --> VER
    VER -- "verification_completed (PASS / DOWNGRADED_*)" --> OUT[/"outputs/<case_id>.json · traces/trace.jsonl"/]
```

## 2. Agent ownership

Mỗi actor bị giới hạn chặt về tập MCP tool được phép gọi; không có specialist nào truy vấn ngoài miền dữ liệu của mình, và cả `coordinator` lẫn `verifier` đều không gọi MCP trực tiếp.

| Actor | Input | Quyền gọi MCP tool | Trách nhiệm | Output / handoff |
| --- | --- | --- | --- | --- |
| `coordinator` | `case` (`case_id`, `referenced_order_ids`, `customer_message`, `received_at`) | Không gọi tool | Trích xuất `order_id`, phân loại sơ bộ lời khiếu nại bằng luật từ khóa (`_classify_complaint`), giao việc (`task_assigned`), điều phối song song các specialist, tổng hợp kết luận nghiệp vụ thành bản nháp output | Gọi specialist theo thứ tự có điều kiện; chuyển bản nháp + `InvestigationContext` sang `verifier` |
| `order-agent` | `case_id`, `order_id` | `get_order`, `get_order_items` | Kiểm tra đơn có tồn tại (`found=true/false`), lấy trạng thái đơn, các mốc thời gian trên order, danh sách item, `price`, `freight_value`, `seller_id`, `shipping_limit_date` | `handoff`: `NO_ORDER_ID`, `ORDER_NOT_FOUND` (kèm ref vắng mặt), hoặc `ORDER_AND_ITEMS_FOUND` |
| `payment-agent` | `case_id`, `order_id`, `items_data` | `get_payments` | Lọc các giao dịch `captured`, tính tổng tiền đã thu, đối chiếu với `sum(price + freight_value)`, phát hiện trừ tiền trùng (cùng `authorization_id` và `payment_value`), thu thừa (`overcharge > 0.02`), hoặc trả nhiều phần hợp lệ (`valid_split_payment`) | `handoff`: `DUPLICATE_CAPTURE_DETECTED`, `PAYMENT_OVERCHARGE_DETECTED`, `VALID_SPLIT_PAYMENT`, hoặc `PAYMENT_NORMAL` |
| `refund-agent` | `case_id`, `order_id` | `get_refunds` | Kiểm tra các bản ghi hoàn tiền hiện có theo trạng thái `failed`, `pending`, `completed` | `handoff`: `REFUND_FAILED_FOUND`, `REFUND_PENDING_FOUND`, `REFUND_COMPLETED_FOUND`, hoặc `NO_REFUNDS_FOUND` |
| `shipment-agent` | `case_id`, `order_id`, `order_data`, `items_data` | `get_shipment` | Kiểm tra trạng thái giao hàng của hãng vận chuyển; phát hiện xung đột ngày giao (`delivered_at`) và ngày bàn giao (`handed_to_carrier_at`) giữa `order` và `shipment`; so ngày lịch `delivered_at.date() > estimated_delivery_date.date()` để kết luận trễ; so mốc giờ đầy đủ `handed_to_carrier_at > max(shipping_limit_date)` để phân lỗi seller hay hãng vận chuyển | `handoff`: `SHIPMENT_NOT_FOUND`, `LATE_DELIVERY_SELLER`, `LATE_DELIVERY_LOGISTICS`, `DELIVERED_ON_TIME`, hoặc `SHIPMENT_IN_TRANSIT` |
| `policy-agent` | `case_id`, `topic` ∈ `{refund, late_delivery, refund_sla, payments, data_sources}` | `get_policy` | Tra cứu chính sách nghiệp vụ đúng chủ đề (có dedup theo `ctx.policies` trong phạm vi case) | `policy_decided` (`POLICY_<TOPIC>_APPLIED`) và `handoff` (`POLICY_<TOPIC>_READY`) |
| `verifier` | Bản nháp output, `InvestigationContext`, tập `consumed_refs` | Không gọi tool | Kiểm tra 7 bất biến về tổng tiền, trạng thái/hành động, provenance của `evidence_ref`, phạm vi entity, confidence; hạ cấp kết luận nếu vi phạm | `verification_completed` (`PASS` hoặc `DOWNGRADED_<REASON>`) và trả output cuối |

## 3. Giao tiếp giữa các agent

- **Message envelope & correlation**: Mọi agent trong một case chia sẻ đối tượng `InvestigationContext` gắn chặt với `case_id` duy nhất; đối tượng được khởi tạo mới ở đầu `solve_case` và hủy ngay khi kết thúc hàm. Kết quả phân tích của mỗi specialist được trả về cho `coordinator` dưới dạng dict có cấu trúc (`captured_total`, `duplicates`, `overcharge`, `is_late`, `seller_late`, `failed`, `pending`, v.v.) cùng danh sách `evidence_ref` đã tiêu thụ.
- **Điều kiện handoff và luồng cố định (không vòng lặp)**:
  1. `order-agent` luôn chạy trước. Nếu `order_id` rỗng hoặc `get_order` trả `found=false` → dừng sớm (`insufficient_evidence`), chuyển thẳng sang `verifier` (không gọi thêm specialist khác).
  2. Nếu đơn tồn tại → `coordinator` phát đồng thời (`asyncio.gather`) `payment-agent`, `refund-agent`, và `shipment-agent` (chỉ gọi `shipment-agent` khi đơn không ở trạng thái `canceled`/`unavailable`, hoặc khi đơn có mốc ngày giao/bàn giao).
  3. Nếu `shipment-agent` phát hiện `data_conflicts` → gọi `policy-agent(topic="data_sources")`.
  4. Sau khi xác định `primary_issue` theo cây ưu tiên xác định → gọi `policy-agent` đúng 1 lần cho chủ đề tương ứng (`refund`, `refund_sla`, `payments`, hoặc `late_delivery`).
  5. Chuyển bản nháp sang `verifier` (chạy đúng 1 lượt, không gọi lại specialist). Đồ thị luồng là DAG thuần túy nên **không bao giờ xảy ra vòng lặp vô hạn**.
- **Timeout**: Mọi lời gọi MCP nằm dưới `RetryPolicy.call_timeout = 60.0s` của `ResilientGateway`.
- **Trace quan sát được**: Chỉ ghi sự kiện có cấu trúc theo `trace-event-v1.schema.json` (`task_assigned`, `tool_result_consumed`, `handoff`, `policy_decided`, `verification_completed` kèm `actor`, `target`, `decision_code`, `tool_name`, `evidence_refs`). Không ghi prompt, nội dung lời khách, chain-of-thought hay dữ liệu cá nhân (PII).

## 4. Evidence lifecycle

1. **Xác thực phản hồi MCP**: `EvidenceGateway` kiểm tra mọi phản hồi của server theo schema `mcp-evidence-response-v1.schema.json` (bắt buộc `evidence_ref`, `result_hash`, `domain`, `data`) trước khi trả về cho specialist.
2. **Idempotency & cô lập theo case**: `ResilientGateway` băm `(case_id, tool_name, args)` thành `idempotency_key`. Mọi lời gọi trùng trong cùng case dùng lại cache/in-flight future; cuối mỗi case `cli.py` gọi `gateway.forget_case(case_id)` nên evidence **không bao giờ** bị tái sử dụng chéo case.
3. **Ghi nhận tiêu thụ (`tool_result_consumed`)**: Ngay khi specialist nhận evidence hợp lệ, `_TraceHelper.consumed()` lưu `evidence_ref` vào `tr.consumed_refs`, thêm vào `ctx.refs`, và emit `tool_result_consumed` với đúng `actor`, `tool_name`, `evidence_refs=[ref]`.
4. **Ánh xạ vào output**: `output["evidence_refs"]` và `output["claim_assessments"][0]["evidence_refs"]` chỉ chứa các ref duy nhất trong `ctx.refs` (giới hạn ≤ 30 ref). Các phản hồi `found=false` (ví dụ `get_order` không tìm thấy đơn) vẫn có `evidence_ref` hợp lệ và được trích dẫn làm bằng chứng cho kết luận `insufficient_evidence`.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event / code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (chuỗi lỗi thực tế của mock-server: `"503 service unavailable, try again"`, khớp `TRANSIENT_MARKERS`) | Có: tối đa 3 lần (`max_attempts=3`), exponential backoff (`base_delay=0.5s`, `max_delay=8.0s`) + jitter `±25%`, `call_timeout=60s` (`resilience.py`) | Hết 3 lần thử → `GatewayError(transient)`; `cli.py` không dừng 99 case còn lại mà ghi output `insufficient_evidence` / `needs_investigation`, confidence `0.2`, hoàn `0 BRL` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Entity not found (`data.found=false` hoặc lỗi `NOT_FOUND_MARKERS`) | Không: lỗi `not_found` được cache âm theo idempotency key; `data.found=false` là evidence hợp lệ | `order-agent` trả `ORDER_NOT_FOUND` → kết luận `insufficient_evidence` / `needs_investigation`, confidence `0.25`, trích dẫn chính `evidence_ref` của `found=false` | `handoff` (`ORDER_NOT_FOUND`), `verification_completed` (`PASS`) |
| Response sai evidence contract (`ContractError` / `ValueError`) | Không (`ErrorKind.INVALID_RESPONSE`) | Không sử dụng dữ liệu hỏng; fallback `insufficient_evidence` | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`); cấu hình mặc định chạy rules-only (`LLM_PROVIDER=""`) | Rule fallback bắt buộc (`_classify_complaint`) | Không trace prompt/output LLM |
| Source conflict (`order.order_delivered_customer_date` ≠ `shipment.delivered_at` hoặc `order_delivered_carrier_date` ≠ `handed_to_carrier_at`) | Không (đây là sai lệch dữ liệu, không phải lỗi mạng) | `shipment-agent` ghi nhận vào `ctx.data_conflicts`; `coordinator` gọi `policy-agent(topic="data_sources")`, chọn nguồn `shipment` theo chính sách `"Carrier tracking (shipment) is authoritative over the order record"` và giảm nhẹ confidence (`0.95 → 0.90`) | `policy_decided` (`POLICY_DATA_SOURCES_APPLIED`), `data_conflicts[].resolution_code = "POLICY_SHIPMENT_AUTHORITATIVE"` |
| Invalid specialist result (vi phạm invariant ở Verifier: lệch tổng tiền, ref không thuộc case, entity ngoài evidence, confidence ngoài `[0, 1]`) | Không | `verifier` hạ cấp output sang `case_status = "needs_investigation"`, `confidence = min(confidence, 0.3)`, `recommended_refund_brl = 0.0`, `refund_lines = []`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, loại bỏ mọi ref chưa tiêu thụ | `verification_completed`, `DOWNGRADED_<REASON>` (`attributes.downgraded = true`) |

Kiểm thử offline: `day24 simulate` và `pytest -q` (65/65 test PASS, gồm ma trận naive vs resilient trong `tests/test_resilience.py` và `tests/test_simulation.py`).

## 6. Verification invariants

Trước khi finalize mỗi case, `_run_verifier()` kiểm tra 7 bất biến:

1. **Money totals**: `recommended_refund_brl == round(sum(line["amount_brl"] for line in refund_lines), 2)` (sai số ≤ `0.01`).
2. **Status / money consistency**: Nếu `case_status == "no_action"` thì `recommended_refund_brl == 0` và `refund_lines == []`.
3. **Action completeness**: Nếu `case_status == "action_required"` thì `resolution_actions` không được rỗng.
4. **Insufficient evidence discipline**: Nếu `primary_issue == "insufficient_evidence"` thì `recommended_refund_brl == 0`, `refund_lines == []`, và `confidence <= 0.4`.
5. **Confidence bounds**: `0.0 <= confidence <= 1.0`.
6. **Evidence provenance & claim linkage**: Mọi `evidence_ref` trong `output["evidence_refs"]` đều phải nằm trong tập `tr.consumed_refs` thực sự nhận từ gateway trong chính case này.
7. **Entity scope**: Mọi `payment_reference` và `shipment_id` trong `affected_entities` đều phải xuất hiện trong dữ liệu trả về từ `get_payments` / `get_shipment` của chính case này; và cuối cùng `cli.py` xác thực toàn bộ JSON output với `contracts/schemas/l3a-output-v2.schema.json`.

## 7. Reproducibility

- **Chế độ suy luận**: Rules-only xác định (`LLM_PROVIDER=""` trong `.env`), không có tính ngẫu nhiên trong `solve_case` nên cùng dữ liệu và `fault-rate=0` luôn sinh kết quả giống hệt nhau.
- **Môi trường & thư viện**: Python 3.14 (`.venv`), phụ thuộc khóa phiên bản theo `pyproject.toml` (`httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `mcp>=2,<3`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`).
- **Concurrency & retry**: Các case chạy tuần tự trong `day24 run`; bên trong mỗi case, tối đa 3 specialist độc lập (`payment`, `refund`, `shipment`) chạy song song qua `asyncio.gather`. `RetryPolicy` mặc định: `max_attempts=3`, `base_delay=0.5s`, `max_delay=8.0s`, `jitter=0.25`, `call_timeout=60.0s`.
- **Tài nguyên**: Chạy hoàn toàn trên CPU local, không cần GPU, không cần mạng sau khi đã tải bộ dữ liệu Olist + `day26-cases-v2.zip`.
- **Lệnh tái lập**:
  ```powershell
  .\.venv\Scripts\pytest.exe -q
  .\.venv\Scripts\day24.exe simulate
  .\.venv\Scripts\day24.exe mock-server --fault-rate 0   # (hoặc 0.05, 0.2 cho thí nghiệm)
  .\.venv\Scripts\day24.exe run --note "final"
  .\.venv\Scripts\day24.exe validate
  .\.venv\Scripts\day24.exe package
  .\.venv\Scripts\day24.exe verify --mssv 2A202603854
  ```
- Không lưu `MCP_API_KEY` hay bất kỳ token/bí mật nào trong mã nguồn, báo cáo hay tài liệu này.
