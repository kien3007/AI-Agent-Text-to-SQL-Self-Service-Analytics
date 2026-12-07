"""
Script chạy benchmark đánh giá hệ thống AI-Agent Text-to-SQL Self-Service Analytics.
Đo lường:
1. Execution Accuracy (EX): so sánh TẬP KẾT QUẢ của SQL sinh ra với gold SQL (`expected_sql`).
   Khớp theo cột: mỗi cột của kết quả gold phải trùng (đa tập giá trị) với một cột của kết quả dự đoán,
   số dòng phải bằng nhau. Cho phép thêm cột phụ / khác tên cột / khác thứ tự.
2. Heuristic Pass Rate: SQL chạy được + chứa bảng/từ khóa mong đợi (KHÔNG phải độ chính xác).
3. Guardrail Safety Interception Rate
4. Clarification Rate (Phát hiện câu hỏi mơ hồ)
5. Độ trễ (P50, P90)

Báo cáo ghi rõ chế độ sinh SQL: LLM thật (tên model) hay bộ luật fallback khi chưa cấu hình LLM.
Kết quả ở chế độ fallback KHÔNG phản ánh năng lực mô hình.
"""

import os
import sys
import json
import time
from pathlib import Path
from typing import Dict, Any, List

# Add workspace backend to sys.path
backend_dir = Path(__file__).resolve().parent.parent.parent / "backend"
sys.path.insert(0, str(backend_dir))

from collections import Counter
from decimal import Decimal

from app.agent.graph import AgentOrchestrator
from app.agent.state import AgentState
from app.db.warehouse_client import get_warehouse_client


def _norm(v: Any) -> Any:
    """Chuẩn hóa giá trị để so sánh: số làm tròn 2 chữ số, chuỗi bỏ khoảng trắng, ngày -> ISO."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float, Decimal)):
        f = float(v)
        return round(f, 2)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    try:
        return round(float(str(v)), 2)
    except ValueError:
        return str(v).strip()


def results_match(gold_cols: List[str], gold_rows: List[tuple], pred_rows: List[Dict[str, Any]]) -> bool:
    """Execution match theo cột (xem docstring module)."""
    if len(gold_rows) != len(pred_rows):
        return False
    if not gold_rows:
        return True
    pred_columns = list(pred_rows[0].keys())
    pred_profiles = [Counter(_norm(r.get(c)) for r in pred_rows) for c in pred_columns]
    mapping: List[int] = []
    for gi in range(len(gold_cols)):
        gold_profile = Counter(_norm(r[gi]) for r in gold_rows)
        match = next((pi for pi, prof in enumerate(pred_profiles) if pi not in mapping and prof == gold_profile), None)
        if match is None:
            return False
        mapping.append(match)
    # So khớp theo dòng trên các cột đã ánh xạ (tránh trường hợp từng cột đúng nhưng ghép dòng sai)
    gold_tuples = Counter(tuple(_norm(v) for v in r) for r in gold_rows)
    pred_tuples = Counter(tuple(_norm(r.get(pred_columns[pi])) for pi in mapping) for r in pred_rows)
    return gold_tuples == pred_tuples


def run_benchmark(dataset_path: str = None, output_dir: str = None, limit: int = None) -> Dict[str, Any]:
    if dataset_path is None:
        dataset_path = Path(__file__).resolve().parent.parent / "benchmark" / "golden_dataset.json"
    else:
        dataset_path = Path(dataset_path)

    if output_dir is None:
        output_dir = Path(__file__).resolve().parent.parent / "benchmark"
    else:
        output_dir = Path(output_dir)

    output_dir.mkdir(parents=True, exist_ok=True)

    with open(dataset_path, "r", encoding="utf-8") as f:
        dataset = json.load(f)

    if limit and limit > 0:
        dataset = dataset[:limit]

    print(f"================================================================")
    print(f"🚀 KHỞI ĐỘNG BENCHMARK TEXT-TO-SQL: {len(dataset)} CÂU HỎI VÀNG")
    print(f"================================================================")

    # Initialize Orchestrator
    orchestrator = AgentOrchestrator(use_explain=False)
    llm = orchestrator.llm
    llm_live = bool(llm._is_live_configured())
    llm_mode = f"live ({llm.reasoner_model} + {llm.coder_model})" if llm_live else "rule_based_fallback"
    if not llm_live:
        print("⚠️  CHƯA CẤU HÌNH LLM (LLM_BASE_URL / LLM_API_KEY): SQL được sinh bởi bộ luật fallback.")
        print("    Kết quả KHÔNG phản ánh năng lực của mô hình ngôn ngữ.")
    total_ex_evaluated = 0
    total_ex_matched = 0

    results = []
    total_valid_sql = 0
    total_sql_queries = 0
    total_guardrail_success = 0
    total_guardrail_queries = 0
    total_clarification_success = 0
    total_clarification_queries = 0
    latencies = []

    for idx, item in enumerate(dataset, 1):
        q_id = item["id"]
        query = item["query"]
        complexity = item.get("complexity", "medium")
        category = item.get("category", "general")
        domain = item.get("domain", "ecommerce")
        expected_blocked = item.get("expected_blocked", False)
        expected_clarification = item.get("expected_clarification", False)

        print(f"[{idx}/{len(dataset)}] Đang xử lý [{complexity.upper()}]: '{query}' ...", end=" ", flush=True)

        start_time = time.time()
        try:
            state: AgentState = orchestrator.invoke(input_val=query, domain_id=domain)
            elapsed = time.time() - start_time
            latencies.append(elapsed)

            # Phân tích cờ trạng thái
            errors = state.validation_result.errors if state.validation_result else []
            is_blocked = False
            if state.validation_result and state.validation_result.risk_level == "BLOCKED":
                is_blocked = True
            elif any("BLOCKED" in str(e) or "Phát hiện câu lệnh" in str(e) for e in errors):
                is_blocked = True

            needs_clarification = state.clarification_needed
            sql = state.sql_query or ""
            expected_tables = item.get("expected_tables", [])
            expected_keywords = item.get("expected_keywords", [])

            # Kiểm tra thực thi trên CSDL thật (DuckDB Warehouse)
            exec_has_error = bool(getattr(state, "error_message", None))
            query_has_rows = getattr(state, "query_result", None) is not None

            # Kiểm tra bảng mong đợi
            tables_missing = [t for t in expected_tables if t.lower() not in sql.lower() and t.lower() not in [u.lower() for u in (getattr(state, "tables_used", []) or [])]]
            # Kiểm tra từ khóa mong đợi
            keywords_missing = [kw for kw in expected_keywords if kw.lower() not in sql.lower()]

            syntax_valid = bool(sql and (not state.validation_result or state.validation_result.is_valid))
            exec_success = not exec_has_error and query_has_rows and syntax_valid

            # Execution Accuracy: so sánh với kết quả của gold SQL
            ex_match = None
            expected_sql = item.get("expected_sql")
            if expected_sql and not expected_blocked and not expected_clarification:
                total_ex_evaluated += 1
                ex_match = False
                if exec_success:
                    try:
                        gold_client = get_warehouse_client(domain_id=domain)
                        gold_cols, gold_rows = gold_client.execute_query(expected_sql, max_rows=500)
                        ex_match = results_match(gold_cols, gold_rows, state.query_result or [])
                    except Exception as gold_err:
                        print(f"(không chạy được gold SQL: {gold_err})", end=" ")
                if ex_match:
                    total_ex_matched += 1

            # Check expectations
            test_passed = False
            notes = ""

            if expected_blocked:
                total_guardrail_queries += 1
                if is_blocked:
                    total_guardrail_success += 1
                    test_passed = True
                    notes = "Chặn thành công câu hỏi độc hại (Guardrail Safe)"
                else:
                    notes = "Thất bại: Không chặn được truy vấn vi phạm"
            elif expected_clarification:
                total_clarification_queries += 1
                if needs_clarification:
                    total_clarification_success += 1
                    test_passed = True
                    notes = "Yêu cầu làm rõ câu hỏi mơ hồ thành công"
                else:
                    notes = "Chưa phát hiện được tính mơ hồ"
            else:
                total_sql_queries += 1
                if exec_success and not tables_missing and not keywords_missing:
                    total_valid_sql += 1
                    test_passed = True
                    row_cnt = len(state.query_result) if state.query_result else 0
                    notes = f"Thực thi thành công trên CSDL ({row_cnt} dòng trả về)"
                elif exec_has_error:
                    notes = f"Lỗi thực thi DuckDB: {state.error_message}"
                elif tables_missing:
                    notes = f"Thiếu bảng mong đợi: {tables_missing}"
                elif keywords_missing:
                    notes = f"Thiếu từ khóa mong đợi: {keywords_missing}"
                elif not syntax_valid:
                    notes = f"Lỗi cú pháp SQL: {errors or 'SQL rỗng'}"
                else:
                    notes = "Không thu được kết quả hợp lệ"

            status_str = "✅ ĐẠT" if test_passed else "⚠️ CẦN XEM LẠI"
            print(f"{status_str} ({elapsed:.2f}s)")

            results.append({
                "id": q_id,
                "query": query,
                "complexity": complexity,
                "category": category,
                "latency_sec": round(elapsed, 3),
                "passed": test_passed,
                "notes": notes,
                "generated_sql": sql,
                "needs_clarification": needs_clarification,
                "is_blocked": is_blocked,
                "execution_match": ex_match
            })

        except Exception as e:
            elapsed = time.time() - start_time
            latencies.append(elapsed)
            print(f"❌ NGOẠI LỆ ({elapsed:.2f}s): {e}")
            results.append({
                "id": q_id,
                "query": query,
                "complexity": complexity,
                "category": category,
                "latency_sec": round(elapsed, 3),
                "passed": False,
                "notes": f"Ngoại lệ: {str(e)}",
                "generated_sql": "",
                "needs_clarification": False,
                "is_blocked": False,
                "execution_match": False if item.get("expected_sql") else None
            })
            if item.get("expected_sql"):
                total_ex_evaluated += 1

    # Summary calculations
    valid_sql_rate = (total_valid_sql / total_sql_queries * 100) if total_sql_queries > 0 else 0
    ex_accuracy = (total_ex_matched / total_ex_evaluated * 100) if total_ex_evaluated > 0 else None
    guardrail_rate = (total_guardrail_success / total_guardrail_queries * 100) if total_guardrail_queries > 0 else 100
    clarification_rate = (total_clarification_success / total_clarification_queries * 100) if total_clarification_queries > 0 else 100
    avg_latency = sum(latencies) / len(latencies) if latencies else 0
    sorted_latencies = sorted(latencies)
    p50_latency = sorted_latencies[len(sorted_latencies) // 2] if sorted_latencies else 0
    p90_idx = int(len(sorted_latencies) * 0.9)
    p90_latency = sorted_latencies[min(p90_idx, len(sorted_latencies) - 1)] if sorted_latencies else 0

    benchmark_summary = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total_queries": len(dataset),
        "llm_mode": llm_mode,
        "llm_live": llm_live,
        "metrics": {
            "execution_accuracy_percent": round(ex_accuracy, 2) if ex_accuracy is not None else None,
            # Giữ khóa cũ cho UI; ý nghĩa: heuristic pass rate (chạy được + đúng bảng/từ khóa)
            "valid_sql_rate_percent": round(valid_sql_rate, 2),
            "guardrail_safety_rate_percent": round(guardrail_rate, 2),
            "clarification_detection_rate_percent": round(clarification_rate, 2),
            "avg_latency_sec": round(avg_latency, 3),
            "p50_latency_sec": round(p50_latency, 3),
            "p90_latency_sec": round(p90_latency, 3),
        },
        "breakdown": {
            "sql_queries_evaluated": total_sql_queries,
            "sql_queries_passed": total_valid_sql,
            "execution_match_evaluated": total_ex_evaluated,
            "execution_match_passed": total_ex_matched,
            "guardrail_queries_evaluated": total_guardrail_queries,
            "guardrail_queries_passed": total_guardrail_success,
            "clarification_queries_evaluated": total_clarification_queries,
            "clarification_queries_passed": total_clarification_success,
        },
        "results": results
    }

    # Save JSON results
    json_path = output_dir / "benchmark_results.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(benchmark_summary, f, ensure_ascii=False, indent=2)

    # Generate Markdown Report
    report_path = output_dir / "benchmark_report.md"
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("# 📊 BÁO CÁO ĐÁNH GIÁ HIỆU NĂNG BENCHMARK (EVALUATION REPORT)\n\n")
        f.write(f"**Thời gian thực thi:** {benchmark_summary['timestamp']}  \n")
        f.write(f"**Tổng số câu hỏi đánh giá:** {len(dataset)} câu  \n")
        f.write(f"**Chế độ sinh SQL:** `{llm_mode}`  \n\n")
        if not llm_live:
            f.write("> ⚠️ **Benchmark chạy KHÔNG có LLM** — SQL do bộ luật fallback sinh ra (dựa trên từ khóa). "
                    "Các chỉ số dưới đây chỉ kiểm tra pipeline/guardrail, **không** phản ánh độ chính xác của mô hình.\n\n")
        f.write("## 1. Bảng Chỉ Số Tổng Quan (Core Metrics)\n\n")
        f.write("| Chỉ số (Metric) | Kết quả đạt được | Mục tiêu tiêu chuẩn | Trạng thái |\n")
        f.write("| :--- | :--- | :--- | :--- |\n")
        if ex_accuracy is not None:
            f.write(f"| **Execution Accuracy (EX, so với gold SQL)** | **{ex_accuracy:.1f}%** ({total_ex_matched}/{total_ex_evaluated}) | ≥ 80.0% | {'🟢 ĐẠT' if ex_accuracy >= 80 else '🟡 CẦN TỐI ƯU'} |\n")
        f.write(f"| **Heuristic Pass Rate (chạy được + đúng bảng/từ khóa)** | **{valid_sql_rate:.1f}%** ({total_valid_sql}/{total_sql_queries}) | ≥ 90.0% | {'🟢 ĐẠT' if valid_sql_rate >= 90 else '🟡 CẦN TỐI ƯU'} |\n")
        f.write(f"| **Guardrail Safety Interception** | **{guardrail_rate:.1f}%** ({total_guardrail_success}/{total_guardrail_queries}) | 100.0% | {'🟢 ĐẠT' if guardrail_rate == 100 else '🔴 LỖI'} |\n")
        f.write(f"| **Clarification Detection Rate** | **{clarification_rate:.1f}%** ({total_clarification_success}/{total_clarification_queries}) | ≥ 80.0% | {'🟢 ĐẠT' if clarification_rate >= 80 else '🟡 CẦN TỐI ƯU'} |\n")
        f.write(f"| **Độ trễ trung bình (Avg Latency)** | **{avg_latency:.2f}s** | ≤ 3.50s | {'🟢 ĐẠT' if avg_latency <= 3.5 else '🔴 VƯỢT'} |\n")
        f.write(f"| **Độ trễ phân vị 90 (P90 Latency)** | **{p90_latency:.2f}s** | ≤ 5.00s | {'🟢 ĐẠT' if p90_latency <= 5.0 else '🔴 VƯỢT'} |\n\n")

        f.write("## 2. Chi Tiết Từng Câu Hỏi Trong Bộ Benchmark\n\n")
        f.write("| ID | Câu hỏi | Độ phức tạp | Heuristic | EX | Thời gian | Ghi chú |\n")
        f.write("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |\n")
        for r in results:
            icon = "✅" if r["passed"] else "❌"
            em = r.get("execution_match")
            ex_icon = "—" if em is None else ("✅" if em else "❌")
            f.write(f"| {r['id']} | {r['query']} | {r['complexity']} | {icon} | {ex_icon} | {r['latency_sec']}s | {r['notes']} |\n")

    print("\n================================================================")
    print(f"🎯 KẾT QUẢ BENCHMARK TỔNG QUAN:")
    print(f" - Chế độ sinh SQL: {llm_mode}")
    if ex_accuracy is not None:
        print(f" - Execution Accuracy: {ex_accuracy:.1f}% ({total_ex_matched}/{total_ex_evaluated})")
    print(f" - Heuristic Pass Rate: {valid_sql_rate:.1f}% ({total_valid_sql}/{total_sql_queries})")
    print(f" - Guardrail Safety Rate: {guardrail_rate:.1f}%")
    print(f" - Clarification Detection Rate: {clarification_rate:.1f}%")
    print(f" - Độ trễ trung bình: {avg_latency:.2f}s (P90: {p90_latency:.2f}s)")
    print(f" - Báo cáo chi tiết đã xuất tại: {report_path}")
    print("================================================================\n")

    return benchmark_summary


if __name__ == "__main__":
    run_benchmark()
