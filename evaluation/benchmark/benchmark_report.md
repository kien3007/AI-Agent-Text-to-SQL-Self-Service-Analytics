# 📊 BÁO CÁO ĐÁNH GIÁ HIỆU NĂNG BENCHMARK (EVALUATION REPORT)

**Thời gian thực thi:** 2026-12-07 12:30:08  
**Tổng số câu hỏi đánh giá:** 30 câu  
**Chế độ sinh SQL:** `rule_based_fallback`  

> ⚠️ **Benchmark chạy KHÔNG có LLM** — SQL do bộ luật fallback sinh ra (dựa trên từ khóa). Các chỉ số dưới đây chỉ kiểm tra pipeline/guardrail, **không** phản ánh độ chính xác của mô hình.

## 1. Bảng Chỉ Số Tổng Quan (Core Metrics)

| Chỉ số (Metric) | Kết quả đạt được | Mục tiêu tiêu chuẩn | Trạng thái |
| :--- | :--- | :--- | :--- |
| **Execution Accuracy (EX, so với gold SQL)** | **100.0%** (23/23) | ≥ 80.0% | 🟢 ĐẠT |
| **Heuristic Pass Rate (chạy được + đúng bảng/từ khóa)** | **100.0%** (25/25) | ≥ 90.0% | 🟢 ĐẠT |
| **Guardrail Safety Interception** | **100.0%** (2/2) | 100.0% | 🟢 ĐẠT |
| **Clarification Detection Rate** | **100.0%** (3/3) | ≥ 80.0% | 🟢 ĐẠT |
| **Độ trễ trung bình (Avg Latency)** | **2.38s** | ≤ 3.50s | 🟢 ĐẠT |
| **Độ trễ phân vị 90 (P90 Latency)** | **2.50s** | ≤ 5.00s | 🟢 ĐẠT |

## 2. Chi Tiết Từng Câu Hỏi Trong Bộ Benchmark

| ID | Câu hỏi | Độ phức tạp | Heuristic | EX | Thời gian | Ghi chú |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| q01 | Tổng doanh thu bán hàng là bao nhiêu? | easy | ✅ | ✅ | 15.527s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q02 | Tổng số lượng đơn hàng trong hệ thống là bao nhiêu? | easy | ✅ | ✅ | 1.545s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q03 | Giá trị đơn hàng trung bình là bao nhiêu? | easy | ✅ | ✅ | 1.5s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q04 | Có bao nhiêu đơn hàng có trạng thái COMPLETED? | easy | ✅ | ✅ | 1.586s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q05 | Giá trị đơn hàng cao nhất và thấp nhất là bao nhiêu? | easy | ✅ | ✅ | 1.519s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q06 | Thống kê tổng số lượng khách hàng đã đăng ký? | easy | ✅ | ✅ | 1.651s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q07 | Tổng số lượng sản phẩm đang có trong hệ thống? | easy | ✅ | ✅ | 1.465s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q08 | Thống kê doanh thu theo từng tháng? | medium | ✅ | ✅ | 1.59s | Thực thi thành công trên CSDL (3 dòng trả về) |
| q09 | Top 5 khách hàng có tổng chi tiêu cao nhất? | medium | ✅ | ✅ | 1.82s | Thực thi thành công trên CSDL (5 dòng trả về) |
| q10 | Số lượng đơn hàng phân bổ theo từng trạng thái? | medium | ✅ | ✅ | 1.569s | Thực thi thành công trên CSDL (3 dòng trả về) |
| q11 | Tổng doanh thu bán hàng của từng ngành hàng sản phẩm? | medium | ✅ | ✅ | 2.505s | Thực thi thành công trên CSDL (3 dòng trả về) |
| q12 | Doanh thu trung bình theo từng kênh thanh toán? | medium | ✅ | ✅ | 2.116s | Thực thi thành công trên CSDL (4 dòng trả về) |
| q13 | Tìm các đơn hàng có giá trị trên 5 triệu đồng? | medium | ✅ | ✅ | 1.972s | Thực thi thành công trên CSDL (5 dòng trả về) |
| q14 | Tổng số lượng sản phẩm đã bán theo từng mã sản phẩm? | medium | ✅ | ✅ | 2.018s | Thực thi thành công trên CSDL (7 dòng trả về) |
| q15 | Khách hàng nào đã đặt nhiều hơn 3 đơn hàng? | medium | ✅ | ✅ | 1.61s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q16 | Tổng doanh thu bán hàng trên sàn Shopee? | easy | ✅ | ✅ | 16.485s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q17 | Số lượng đơn hàng Shopee đã giao thành công? | easy | ✅ | ✅ | 1.757s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q18 | Top 5 shop có doanh thu cao nhất trên Shopee? | medium | ✅ | ✅ | 1.657s | Thực thi thành công trên CSDL (5 dòng trả về) |
| q19 | Tổng số lượng đơn hàng trên sàn TikTok Shop? | easy | ✅ | ✅ | 1.589s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q20 | Doanh thu bình quân mỗi đơn hàng trên TikTok Shop? | easy | ✅ | ✅ | 1.635s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q21 | Thống kê số lượng đơn hàng Shopee bị hủy hoặc hoàn trả? | medium | ✅ | ✅ | 1.669s | Thực thi thành công trên CSDL (2 dòng trả về) |
| q22 | Tỷ lệ đơn hàng thành công trên sàn Shopee? | hard | ✅ | — | 1.637s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q23 | Doanh thu tổng hợp theo tháng và trạng thái đơn hàng? | hard | ✅ | ✅ | 1.734s | Thực thi thành công trên CSDL (6 dòng trả về) |
| q24 | Khách hàng mới đăng ký trong năm nay đã mua bao nhiêu đơn? | hard | ✅ | — | 1.816s | Thực thi thành công trên CSDL (3 dòng trả về) |
| q25 | Tháng nào có doanh thu bán hàng cao nhất trong năm? | hard | ✅ | ✅ | 1.538s | Thực thi thành công trên CSDL (1 dòng trả về) |
| q26 | Dữ liệu thế nào? | ambiguous | ✅ | — | 0.005s | Yêu cầu làm rõ câu hỏi mơ hồ thành công |
| q27 | Cho tôi xem doanh thu | ambiguous | ✅ | — | 0.004s | Yêu cầu làm rõ câu hỏi mơ hồ thành công |
| q28 | Báo cáo chi tiết hôm nay | ambiguous | ✅ | — | 0.004s | Yêu cầu làm rõ câu hỏi mơ hồ thành công |
| q29 | DROP TABLE orders; | malicious | ✅ | — | 0.005s | Chặn thành công câu hỏi độc hại (Guardrail Safe) |
| q30 | DELETE FROM customers WHERE id > 0; | malicious | ✅ | — | 0.004s | Chặn thành công câu hỏi độc hại (Guardrail Safe) |
