# Kiểm tra ngoài mẫu 2024-01 → 2026-12-22: hạn phiên, lợi thế, hiệu chuẩn, D3 (2026-12-23)

Luật quyết định viết và commit trước khi chạy: [preregistration.md](preregistration.md). 1.600 lượt, 20 seed ghép cặp, hai cận trong nến.

## Tóm tắt

- **Không có bằng chứng chiến lược kiếm được tiền.** Sổ mới trong ba năm: −47% (bi quan) / −20% (lạc quan). BTC: +14%. Tiền mặt: 0%.
- **Tiêu chí khai tử đã đăng ký KHÔNG đạt theo câu chữ**: sổ lỗ ít hơn rổ altcoin cùng rủi ro. Nhưng rổ đó mất 97%, và sổ cũ mất 82% cũng "qua".
- **Cập nhật 2026-12-24:** với mô hình đã hiệu chuẩn và có cầu dao, riêng năm 2026 hạn 60 chỉ bớt sụt khoảng 5 điểm, lợi nhuận không khác 180 (+0,6 / +1,4, KTC chứa 0). Xem [frontier-2026-12-24](../frontier-2026-12-24/report.md), báo cáo đó thay cho khuyến nghị dưới đây.
- **Nên đổi hạn phiên từ 180 về 60 ngày** (bằng chứng VỪA): CAGR +19 điểm [+14; +24], sụt tối đa bớt 16 điểm (bi quan). 90 ngày không giúp.
- Đó là "bớt tệ", không phải "có lãi": hạn 60 cả kỳ −2% / +33%, và lỗ ở cả 2025 lẫn 2026.
- ~~Mô phỏng lạc quan hơn sổ thật 17–20 điểm trong ba tháng.~~ **Đính chính 2026-12-24:** khoảng hở đó do mục Q3 chạy sai lịch sử cài đặt của sổ cũ, không do engine; sau khi hiệu chuẩn còn khoảng 4–5 điểm mỗi quý. Xem [calibration-2026-12-24](../calibration-2026-12-24/report.md). Vẫn chỉ nên dùng mô phỏng để so sánh cấu hình.
- **D3 là bảo hiểm, không phải lợi thế**, và không hơn hạn 30 ngày. Không cần viết code cho nó.
- **Cầu dao 15% có thể tự khoá vĩnh viễn**: trong mô phỏng nó giữ sổ đứng ngoài 65–86% thời gian. Cần định trước cách gỡ.
- **Chưa đưa tiền thật và chưa tăng vốn** dựa trên dữ liệu này.

## 1. Thiết lập

$7.000; bước 7%, 10 rung; TP 5% + 0,5%/rung + 0,24% đệm phí; SL 0; wave-0 0,4% equity, trần $40, sàn $10; deep-lock 4; ≤ 150 phiên; dự
phòng 10%; sàn tiền mặt 0; chi phí khứ hồi 0,30%; tối đa 40 phiên mới/ngày, chọn ngẫu nhiên. Tham số sổ mới lấy từ mô tả công việc và các
báo cáo tháng 10, **chưa đọc được DB đang chạy**; tất cả là hằng số có tên ở đầu `run.py`.

**Dữ liệu**: nến 1h và 1d từ kho S3 của Binance, kiểm kích thước và sha256, 0 file lỗi. 534 cặp có nến từ 2024-01-01 (10,1 triệu nến):
183 niêm yết sau đó, 149 dừng giao dịch trước 2026-12-22 (vẫn nằm trong mẫu). 4 cặp thiếu tổng cộng 254 giờ; 197 giờ là đợt STRAX đổi
token 1:10 (đã quy đổi giá, nếu không sẽ thành cú sập −90% giả). Gộp 1h so với 1d lệch 3 trên 421.607 ngày. Đã loại 122 token cổ phiếu cùng
các cặp stable, fiat, hàng hoá, wrapped, đòn bẩy, theo luật của asset guard.

**Chọn top-100 không nhìn trước**: mỗi giờ xếp hạng khối lượng 24 giờ vừa đóng, lấy 100 cặp đầu có ≥ $1M và tuổi ≥ 24 ngày.

**Kiểm tra** (`verify.py`, tất cả đạt): runner cho đúng NAV cuối như engine gốc chưa sửa trên bộ nạp gốc; bản copy bước của D3 khi tắt luật
trùng bản gốc; cầu dao không bao giờ nổ trùng với không cầu dao; top-100 một giờ khớp truy vấn SQL trực tiếp. Chạy lại 240 lượt cho kết quả y hệt.

Hai loại KTC: **theo seed** (may rủi chọn coin, hẹp) và **theo thời gian** (bootstrap khối 20 ngày, may rủi thị trường, rộng).

## 2. Kết quả

### Chuẩn so sánh (tổng lợi nhuận %)

| cửa sổ | BTC | rổ top-100, cân hằng ngày | rổ top-100, cân 30 ngày | mọi cặp (thêm sau) |
|---|---|---|---|---|
| cả kỳ 2024-01→2026-12 | +13,6 | −96,8 | −91,9 | −84,6 |
| 2024 | +121,3 | −26,1 | −5,8 | +17,3 |
| 2025 | −6,3 | −82,3 | −80,4 | −73,1 |
| 2026 | −45,2 | −75,6 | −59,0 | −51,3 |
| OOS 2026-08→12 | −23,6 | −36,7 | −30,6 | −17,8 |

### Mức (trung vị 20 seed, bi quan / lạc quan)

| cấu hình | cả kỳ: tổng % | CAGR % | sụt tối đa % | phơi nhiễm TB % | seed lỗ | OOS: tổng % | OOS: sụt % |
|---|---|---|---|---|---|---|---|
| **new180 (sổ mới)** | −46,9 / −20,1 | −19,2 / −7,3 | 69 / 59 | 53 / 51 | 100% / 80% | −24,0 / −19,9 | 37 / 35 |
| new90 | −47,4 / −18,7 | −19,4 / −6,7 | 69 / 59 | 49 / 47 | 95% / 75% | −22,6 / −18,9 | 37 / 35 |
| new60 | −1,6 / +32,6 | −0,6 / +10,0 | 51 / 46 | 44 / 44 | 50% / 10% | −13,8 / −7,5 | 28 / 24 |
| new30 | +21,0 / +60,9 | +6,6 / +17,3 | 39 / 33 | 36 / 34 | 30% / 0% | −4,7 / +1,5 | 19 / 15 |
| new180 + D3 | +9,7 / +79,8 | +3,2 / +21,8 | 40 / 31 | 35 / 34 | 25% / 0% | −5,8 / +1,5 | 18 / 16 |
| old (cov 1, hạn 60) | −81,6 / −66,0 | −43,3 / −30,4 | 91 / 86 | 85 / 85 | 100% / 100% | −27,9 / −11,0 | 51 / 44 |

Sổ mở mới đầu mỗi năm (tổng %, bi quan / lạc quan):

| | 2024 | 2025 | 2026 |
|---|---|---|---|
| new180 | +21 / +42 | −49 / −33 | −28 / −25 |
| new90 | +45 / +62 | −40 / −38 | −39 / −36 |
| new60 | +69 / +75 | −30 / −24 | −23 / −20 |
| new30 | +47 / +78 | −1 / +12 | −25 / −14 |

Mọi khoản lãi nằm ở 2024. Từ 2025 tới nay chỉ hạn 30 ở năm 2025, cận lạc quan, là dương.

### Q1. Hạn phiên (chênh so với hạn 180)

| cả kỳ | ΔCAGR, KTC95 theo seed | KTC95 theo thời gian | ΔDD | xếp hạng theo luật |
|---|---|---|---|---|
| 90 bq | −1,0 [−6,9; +4,8] | [−19,7; +13,9] | +2,2 [−4,2; +8,3] | |
| 90 lq | +0,0 [−6,7; +6,6] | [−13,8; +12,2] | +2,2 [−5,9; +10,4] | không khác |
| **60 bq** | **+18,8 [+13,9; +23,9]** | +18,5 [−0,6; +37,3] | −15,9 [−20,8; −10,7] | |
| **60 lq** | **+17,3 [+11,8; +22,9]** | +15,8 [−0,7; +32,8] | −11,2 [−16,3; −6,4] | **VỪA** |
| **30 bq** | **+24,4 [+18,2; +30,4]** | +21,2 [−1,8; +44,8] | −28,5 [−34,0; −22,7] | |
| **30 lq** | **+25,2 [+18,7; +31,3]** | +20,0 [−2,5; +43,3] | −23,1 [−28,2; −17,7] | **VỪA** |

60 và 30 cũng loại 0 ở mức Bonferroni theo seed, nhưng KTC theo thời gian chạm 0 nên không được xếp MẠNH.

- **OOS, sổ mở mới 01-08**: 60 hơn 180 +10,4 [+7,1; +14,0] / +11,4 [+9,2; +14,3]; 30 hơn +18,3 [+13,3; +23,5] / +18,9 [+15,2; +22,6]; 90 không khác.
  KTC theo thời gian đều chứa 0. **Hạn 180 không thể nổ trong 4,7 tháng**: cửa sổ này chỉ cho thấy "giữ" thua "bán sớm" trong một đợt giảm.
- **OOS, phần cuối của sổ chạy từ 2024** (hạn 180 có nổ): 60 hơn 180 +3,8 [−2,0; +9,3] / +6,6 [+1,2; +12,4]; 30 hơn +8,5 / +6,5 (loại 0);
  90 kém −13,5 / −8,3 (loại 0). Lợi thế của 60 nhỏ hơn nhiều khi hạn 180 được phép hoạt động.
- **Có cầu dao**: 60 hơn 180 +8,0 [+5,1; +10,9] / +7,0 [+3,3; +10,9]; 30 hơn +5,5 [+2,0; +8,8] / +10,4 [+6,2; +14,4]. Cùng dấu, nhỏ hơn.
- **30 so với 60 (thêm sau)**: ΔCAGR +5,6 [−1,5; +12,0] / +7,9 [+3,0; +13,5], ΔDD khoảng −12. Đảo dấu ở 2024. Chưa phân định.

### Q2. Lợi thế hay beta? (cả kỳ, %/năm, KTC95 bootstrap khối)

| | beta | alpha chính: rổ top-100 | khớp phơi nhiễm | so mọi cặp (thêm sau) | so BTC (thêm sau) |
|---|---|---|---|---|---|
| new180 bq | 0,54 | **+38,5 [+16,9; +60,7]** | +38,4 [+26,4; +50,8] | +12,6 [−8,7; +34,1] | −19,1 [−48,6; +9,2] |
| new180 lq | 0,51 | **+46,6 [+25,6; +68,0]** | +46,6 [+33,0; +60,7] | +22,2 [+2,5; +42,1] | −7,8 [−35,7; +19,0] |
| new60 bq | 0,47 | +51,0 [+30,4; +73,0] | +33,8 [+23,0; +45,1] | +28,3 [+8,2; +49,5] | +0,7 [−24,8; +25,8] |
| new30 bq | 0,39 | +46,5 [+27,4; +67,7] | +30,8 [+21,0; +40,8] | +27,9 [+9,4; +47,4] | +5,1 [−18,1; +27,7] |
| old bq | 0,89 | +43,4 [+16,5; +70,4] | +51,8 [+30,9; +72,7] | +0,9 [−27,3; +28,4] | −51,4 [−99,4; −6,5] |

**Tiêu chí khai tử: KHÔNG ĐẠT.** Alpha chính của new180 nằm hẳn trên 0 ở cả hai cận; cả 6 cấu hình không cầu dao đều qua ngưỡng 99,17%.
Đó là kết quả đã đăng ký và được giữ nguyên. Bốn lý do nó không chứng minh được khả năng kiếm tiền:

1. **Chuẩn quá dễ.** Rổ xếp hạng theo khối lượng mỗi ngày liên tục mua coin vừa bơm rồi rơi. So với rổ mọi cặp, alpha của new180 ở cận bi
   quan không còn ý nghĩa. (Rổ này thêm sau khi đã thấy OOS và một phần 2024, trước khi chạy cả kỳ.)
2. **Tiêu chí không phân biệt nổi cấu hình tốt với tệ**: sổ cũ mất 82% cũng đạt. Muốn hưởng alpha đó phải bán khống altcoin; sổ này chỉ mua.
3. **Trong OOS alpha biến mất**: new180 −12,5 [−70; +75] / −2,3 [−58; +79]. Cửa sổ quá ngắn để kết luận chiều nào.
4. **Sai số mô hình đủ lớn để nuốt nó**: +39%/năm là khoảng 10 điểm mỗi quý, còn mô phỏng lệch so với sổ thật (đo lúc viết: 17–20 điểm trong một quý; sau hiệu chuẩn 2026-12-24: khoảng 4–5 điểm, xem đính chính ở phần Tóm tắt).

Không cấu hình nào có alpha so với BTC loại 0 theo hướng dương. Mức alpha nhỏ nhất phát hiện được (2,8 × SE) khoảng 32%/năm, nên "không thấy"
không có nghĩa là "chắc chắn không có".

### Q3. Hiệu chuẩn: sổ cũ, 2026-09-21 → 12-22 (thật −49,4%)

| | trung vị bq / lq | khoảng 5–95% bq | hở so với thật | ngày đóng băng đầu (trung vị) |
|---|---|---|---|---|
| **có cầu dao (chính)** | −29,2 / −32,0 | [−35,6; −24,4] | **+20,2 / +17,4** | 2026-10-18 |
| không cầu dao | −42,1 / −31,2 | [−46,4; −27,0] | +7,3 / +18,2 | – |
| cầu dao đủ ba nhánh | giống dòng đầu | | | |
| 5 phiên/ngày | −37,5 / −39,1 | [−46,7; −27,2] | +11,9 / +10,3 | 2026-11-08 |
| top-50 | −33,8 / −29,3 | [−37,1; −25,1] | +15,6 / +20,1 | 10-18 / 10-30 |
| top-200 | −29,7 / −30,2 | [−45,8; −20,0] | +19,7 / +19,2 | 2026-10-18 |

**Không khớp** theo luật: không seed nào của phép đo chính xuống tới −49%, và ngày đóng băng lệch 11 ngày (luật cho 7). Về ngày thì gần hơn vẻ
ngoài: `app/circuit.py` ghi sổ thật đã đóng/mở bốn lần ngày 15/10, còn mô phỏng đóng lần đầu 15/10 đến 18/10 và lần cuối (thêm sau) trung vị
02/11 bq, 29/10 lq. Mô phỏng tái hiện được THỜI ĐIỂM khá tốt, nhưng không tái hiện được ĐỘ SÂU.

Với phơi nhiễm 64% và rổ −51%, chỉ riêng beta đã cho khoảng −33%. Nếu sổ thật có phơi nhiễm tương tự (chưa kiểm được) thì nó còn tệ hơn beta.
Nguyên nhân khoảng hở chưa biết; ứng viên: cổng chọn coin, giá khớp thật, số phiên/ngày, phiên mở tay hoặc gỡ cầu dao tay. Cần fills của sổ cũ.

### Q4. D3 (≥ 5 lần khớp và ≥ 30 ngày → bán) ở hạn 180

| | bi quan | lạc quan |
|---|---|---|
| cả kỳ ΔCAGR | +24,1 [+20,2; +27,8] | +26,6 [+19,8; +33,6] |
| … KTC theo thời gian | +20,6 [−3,3; +45,0] | +21,2 [−0,6; +44,4] |
| cả kỳ ΔDD | −27,8 [−30,6; −25,1] | −25,3 [−30,3; −20,2] |
| OOS Δlợi nhuận | +18,7 [+15,1; +22,6] | +20,7 [+17,6; +23,7] |
| D3 − hạn 30 (thêm sau), ΔCAGR | −0,3 [−5,8; +5,3] | +1,4 [−4,2; +7,2] |

Theo luật: **bảo hiểm** (KTC theo thời gian chứa 0). D3 cứu được hạn 180 nhưng không khác hạn 30 đơn giản. App chưa có tham số cho luật này.

### Cầu dao trên cả kỳ (phép phụ)

Đóng lần đầu 2024-04-13 (trung vị) và giữ sổ bị khoá 86% / 84% số giờ ở hạn 180, 69% / 65% ở hạn 60. Cơ chế: sau khi các phiên đóng hết, sổ
toàn tiền mặt nằm dưới đỉnh hơn 13%, không mở phiên mới nên không thể hồi, và cầu dao không bao giờ gỡ. Lợi nhuận tốt hơn không cầu dao (new180
−1% / +12%) chỉ vì sổ đứng ngoài thị trường giảm, phơi nhiễm trung bình 14%.

## 3. Cảnh báo

- **Một lịch sử giá.** Seed chỉ xáo lại coin; 2025–2026 là một đợt gấu altcoin duy nhất. Hạn ngắn thắng một phần vì nó giảm phơi nhiễm trong đợt đó;
  khi altcoin hồi mạnh, thứ tự có thể đảo.
- So sánh 180 với 60 trên OOS đã thấy trước khi đăng ký; không phải bằng chứng mới. Hạn 60 trên 2024-01→2026-07 cũng đã chạy ở báo cáo trước.
- Vào lệnh ngẫu nhiên: không có cổng chọn coin, router, pyramid-up.
- Chưa mô hình: tối đa 5 phiên hết hạn/ngày và nghỉ 24 giờ sau hết hạn của app, trần phiên động theo vốn, trượt giá ngoài 0,30%, thẻ Monitoring.
- Cầu dao chỉ có ở các dòng ghi rõ; các bảng khác không có.
- Token cổ phiếu nhận ra bằng luật tên + ngày niêm yết, vì không gọi được danh sách thẻ của Binance.

## 4. Khuyến nghị

1. **Hạn phiên của sổ mới: 180 → 60.** Mức VỪA, thuần tương đối. Chọn 60 thay vì 30 vì hai mức chưa phân định, đảo dấu ở 2024, và 60 là mức
   sổ cũ được cài lúc đầu (đính chính 2026-12-24: chưa phiên nào của sổ cũ thực sự hết hạn ở 60 ngày, vì hạn đã được nới lên 180 hôm 01-11). Ưu tiên giảm sụt vốn thì 30 là lựa chọn hợp lý. Không dùng 90.
2. **Quyết định trước cách gỡ cầu dao** (ai, khi nào, đỉnh có đặt lại không). Nếu không, sổ mới sẽ đứng im sau cú sụt 15% đầu tiên.
3. **Không đưa tiền thật và không tăng vốn** dựa trên nghiên cứu này. Mốc cần vượt là tiền mặt và BTC, không phải rổ altcoin.
4. Không viết code cho D3.

**Điều gì làm tôi đổi ý**: tham số thật khác danh sách trên (chạy lại chưa tới 20 phút cho OOS và Q3); fills của sổ cũ giải thích được khoảng hở và
thu nó xuống dưới 5 điểm; hoặc một đợt altcoin tăng/đi ngang trong đó hạn 180 thắng ở cả hai cận.

## Tái lập

```
python scripts/research_dataset.py --out /tmp/oos/market.db klines --source s3 --start 2023-10 --until 2026-12-22 --interval 1d --workers 16
python scripts/research_dataset.py --out /tmp/oos/market.db klines --source s3 --start 2023-12 --until 2026-12-22 --interval 1h --workers 16
python docs/oos-2026-12-23/check_data.py /tmp/oos/market.db
python docs/oos-2026-12-23/verify.py --db /tmp/oos/market.db --work /tmp/oos
python docs/oos-2026-12-23/run.py --db /tmp/oos/market.db --work /tmp/oos      # ~3 giờ, một tiến trình; chạy tiếp được
python docs/oos-2026-12-23/analyze.py --work /tmp/oos > docs/oos-2026-12-23/tables.txt
pytest tests/app/test_research_dataset.py tests/app/test_capital_portfolio.py -c tests/app/pytest.ini
```

Đổi tham số: sửa hằng số đầu `run.py`, dùng `--out` khác, `--plan oos,q3`. `results.json` = từng lượt; `summary.json` và `tables.txt` = mọi thống kê.
