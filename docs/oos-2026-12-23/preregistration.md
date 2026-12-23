# Đăng ký trước — nghiên cứu ngoài mẫu (viết và commit TRƯỚC khi chạy, 2026-12-23)

Mọi con số do `run.py` (chạy) và `analyze.py` (thống kê) sinh ra. Không đổi luật quyết định sau khi thấy kết quả;
phép đo nào thêm sau sẽ được ghi rõ là "thêm sau" trong `report.md`.

## Đã nhìn thấy gì trước khi viết (nên KHÔNG còn mù)

- Cửa sổ 2026-08-01→12-22 và 2026-09-21→12-22, top-100, 20 seed: sổ mới hạn 180 (−24% / sụt 40%), hạn 60 (−15% / 28%), sổ cũ
  (−27% / 52%; từ 21-09: −40% bi quan, −31% lạc quan). Chênh 180−60: −9 đến −11 điểm. Vậy so sánh **180 với 60 trên OOS là chạy lại,
  không phải kiểm định mới**.
- Các báo cáo 2026-09-29 và 2026-10-11 đã chạy 2024-01→2026-07 ở coverage 30, hạn 60 (CAGR bi quan +9 đến +11%) và D3 ở hạn 60, trên
  toàn bộ cặp, không giới hạn top-100.
- Sổ thật: $7.000 → ~$3.541 (−49,4%), đóng băng 2026-10-29.
- CHƯA thấy: hạn 30 và 90; mọi thứ ở hạn 180 trước 2026-08; D3 ở hạn 180; cầu dao; alpha/beta ở bất kỳ cấu hình nào.

## Dữ liệu và vũ trụ

Nến 1h từ kho S3 công khai của Binance, mọi cặp USDT spot, 2023-12-01 → 2026-12-22, kể cả coin đã huỷ niêm yết. Loại cặp stable/fiat,
token cổ phiếu, hàng hoá, wrapped, đòn bẩy theo luật của asset guard (`scripts/research_dataset.py: guard_excluded`).
**Vũ trụ tại thời điểm vào lệnh**: mỗi giờ xếp hạng khối lượng 24 giờ vừa đóng, lấy 100 cặp đầu có ≥ $1M, tuổi niêm yết ≥ 24 ngày.
Chọn ngẫu nhiên theo seed, tối đa 40 phiên mới/ngày.

## Cấu hình (hằng số ở đầu `run.py`)

$7.000; bước 7%, 10 rung; TP 5% + 0,5%/rung + 0,24% đệm phí; SL 0; wave-0 0,4% equity, trần $40, sàn $10; deep-lock 4; ≤ 150 phiên;
dự phòng 10%; sàn tiền mặt 0; chi phí khứ hồi 0,30%.
**new180** = coverage 30, hạn 180 (sổ mới). **new90 / new60 / new30** = chỉ đổi hạn. **new180_D3** = thêm luật D3 (≥ 5 lần khớp VÀ
≥ 30 ngày → bán). **old** = coverage 1, hạn 60. Hậu tố `_brk` = có cầu dao (sụt > 15% từ đỉnh → chặn mở phiên mới; gỡ khi ≤ 13%).

20 seed ghép cặp (0–19), cả hai cận trong nến (bi quan, lạc quan). Cửa sổ: `full` 2024-01-01→2026-12-22; `oos` 2026-08-01→12-22;
ba sổ mở mới đầu mỗi năm `y2024`, `y2025`, `y2026`; `book` 2026-09-21→12-22.

## Thống kê

- **Cặp theo seed**: chênh trung bình cùng seed, bootstrap 95% (10.000 lần). Chỉ đo may rủi chọn coin.
- **Theo thời gian**: chuỗi lợi nhuận ngày trung bình 20 seed, bootstrap khối vòng 20 ngày (10.000 lần), 95%. Đo may rủi thị trường.
  Đây là khoảng rộng hơn và là khoảng quyết định khi hỏi "có lợi thế không".
- Sụt tối đa tính trên NAV cuối ngày UTC, gồm cả vốn đầu.

## Q1. Hạn phiên 30/60/90/180

Thước đo: chênh CAGR và sụt tối đa so với new180 trên `full`; chênh tổng lợi nhuận trên `oos` và từng năm; phần 2026-08→12 của sổ `full`
(sổ đã chạy > 180 ngày nên hạn 180 có thể nổ, khác với sổ `oos` mở mới).
Giới hạn biết trước: trong `oos` (4,7 tháng) hạn 180 **không bao giờ** nổ; nó chỉ cho thấy "giữ" so với "bán" trong một đợt giảm.
Luật (3 so sánh → KTC Bonferroni 98,33%), đổi hạn sang X nếu trên `full`, ở CẢ hai cận:
- **Mạnh**: ΔCAGR > 0 với KTC theo seed VÀ KTC theo thời gian đều loại 0, ΔDD không xấu đi.
- **Vừa**: như trên nhưng chỉ KTC theo seed loại 0.
- **Yếu**: ΔCAGR không có ý nghĩa nhưng ΔDD giảm có ý nghĩa theo seed.
- Ngược lại: không có cơ sở đổi. `oos` trái dấu có ý nghĩa thì hạ một bậc.

Phép phụ: lặp lại với cầu dao (`_brk`), vì sổ thật có cầu dao.

## Q2. Có lợi thế không, hay chỉ là beta altcoin?

Chuẩn so sánh cùng ngày: giữ BTC; rổ đều trọng số của đúng vũ trụ top-100 (thành viên chốt cuối ngày hôm trước, cân lại hằng ngày, không
phí; bản cân lại hằng tháng để đối chiếu); tiền mặt 0%.
**Alpha chính**: hồi quy lợi nhuận ngày của sổ (trung bình 20 seed) theo rổ đều; alpha/năm = 365 × hệ số chặn, KTC 95% bootstrap khối.
Alpha phụ: khớp độ phơi nhiễm = lợi nhuận sổ − (tỉ trọng coin hôm trước × lợi nhuận rổ). Kèm hồi quy hai nhân tố rổ + BTC.

**TIÊU CHÍ KHAI TỬ**: với new180 trên `full`, nếu alpha chính KHÔNG có KTC 95% nằm hẳn trên 0 ở **cả hai** cận → tiêu chí ĐẠT, kết luận
"không có bằng chứng về lợi thế". Báo thêm cho mọi cấu hình; cấu hình khác new180 chỉ được gọi là có lợi thế nếu qua ngưỡng Bonferroni
(6 cấu hình không cầu dao → KTC 99,17%) ở cả hai cận. Báo kèm mức alpha nhỏ nhất mà dữ liệu phát hiện được (2,8 × sai số chuẩn).

## Q3. Hiệu chuẩn với sổ thật

Chạy old có cầu dao trên `book`. Gọi là "khớp" nếu ở cả hai cận −49,4% nằm trong khoảng 5–95% của 20 seed VÀ ngày đóng băng trung vị
cách 2026-10-29 không quá 7 ngày. Nếu không: báo khoảng hở theo điểm % và hiểu mọi MỨC lợi nhuận mô phỏng là lạc quan ít nhất chừng đó.
Độ nhạy (không quyết định): không cầu dao; cầu dao đủ ba nhánh; 5 phiên/ngày; top-50; top-200.

## Q4. D3 ở cấu hình sổ mới

new180_D3 − new180 trên `full` và `oos`. **Lợi thế**: ΔCAGR > 0, KTC theo seed và theo thời gian đều loại 0 ở cả hai cận.
**Bảo hiểm**: ΔDD < 0 có ý nghĩa theo seed ở cả hai cận và ΔCAGR không âm có ý nghĩa. Ngược lại: không dùng. Kỳ vọng: bảo hiểm.

## Phương án lùi

Hết giờ hoặc bộ nhớ thì bỏ theo thứ tự: `_brk` trên `full` cho hạn 30/90 → độ nhạy Q3 → `years`. Không giảm seed, không bỏ cận bi quan.
