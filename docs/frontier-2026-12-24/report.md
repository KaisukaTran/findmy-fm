# Luật gỡ cầu dao, và có cấu hình nào sống sót qua năm 2026? (2026-12-24)

Luật viết và commit trước khi chạy: [preregistration.md](preregistration.md). Chọn trên 2024–2025, commit, rồi mới chạy 2026. 3.240 lượt, 20 seed ghép cặp, hai cận trong nến.
Mô hình: bản hiệu chuẩn chính của [calibration-2026-12-24](../calibration-2026-12-24/report.md). Không sửa `app/`, không sửa engine.

## Tóm tắt

- **Không cấu hình nào sống sót.** Ba cấu hình tốt nhất của 2024–2025 (+47% đến +62%) đều lỗ trong 2026: −6,7%, −5,7%, −17,3% (bi quan).
- **Cầu dao hiện tại bảo vệ vốn trong mô hình** (sụt ít hơn 5–13 điểm), bằng cách đứng ngoài thị trường. Không luật thay thế nào hơn nó ở cả lãi lẫn sụt, cả hai giai đoạn.
- **Quyết định 1: giữ nguyên cầu dao 15%.** Nhưng hãy hiểu nó là "dừng hẳn", không phải "tạm nghỉ": ở cả hai giai đoạn (2024–2025 và 2026), mọi sổ mô phỏng của cấu hình đang chạy đều kết thúc trong trạng thái khoá.
- **Quyết định 2: nếu còn chạy tiếp, đổi sang độ phủ 60, hạn 14 ngày** (VỪA). Trong 2026 nó lỗ ít hơn cấu hình đang chạy 12–20 điểm, sụt 10–13% thay vì 32%.
- Đó là **lỗ ít hơn vì để ít tiền hơn trong coin** (13% thay vì 43%), không phải có lãi. Giữ tiền mặt vẫn tốt hơn ở cận bi quan.
- Trong 8 tuần tới, sổ chủ yếu sẽ đi theo thị trường, khoảng 0,3 lần BTC. Phần C có các con số để kiểm.
- **Chưa đưa tiền thật, chưa tăng vốn.**

## 1. Hai quyết định

| | khuyến nghị | mức bằng chứng |
|---|---|---|
| Luật gỡ cầu dao | Giữ A0 (15% / 13%, đỉnh mọi thời) | **KHÔNG CÓ** bằng chứng để đổi. A0 so với không cầu dao: sụt ít hơn, loại 0 theo seed ở cả 8 phép so (KTC theo thời gian chỉ tính cho lợi nhuận, và chứa 0) |
| Hạn 180 → 60, giữ phủ 30 | Tốt hơn, nhưng trong 2026 chỉ bớt sụt, không bớt lỗ | **VỪA** theo luật; phần lợi nhuận 2026 không khác 0 |
| Hạn 180, phủ 30 → hạn 14, phủ 60 | Nên đổi, nếu còn chạy sổ giấy | **VỪA** (tương đối); **KHÔNG CÓ** cho "có lãi" |

Thang điểm đăng ký cho phần A, dùng lại cho hai dòng dưới. VỪA = cùng chiều ở cả hai giai đoạn, hai cận, loại 0 theo seed; không MẠNH vì KTC theo thời gian chứa 0.

## 2. Phần A: cầu dao

Trung vị 20 seed, bi quan / lạc quan. "Quý tệ" = quý lịch lỗ nặng nhất. "Khoá" = % số giờ cấm mở phiên.

**Hạn 180, phủ 30 (cấu hình đang chạy)**

| luật | 2024–25: lãi % | sụt % | khoá % | số lần khoá | quý tệ % | 2026: lãi % | sụt % | khoá % | số lần khoá | quý tệ % |
|---|---|---|---|---|---|---|---|---|---|---|
| **A0 hiện tại** | +3,0 / +11,2 | 43 / 38 | 78 / 77 | 9 / 6 | −22 / −22 | −19,2 / −16,8 | 32 / 32 | 72 / 75 | 8 / 9 | −25 / −26 |
| A1 không cầu dao | −16,3 / −3,5 | 52 / 52 | 0 | 0 | −35 / −34 | −30,5 / −30,4 | 42 / 41 | 0 | 0 | −30 / −30 |
| A2 đỉnh 30 ngày | −14,4 / −4,7 | 51 / 51 | 22 / 22 | 26 / 22 | −34 / −33 | −30,5 / −30,4 | 42 / 41 | 22 / 23 | 11 / 14 | −30 / −30 |
| A2 đỉnh 90 ngày | −22,2 / −16,3 | 51 / 52 | 43 / 40 | 20 / 18 | −35 / −31 | −29,9 / −33,8 | 43 / 43 | 47 / 51 | 10 / 10 | −31 / −32 |
| A3 thử lại sau 14 ngày | −24,4 / −11,9 | 53 / 53 | 18 / 18 | 26 / 26 | −35 / −34 | −30,2 / −35,0 | 41 / 42 | 20 / 20 | 12 / 13 | −31 / −30 |
| A3 thử lại sau 30 ngày | −22,9 / −3,4 | 51 / 54 | 27 / 26 | 24 / 22 | −32 / −34 | −30,5 / −30,1 | 42 / 40 | 30 / 30 | 11 / 11 | −31 / −30 |
| A4 ngưỡng 25% | −6,9 / +8,6 | 46 / 45 | 64 / 53 | 8 / 9 | −27 / −31 | −26,9 / −30,0 | 39 / 40 | 14 / 15 | 10 / 10 | −28 / −30 |

**Hạn 60, phủ 30**

| luật | 2024–25: lãi % | sụt % | khoá % | số lần khoá | quý tệ % | 2026: lãi % | sụt % | khoá % | số lần khoá | quý tệ % |
|---|---|---|---|---|---|---|---|---|---|---|
| **A0 hiện tại** | +19,8 / +21,1 | 34 / 32 | 50 / 48 | 12 / 9 | −21 / −22 | −16,7 / −16,8 | 28 / 28 | 90 / 90 | 4 / 4 | −17 / −18 |
| A1 không cầu dao | +30,5 / +58,3 | 41 / 42 | 0 | 0 | −26 / −25 | −26,7 / −24,1 | 33 / 31 | 0 | 0 | −22 / −23 |
| A2 đỉnh 30 ngày | +33,7 / +65,2 | 42 / 38 | 10 / 11 | 20 / 15 | −27 / −26 | −26,4 / −24,2 | 31 / 31 | 15 / 16 | 7 / 8 | −22 / −22 |
| A2 đỉnh 90 ngày | +16,5 / +26,9 | 40 / 37 | 26 / 22 | 17 / 16 | −27 / −23 | −26,7 / −26,5 | 30 / 30 | 34 / 35 | 7 / 7 | −22 / −22 |
| A3 thử lại sau 14 ngày | +35,9 / +46,7 | 43 / 48 | 11 / 10 | 24 / 20 | −27 / −32 | −26,4 / −21,5 | 33 / 31 | 12 / 11 | 9 / 8 | −23 / −23 |
| A3 thử lại sau 30 ngày | +29,7 / +62,5 | 42 / 41 | 13 / 13 | 20 / 18 | −28 / −27 | −23,5 / −24,1 | 29 / 31 | 20 / 19 | 8 / 8 | −20 / −23 |
| A4 ngưỡng 25% | +13,1 / +36,9 | 36 / 35 | 46 / 46 | 4 / 4 | −27 / −24 | −23,6 / −23,5 | 30 / 30 | 14 / 15 | 6 / 8 | −22 / −22 |

**A0 trừ A1**, trung bình ghép cặp, KTC95 theo seed (điểm; sụt âm = A0 sụt ít hơn):

| | lãi, bi quan | lãi, lạc quan | sụt, bi quan | sụt, lạc quan |
|---|---|---|---|---|
| hạn 180, 2024–25 | +15,4 [+8,8; +21,9] | +13,4 [+3,8; +23,0] | −8,3 [−12,4; −4,3] | −12,8 [−18,0; −7,9] |
| hạn 180, 2026 | +10,4 [+6,4; +14,1] | +11,8 [+7,4; +16,4] | −7,6 [−10,8; −4,2] | −8,9 [−12,1; −5,8] |
| hạn 60, 2024–25 | −0,7 [−12,2; +12,2] | **−25,3 [−34,7; −16,1]** | −10,4 [−16,0; −6,0] | −7,3 [−11,1; −3,5] |
| hạn 60, 2026 | +7,1 [+3,3; +10,7] | +6,7 [+3,1; +10,5] | −5,0 [−7,2; −3,0] | −4,9 [−7,3; −2,8] |

**Trả lời một câu:** trong mô hình, cầu dao hiện tại bảo vệ vốn ở cả hai hạn và cả hai giai đoạn, không làm mất lãi trừ hạn 60 giai đoạn 2024–2025 (cận lạc quan, −25 điểm), và
**không luật thay thế nào vượt trội nó**: luật nào cũng sụt sâu hơn A0, ở mọi hạn, giai đoạn và cận.

Cần đọc kèm:
- KTC theo thời gian của lợi nhuận đều chứa 0. Lợi thế của A0 đến từ vài đợt giảm: khoá lần đầu 2024-04-13, và trong 2026 là 31-01 đến 05-02, rồi gần như đứng ngoài phần còn lại của một
  năm giảm. Nếu sau khi khoá mà altcoin tăng, cùng cơ chế đó sẽ làm mất lãi, như hạn 60 ở 2024–2025.
- Suy ra, chưa kiểm riêng: bốn luật A2, A3 gỡ khoá khi xu hướng giảm còn tiếp, rồi mua lại vào đợt giảm.
- Ở hạn 180 năm 2026, luật đỉnh 30 ngày khoá 22% số giờ mà kết quả **y hệt** không có cầu dao ở cả 40 lượt: lúc nó khoá thì sổ đã đầy, không còn phiên nào để chặn. Đúng điều đã xảy ra ở sổ cũ thật.
- Sổ cũ thật có cầu dao này nhưng nó không cứu gì, vì độ phủ 1 đã tiêu hết tiền trước. A0 chỉ có ích khi còn tiền mặt lúc nó khoá.

## 3. Phần B: có cấu hình nào sống sót?

Lưới 30 cấu hình; luật cầu dao thay thế là A2 đỉnh 30 ngày (điểm cao nhất ở 2024–2025; **không luật thay thế nào đạt ràng buộc sụt ≤ 40%**, nên dùng phương án lùi đã đăng ký). 29/30 đạt ràng buộc.

| cấu hình | 2024–25 bq / lq | sụt bq | seed lỗ bq | **2026 bq / lq** | sụt 2026 bq | seed lỗ bq | chênh tiền mặt 2026 bq, %/năm, KTC95 thời gian | kết luận |
|---|---|---|---|---|---|---|---|---|
| **1. phủ 60, hạn 14, A0** | +62,4 / +93,7 | 12 | 0% | **−6,7 / +2,0** | 13 | 85% | −5,9 [−19,6; +6,9] | **KHÔNG SỐNG SÓT** |
| **2. phủ 60, hạn 14, đỉnh 30 ngày** | +62,4 / +93,7 | 12 | 0% | **−5,7 / +2,0** | 13 | 85% | −6,6 [−21,6; +7,6] | **KHÔNG SỐNG SÓT** |
| **3. phủ 60, hạn 30, đỉnh 30 ngày** | +46,6 / +71,5 | 21 | 0% | **−17,3 / −14,9** | 22 | 95% | −19,1 [−46,9; +4,4] | **KHÔNG SỐNG SÓT** |
| mốc: đang chạy (30 / 180 / A0) | +3,0 / +11,2 | 43 | 40% | −19,2 / −16,8 | 32 | 100% | −11,9 [−72,9; +46,5] | không sống sót |
| mốc: phủ 30, hạn 60, A0 | +19,8 / +21,1 | 34 | 5% | −16,7 / −16,8 | 28 | 100% | −15,4 [−59,1; +15,1] | không sống sót |
| tiền mặt | 0 | 0 | | 0 | 0 | | | |
| giữ BTC | +107,3 | 32 | | −45,2 | 56 | | | |
| rổ top-100, cân ngày / 30 ngày | −86,9 / −79,3 | 92 | | −75,6 / −59,0 | 80 | | | |

Tất cả đều hơn giữ BTC trong 2026 và đều thua điều kiện (1) và (3). Số 1 và 2 gần như là một cấu hình: cầu dao hầu như không khoá ở hạn 14. Đừng đếm chúng là hai bằng chứng.

**So với cấu hình đang chạy**, phủ 60 hạn 14 (A0): 2024–2025 +58 [+47; +69] / +84 [+70; +97]; **2026 +11,7 [+7,9; +15,3] / +20,1 [+16,2; +24,1]**, sụt −20,3 / −22,8 điểm. KTC theo thời gian chứa 0.
Phủ 60 hạn 30 trong 2026: +0,3 [−4,6; +5,1] / +4,9 [−0,7; +10,0], tức **không khác**. Lợi thế ở 2026 vì vậy nằm ở hạn rất ngắn, không phải "ngắn hơn là tốt hơn" nói chung.

**Hạn 60 so với 180 (phủ 30, A0)**: 2024–2025 +22,9 [+16,6; +29,3] / +25,8 [+10,6; +39,8]; 2026 chỉ +0,6 [−2,2; +3,4] / +1,4 [−2,1; +4,9], sụt −5,0 / −5,4. Vì cầu dao khoá từ đầu tháng 2, hạn phiên
gần như hết tác dụng. Khuyến nghị "180 → 60" của báo cáo trước còn đúng chiều nhưng lợi ích trong một năm xấu nhỏ hơn đã nói.

**Phơi nhiễm (thêm sau).** Cấu hình 1 giữ trung bình 13% vốn trong coin, sổ đang chạy 43%. Tính trên mỗi 100% vốn trong coin, cận bi quan 2026, cấu hình 1 lỗ 57 còn sổ đang chạy lỗ 41: nó **không giỏi hơn,
chỉ đặt ít tiền hơn**. Ở cận lạc quan thì có giỏi hơn (+16 so với −36). So với rổ top-100 cùng tỉ trọng, mọi cấu hình đều hơn; báo cáo OOS đã giải thích vì sao chuẩn đó quá dễ.

### Từng năm (sổ mở lại $7.000 mỗi 1 tháng 1, tổng %, bi quan / lạc quan; không dùng để chọn)

| | 2024 | 2025 | 2026 |
|---|---|---|---|
| phủ 60, hạn 14, A0 | +37,9 / +49,1 | +15,0 / +25,1 | −6,7 / +2,0 |
| phủ 60, hạn 14, đỉnh 30 ngày | +37,9 / +49,1 | +15,0 / +25,1 | −5,7 / +2,0 |
| phủ 60, hạn 30, đỉnh 30 ngày | +42,6 / +49,8 | +3,8 / +17,4 | −17,3 / −14,9 |
| đang chạy: phủ 30, hạn 180, A0 | +4,8 / +13,8 | −29,6 / −28,0 | −19,2 / −16,8 |
| phủ 30, hạn 60, A0 | +68,2 / +84,9 | −28,8 / −23,8 | −16,7 / −16,8 |
| giữ BTC | +121,3 | −6,3 | −45,2 |

2024 là năm tốt nhất ở mọi dòng: kết quả phụ thuộc mạnh vào giai đoạn. Hai dòng hạn 14 dương trong 2025 và gần 0 trong 2026, nhưng 2025 thuộc giai đoạn đã dùng để chọn chúng.

## 4. Phần C: sổ đang chạy, và cách kiểm mô phỏng trong 4–8 tuần

**Tôi sẽ đổi gì:** hạn 180 → 14 và độ phủ 30 → 60, giữ cầu dao, trong vài ngày đầu của sổ. Nếu không đổi bây giờ thì để yên đủ 8 tuần; đổi giữa chừng làm hỏng phép đo. Nếu chỉ muốn một thay đổi đã được
thử nhiều hơn thì chọn hạn 60, chấp nhận lợi ích nhỏ. Tôi **không biết** hạn 14 với phủ 30 ra sao trong 2026: nó không được chọn nên không được chạy.

**Dự đoán cho cấu hình ĐANG CHẠY** (phủ 30, hạn 180), từ 12 ngày mở sổ trong 2024–2026, 40 lượt mỗi ngày. Ngày 28 ≈ 2027-01-20, ngày 56 ≈ 2027-02-17. Khoảng 5–95%:

| số trên scoreboard | ngày 28: giữa [khoảng] | ngày 56: giữa [khoảng] | vỡ dự đoán nếu |
|---|---|---|---|
| phiên đang mở | 13 [7; 18] | 10 [6; 15] | **> 20 bất kỳ ngày nào** (chưa lượt nào vượt 20) |
| phiên đóng vì hết hạn | 0 | 0 | > 0 (hạn đã bị đổi) |
| vốn đã dùng (giá gốc) | $2.660 [$910; $7.030] | $4.220 [$1.900; $7.210] | |
| tiền mặt / vốn | 65% [1; 88] | 50% [0; 77] | |
| phiên mở > 30 ngày | 0% | 31% [0; 100] | |
| tổng phiên đã mở | 60 [27; 180] | 88 [28; 408] | < 27 ở ngày 28 = cổng thật chặt hơn mô phỏng |
| lợi nhuận | +1,7% [−13,0; +8,5] | +1,1% [−26,7; +24,9] | ngoài khoảng dưới đây |
| đã từng bị khoá | 26% số lượt | 42% số lượt | |

**Phép kiểm chặt nhất (thêm sau): so với BTC trên scoreboard.** Ngày 28, lợi nhuận sổ ≈ **0,28 × lợi nhuận BTC**, sai số khoảng ±8 điểm. Ngày 56 ≈ **0,36 × BTC − 0,4**, ±18 điểm.
Ví dụ BTC −20% sau 28 ngày thì sổ phải quanh −6%, trong [−14; +2]. Rơi dưới khoảng này là mô phỏng còn lạc quan; ở trên là cổng chọn coin có thể có ích. Quy tắc này chỉ dựa trên 12 điểm.

**Khoảng trên rộng vì nó phụ thuộc thị trường, không phải may rủi chọn coin.** Trung vị ngày 56 theo ngày mở sổ: 2024-10-23 +25%, 2024-01-23 +17%, 2025-01-23 −17%, 2025-10-23 −17%, 2026-10-23 −22%; bảy
ngày còn lại từ −7% đến +8%. Ngày khoá đầu tiên cũng vậy: trong 56 ngày, 0% số lượt bị khoá ở 5 ngày mở sổ, 5–60% ở 3 ngày, 95–100% ở 4 ngày (trung vị ngày 12, 14, 14 và 30).

**Dấu hiệu sớm:** vốn đã dùng tăng nhanh là tin xấu (tương quan với lợi nhuận khoảng −0,8). Lượt nào còn dưới 10% tiền mặt ở ngày 28 thì lỗ trung vị 13%.
Tuần đầu mô phỏng có 12–18 phiên mở; sổ cũ thật, cùng độ phủ 30 nhưng dự phòng ~25%, có 15.

**Tám tuần này không thể chứng minh chiến lược có lãi**, kể cả khi sổ tăng; nó chỉ kiểm được mô phỏng có đáng tin không.

## 5. Cảnh báo

- **Một lịch sử giá.** 2026 là một năm giảm duy nhất. Bài thử này khó cho chiến lược chỉ mua; "không sống sót" không có nghĩa là lỗ mãi mãi, mà là không có bằng chứng nó kiếm được tiền.
- **2026 không hoàn toàn sạch**: hạn 180/90/60/30 đã được xem trên 2026 bằng engine gốc; nên việc lưới nghiêng về hạn ngắn không phải là phát hiện độc lập. Độ phủ 60, hạn 14 và mọi luật A2–A4 là mới.
- **Chọn 3 trên 30** làm số 2024–2025 đẹp hơn thật. Hạn 14 nằm ở mép lưới; chưa biết ngắn hơn nữa ra sao.
- **Hạn 14 nhạy với giả định**: khoảng 100 lệnh bán hết hạn mỗi năm, nên trượt giá cao hơn 0,30% khứ hồi có thể ăn mất lợi thế (chưa đo). Kết quả đổi dấu giữa hai cận.
- Vào lệnh ngẫu nhiên trong top-100; không có RSI 60. App nghỉ 24 giờ sau khi một coin hết hạn, mô phỏng thì không; điều này đáng kể hơn ở hạn 14.
- Coin huỷ niêm yết có trong mẫu và được bán ở giá đóng cuối; thực tế có thể tệ hơn. Cầu dao mô phỏng chỉ có nhánh sụt vốn, không có nhánh lỗ ngày và chuỗi lỗ.
- Mô phỏng còn lạc quan khoảng 4–5 điểm mỗi quý so với sổ thật (đo trên một sổ).

**Không cắt gì.** Đủ 20 seed, hai cận, mọi luật, đủ 12 ngày. Các phép "thêm sau" (phơi nhiễm, 60−180 không cầu dao, hệ số theo BTC/rổ, tương quan với vốn đã dùng) viết sau khi thấy 2026 và không quyết định gì.

## Tái lập

```
python docs/frontier-2026-12-24/verify.py                                   # ~1 phút: 32/32 số của báo cáo hiệu chuẩn, 18/18 so engine gốc
python docs/frontier-2026-12-24/frontier_run.py --stage partA               # ~4 phút, 2 tiến trình
python docs/frontier-2026-12-24/analyze.py alternative
python docs/frontier-2026-12-24/frontier_run.py --stage grid                # ~8 phút
python docs/frontier-2026-12-24/analyze.py select
python docs/frontier-2026-12-24/frontier_run.py --stage holdout,years,starts   # từ chối chạy nếu selection.json chưa commit
python docs/frontier-2026-12-24/analyze.py final > docs/frontier-2026-12-24/tables.txt
```

Cần `/tmp/oos/market.db` và `universe.npz` của báo cáo OOS. Thứ tự commit: `f37648c` đăng ký → `7a94e77` lựa chọn (chưa có lượt nào của 2026) → `73b3c58` kết quả 2026.
`tables.txt` có đủ 30 dòng lưới và mọi KTC; tên cấu hình là `c<độ phủ>_d<hạn>_<luật>`.
