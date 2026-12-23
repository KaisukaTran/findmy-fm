# Vì sao mô phỏng lạc quan hơn sổ thật? Hiệu chuẩn lại trên sổ cũ (2026-12-24)

Tiếp theo [oos-2026-12-23](../oos-2026-12-23/report.md), mục Q3. Sổ cũ: $7.000, 276 phiên, 2026-09-21 → 12-23. Không sửa `app/`, không sửa engine.

## Tóm tắt

- **Đã giải thích được khoảng hở.** Engine không sai: cho nó chạy đúng 272 phiên thật, nó ra −49,3% / −48,5%, sổ thật là −47,8%.
- **Nguyên nhân lớn nhất: nghiên cứu chạy sai cấu hình sổ cũ.** Độ phủ thật là 30% trong tuần đầu (không phải 1%), và hạn phiên đã đổi từ 60 sang 180 ngày hôm 01-11. Hai điểm này chiếm 15 trên 19,5 điểm.
- Phần còn lại, 3–5 điểm, là coin: scanner **không** chọn tốt hơn ngẫu nhiên, và có dấu hiệu yếu là hơi tệ hơn.
- **Hạn 60 tốt hơn 180 vẫn đứng vững** (+9 đến +12 điểm trong 4,7 tháng). Khuyến nghị đổi về 60 không thay đổi.
- **"Độ phủ 30 tốt hơn 1" còn đúng chiều nhưng không chắc**: đổi một giả định về nhịp mở phiên là đảo dấu ở cận lạc quan.
- Khoản lỗ −49% là thật, không phải lỗi định giá. Sổ hết tiền mặt ngày 13-10 rồi nằm im chịu lỗ 10 tuần.
- **Cầu dao không cứu gì ở sổ cũ**: phiên cuối mở ngày 06-10, cầu dao đóng lần đầu ngày 15-10.
- Vẫn **chưa đưa tiền thật**: mô phỏng đáng tin hơn không làm chiến lược có lãi.

## 1. Khoảng hở nằm ở đâu

Mốc so sánh là vốn thật lúc 2026-12-23 00:00 UTC, cùng thời điểm mô phỏng chốt giá: **−49,1%** (con số −49,4% là của 16 giờ sau).
Bản gốc: trung bình 60 seed −29,8% (bi quan) / −29,5% (lạc quan). Hở 19,3 / 19,6 điểm.

| cơ chế | điểm giải thích (bq / lq) | bằng chứng | mức chắc |
|---|---|---|---|
| **Cấu hình thật theo thời gian, gồm hạn 60→180** | **15,1 / 14,8** | chạy lại 60 seed ghép cặp | đã kiểm |
| … riêng hạn 180 (thêm trước / thêm sau) | 11,3 / 1,0; trung bình ~6 | hai thứ tự đều đã chạy | đã kiểm, phụ thuộc thứ tự |
| … riêng độ phủ, dự phòng, sàn tiền, trail (thêm trước / sau) | 14,0 / 3,6; trung bình ~9 | như trên | đã kiểm, phụ thuộc thứ tự |
| Trần phiên động, nhịp mở phiên thật, neo lại rung | −0,7 / +0,8 | b2→b6 trong `tables.txt` | đã kiểm: ≈ 0 |
| Coin mà scanner chọn | 5,2 / 3,2 | 200 sổ giả cùng lịch mở, khác coin | đã kiểm; ý nghĩa thống kê ở ranh giới |
| Engine lệch so với khớp lệnh thật | −1,5 / −0,7 | chạy lại từng phiên | đã kiểm |
| Định giá, coin mất giá | ≈ 0 (±1) | định giá lại bằng nến 1h | đã kiểm |
| Còn lại | 1,2 / 1,5 | hiệu số | suy ra |

**Vì sao hai cơ chế đầu dính vào nhau.** Bản gốc đặt độ phủ 1% ngay từ ngày đầu nên cuối tuần đầu đã giữ 63 phiên (sổ thật: 15). Các phiên đó hết hạn
60 ngày vào 20–29/11, và mô phỏng thành toàn tiền mặt **trước cú sập 04–06/12**. Sổ thật mở dồn 28-09 → 06-10; nếu vẫn giữ hạn 60 thì các phiên đó
hết hạn 27-11 → 05-12, đúng lúc sập. Vì vậy chỉ cần sửa một trong hai là đã mất phần lớn lợi thế giả. Nói gọn: bản gốc thoát nạn nhờ trùng ngày,
không phải nhờ luật.

| ngày (23:00) | sổ thật: vốn / giá gốc / số phiên | bản gốc (bq) | bản hiệu chuẩn b5 (bq) |
|---|---|---|---|
| 09-27 | 7.078 / 473 / 15 | 7.464 / 3.165 / 63 | 7.045 / 274 / 7 |
| 10-13 | 6.860 / 7.568 / 63 | 7.207 / 7.822 / 29 | 6.933 / 7.527 / 44 |
| 11-19 | 4.660 / 7.649 / 51 | 5.062 / 8.023 / 24 | 4.742 / 7.645 / 38 |
| 11-30 | 4.318 / 7.649 / 51 | **4.917 / 0 / 0** | 4.555 / 7.650 / 37 |
| 12-22 | 3.606 / 7.646 / 50 | 4.898 / 0 / 0 | 3.901 / 7.616 / 37 |

**Sau hiệu chuẩn (b5)**: trung vị −44,3% / −45,0%, khoảng 5–95% [−49,7; −39,8] / [−49,6; −39,8]. Sổ thật nằm trong cả hai khoảng, sát mép dưới.
Cầu dao đóng lần đầu trung vị 18-10 (thật 15-10), lần cuối 29-10 (thật 29-10). Hiệu chuẩn này làm **sau khi** đã biết đáp án; nó chưa được
thử trên một sổ thứ hai.

## 2. Từng phép thử

**Chạy lại từng phiên thật (phép quyết định).** 272 phiên có nến, cùng coin, giờ mở, giá vào, vốn sóng đầu; một ví $7.000 với sàn tiền thật.

| | lãi đã chốt | phiên mở: giá gốc | lỗ treo | tổng | cùng trạng thái cuối | cùng số rung |
|---|---|---|---|---|---|---|
| sổ thật | +$653 | $7.471 | −$4.000 | −47,8% | | |
| engine bi quan | +$595 | $7.429 | −$4.045 | −49,3% | 267/272 | 235/272 |
| engine lạc quan | +$612 | $7.446 | −$4.007 | −48,5% | 268/272 | 237/272 |
| engine, ép số rung như thật | +$615 | $7.449 | −$4.020 | −48,7% | 268/272 | 261/272 |

- Giá khớp rung lệch trung vị 0,0%, giờ chốt lời lệch trung vị nửa giờ. Phí, trượt giá và luật "chạm nến 1 phút" không phải nguyên nhân.
- **Đói tiền là thật và engine tái hiện được**: nếu tiền vô hạn, 272 phiên này cần 769 lần khớp (thật: 479) và mất hơn $10.000. Hết tiền đã *giảm* lỗ.
- Neo lại rung dưới giá thị trường đổi kết quả 0,3–0,6 điểm.
- LUNC, LUNA, WBTC, TON không có nến 1h trong kho; bốn phiên này giữ dòng tiền thật, không mô phỏng được.

**Coin.** 248/272 lần vào nằm trong top-100 của nghiên cứu. Coin đã vào so với trung bình vũ trụ cùng giờ: 3 ngày +0,1 điểm; 7 ngày −0,4; 30 ngày
+0,3 (KTC đều chứa 0); tới cuối kỳ **−2,5 [−5,2; −0,4]**. Trong 200 sổ giả, chỉ 3,5% / 8,5% tệ hơn bộ coin thật. Kết luận an toàn: cổng vào lệnh không
giúp gì; "có hại" mới chỉ là nghi vấn, vì đây là một giai đoạn và bốn khung thời gian đã được thử.

**Định giá.** Nhân lại số lượng từ fills với giá đóng nến 1h, 2.231 mốc: phần lệch bằng giá trị của LUNC và WBTC, dao động khoảng ±$60. Không có coin nào
bị tính $0. Số dư vị thế khớp với phiên và với fills.

**Kéo dài hạn 60→180 ngày 01-11 có đáng không?** Trên đúng các phiên thật, giữ hạn 60 (tối đa 5 phiên/ngày, không mở mới) cho −45,7% / −45,1%, tức việc
kéo dài làm mất khoảng 3,5 điểm (~$240). Với coin ngẫu nhiên cùng nhịp mở thì ngược lại, hạn 60 tệ hơn 2,6 điểm. Riêng ba tháng này không phân
định được 60 hay 180.

**Cầu dao.** 8 lần đóng, 7 lần mở: 15-10 (4 lần), 18-10, 24-10, 25-10, và 29-10 20:41 thì đóng hẳn. Không lần nào chặn được phiên mới: từ 07-10 mọi lượt
quét đã bị bỏ vì vượt ngân sách hoặc trần phiên động (74 xuống 38).

## 3. Dòng thời gian cấu hình thật

| thời điểm (UTC) | thay đổi | nguồn |
|---|---|---|
| 09-21 09:33 | bước 7%, 10 rung, sóng đầu 0,4% vốn ($28 cho cả 276 phiên), khoá sâu 4 rung; độ phủ 30, dự phòng ~25%, sàn tiền $1.400, trail 3%, trần 80 phiên | runtime_config, tham số từng lượt quét, lý do bỏ quét |
| 09-22 06:56 | trail sau chốt lời 3% → 0 | runtime_config |
| 09-22 14:10 → 09-23 03:57 | app không chạy 13,8 giờ | khoảng trống nhật ký |
| 09-28 10:20 | độ phủ 30 → 1; mở 56 phiên trong ngày | `kss_settings_set` |
| 10-04 10:31 / 10:51 | dự phòng → 10%; trần phiên 80 → 150, thêm trần động theo vốn | runtime_config, `skipped_cap` |
| 10-06 22:30 | phiên cuối cùng được mở | kss_sessions |
| 10-10 09:03 | sàn tiền → 0; tiền mặt về $0 ngày 13-10 | `kss_settings_set` |
| 10-11 07:21 | cổng RSI 60 (không tác dụng: không còn phiên mới) | `kss_settings_set` |
| 10-15 → 10-29 | cầu dao đóng/mở, đóng hẳn 29-10 20:41 | `circuit` |
| 11-01 07:26 | hạn 60 → 180, kéo dài 52 phiên | `deadline_extended` |
| 11-09 01:15 → 09:45 | app không chạy 8,5 giờ | nhật ký |
| 12-02 10:22 | lần khớp cuối; còn $8,58, dưới mức lệnh tối thiểu $10 | fills |

Dự phòng 24,8% (thay vì "25%" làm tròn trong nhật ký) lấy từ chú thích trong mã nghiên cứu, không có trong DB.
**Chưa phiên nào của sổ cũ từng hết hạn 60 ngày.** Lý do "60 đã chạy thật ở sổ cũ" trong báo cáo OOS mục 4 là sai và cần bỏ.

## 4. Hai so sánh chính có còn đúng?

OOS 2026-08-01 → 12-22, sổ mở mới, 20 seed ghép cặp, chênh lệch tổng lợi nhuận (điểm), KTC95 theo seed. Bản hiệu chuẩn chính (chốt trước khi chạy nó, nhưng
sau khi đã thấy các biến thể 20 phiên/giờ): trần phiên động, rung ≥ 50% mới khớp, tối đa 5 phiên hết hạn/24 giờ, neo lại rung, rung đã trôi qua phải chờ giá quay lại, 40 phiên mới/ngày, có cầu dao.

| A − B | bản gốc bq / lq | hiệu chuẩn chính bq / lq | 8 biến thể (thấp nhất … cao nhất) |
|---|---|---|---|
| **hạn 60 − 180** (phủ 30) | +10,4 / +11,4 | **+8,7 [+5,6; +11,4] / +12,3 [+9,1; +15,7]** | +8,7 … +15,3, KTC luôn loại 0 |
| phủ 30 − 1 (hạn 60) | +13,9 / +3,3 | +7,1 [+3,3; +11,2] / +3,0 [−2,1; +8,1] | **−9,9 … +19,5** |
| phủ 30 − 1 (hạn 180) | +6,3 / +5,1 | +12,5 [+8,2; +17,2] / +6,1 [+0,3; +11,8] | **−4,8** … +12,5 |

- **Hạn 60 hơn 180: sống sót**, cả dấu lẫn độ lớn.
- **Phủ 30 hơn 1: không vững.** Dấu còn ở bản chính, nhưng đảo ở cận lạc quan khi cho mở 20 phiên/giờ thay vì 40/ngày, và ở vài biến thể hạn 60 có cầu dao.
  Sổ cũ không phân biệt được hai giả định nhịp này (chênh 0,2–0,4 điểm). Phần ổn định hơn là rủi ro: phủ 30 sụt vốn 21% / 21% so với 37% / 36% (hạn 60),
  36% / 37% so với 53% / 50% (hạn 180).
- Mức lợi nhuận hiệu chuẩn chính: sổ mới (hạn 180) −18,7% / −21,1%; hạn 60 −11,0% / −8,8%. **Vẫn lỗ cả hai.**
- KTC chỉ tính may rủi chọn coin. May rủi thị trường (một đợt giảm duy nhất) lớn hơn nhiều và không nằm trong bảng.

## 5. Nên tin nghiên cứu tới đâu

- Câu "mô phỏng lạc quan 17–20 điểm" **nên rút lại**: đó là sai cấu hình đầu vào, không phải sai engine. Sai số còn lại khoảng 4–5 điểm trong ba tháng, chiều lạc quan.
- Mọi kết quả của `new180`, `new60`… ở báo cáo OOS không dùng lịch sử sổ cũ nên không phải sửa vì lỗi này. Các mức "cả kỳ" ba năm **chưa** được chạy lại.
- Không tìm thấy lỗi engine, nên không có bản vá hay test mới, và không kết luận nào của các nghiên cứu trước đổi vì engine.
- Bài học: kết quả ba tháng phụ thuộc mạnh vào *ngày mở phiên*. Một cửa sổ ngắn có thể đổi 14 điểm chỉ vì lịch hết hạn.

**Với sổ mới (phủ 30, hạn 180, từ 2026-12-23 17:00 UTC):**

1. Đổi hạn về 60 vẫn là việc nên làm. Lý do là OOS và ba năm dữ liệu, không phải kinh nghiệm sổ cũ.
2. Giữ độ phủ 30: sụt vốn nhỏ hơn rõ. Đừng hạ về 1 để "dùng hết tiền": sổ cũ hạ ngày 28-09 và hết tiền sau 15 ngày.
3. Theo dõi **tỉ lệ tiền mặt**, không chỉ cầu dao. Ở sổ cũ, lúc cầu dao đóng thì tiền đã hết hai ngày.
4. Không kỳ vọng cổng vào lệnh tạo lợi thế.

## 6. Bất thường trong dữ liệu sổ cũ

- **Rung khớp dưới giá đặt khi giá đã trôi qua** (`auto-approver`): 35 rung, 07-10 → 02-12, lợi cho sổ giấy khoảng $109 (1,6 điểm). Nặng nhất: phiên 51 WLFI 12-02,
  đặt 0,0508, khớp 0,0137. Mã hiện tại (`auto_approve_by_policy`) đã chặn; tôi đọc mã, không chạy thử.
- **TON, phiên 10**: mua 09-21 09:49, trong khi nến TONUSDT của Binance dừng từ 2026-06-30. Đã sửa ở commit 341e323.
- Phiên 9 LUNC, 33 LUNA, 38 WBTC mở trước khi asset guard tải lần đầu (09-21 12:45); LUNC và WBTC giữ tới cuối.
- Phiên 27 ETC và 29 ZRO chốt lời cao hơn giá đặt 3,4% / 11,2% ngay sau lần app ngừng 13,8 giờ (09-23 03:57). Vài đô.
- Ba lần chốt lời ảo (phiên 45, 115, 246) đã được sửa tay ngày 12-10. Phiên 115 (2Z) vì thế trễ rung và là chênh lệch lớn nhất giữa engine và sổ thật.

## 7. Chưa giải thích được

- Khoảng 1–1,5 điểm tổng, và vì sao mô phỏng ngẫu nhiên giữ 37–38 phiên sâu hơn thay vì 50 phiên nông.
- Coin thật kém ngẫu nhiên 3–5 điểm: do cổng chọn hay do xui, chưa phân biệt được.
- Trượt giá thật trên sàn: cả sổ giấy lẫn mô phỏng đều không đo được.

## Tái lập

```
python docs/calibration-2026-12-24/replay.py --book old.db --market market.db --out docs/calibration-2026-12-24/replay.json
python docs/calibration-2026-12-24/calib_run.py --db market.db --book old.db --work /tmp/calib --plan book --seeds 60   # ~25 phút
python docs/calibration-2026-12-24/calib_run.py --db market.db --book old.db --work /tmp/calib --plan oos --seeds 20    # ~60 phút
python docs/calibration-2026-12-24/selection.py --book old.db --market market.db --universe /tmp/calib/universe.npz --out docs/calibration-2026-12-24/selection.json
python docs/calibration-2026-12-24/analyze.py --book old.db --work /tmp/calib > docs/calibration-2026-12-24/tables.txt
```

`old.db` = bản sao sổ cũ (riêng tư, không commit; đã dùng `/tmp/oldbook/old.db`). `market.db` = kho nến của báo cáo OOS (`/tmp/oos/market.db`). Cả hai chỉ mở đọc.
Kiểm tra: `b0_study` và 5 cấu hình OOS gốc cho lợi nhuận **y hệt** `docs/oos-2026-12-23/results.json` ở cả 240 lượt đối chiếu.
