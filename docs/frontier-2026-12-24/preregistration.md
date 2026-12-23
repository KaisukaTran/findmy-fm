# Đăng ký trước: luật gỡ cầu dao và "có cấu hình nào sống sót?" (viết và commit TRƯỚC khi chạy, 2026-12-24)

Runner: `frontier_run.py`; kiểm tra: `verify.py`; thống kê: `analyze.py` (viết sau, chỉ được tính những gì ghi ở đây; phép đo thêm sau sẽ
ghi rõ "thêm sau"). Không đổi luật sau khi thấy kết quả.

## Đã chạy gì trước khi viết

Chỉ `verify.py`: (a) 32 lượt tái tạo số ĐÃ công bố của báo cáo hiệu chuẩn (2026-08→12, hạn 180/60, có và không cầu dao), khớp 32/32;
(b) 18 lượt trên 2024-01→06, 1 seed, so với engine gốc, khớp từng cent 18/18. Tôi đã nhìn thấy NAV cuối của 18 lượt (b). Không gì khác.

## Phần kiểm định cuối (2026) sạch tới đâu? KHÔNG sạch hoàn toàn

- Đã thấy trên 2026 (cấu hình sổ mới, engine gốc, không cầu dao): hạn 180 / 90 / 60 / 30 = −28 / −39 / −23 / −25 (bi quan), −25 / −36 / −20 / −14 (lạc quan).
- Đã thấy trên 2026-08→12: bốn hạn đó, có và không cầu dao; độ phủ 30 so với 1; bản hiệu chuẩn hạn 180 (−18,7 / −21,1) và 60 (−11,0 / −8,8).
- Đã thấy cả kỳ 2024→2026: cầu dao A0 khoá 65–86% số giờ; hạn ngắn hơn thì lỗ ít hơn. Lưới dưới đây nghiêng về hạn ngắn MỘT PHẦN vì đã biết điều đó.
- Đã biết: 2026 BTC −45%, rổ top-100 −76%. Đây là bài thử khó. Một chiến lược chỉ mua khó có lãi trong năm như vậy.
- Mới, chưa thấy trên 2026: luật gỡ cầu dao A2/A3/A4; hạn 14, 21, 45; độ phủ 60, 100; mọi mức của bản hiệu chuẩn trên cả năm 2026.
- 2024–2025 cũng đã được các báo cáo trước xem; nó chỉ là giai đoạn CHỌN.

## Mô hình

"Bản hiệu chuẩn chính" của `calibration-2026-12-24` (`dd+cap+k7+dl5+anchor+fresh`, 40 phiên mới/ngày), import nguyên. Sổ $7.000; mọi tham số khác như sổ
mới. RSI ≤ 60 không mô hình. Vào lệnh ngẫu nhiên trong top-100 tại thời điểm đó, kể cả coin đã huỷ niêm yết. 20 seed ghép cặp (0–19), hai cận trong nến.
**Chọn**: 2024-01-01 → 2025-12-31. **Kiểm định cuối**: 2026-01-01 → 2026-12-22, sổ mở mới $7.000 ngày 2026-01-01. Không chạy cấu hình nào trên 2026 trước khi
`selection.json` được commit (runner tự từ chối).

## Thước đo và thống kê

Tổng lợi nhuận; sụt tối đa (NAV cuối ngày, gồm vốn đầu); % giờ bị khoá; số lần khoá; quý lịch tệ nhất. Báo trung vị 20 seed và tỉ lệ seed lỗ.
KTC95 theo seed: bootstrap 10.000 lần trên chênh cùng seed. KTC95 theo thời gian: bootstrap khối vòng 20 ngày, 10.000 lần, trên chuỗi lợi nhuận ngày trung bình 20 seed.

## Phần A: cầu dao (độ phủ 30; hạn 180 và hạn 60)

A0 luật hiện tại (đỉnh mọi thời, khoá > 15%, gỡ ≤ 13%) · A1 không cầu dao · A2n30, A2n90 đỉnh trong 30/90 ngày gần nhất · A3f14, A3f30 khoá liên tục đủ 14/30 ngày thì
đặt đỉnh = vốn hiện tại (nên được gỡ) · A4 như A0 nhưng 25% / 23%. Tất cả 14 cấu hình chạy trên cả hai giai đoạn (2026 chỉ sau khi đã commit lựa chọn).

- **Cầu dao "bảo vệ vốn"** nếu sụt(A0) < sụt(A1), KTC theo seed loại 0, ở cả hai cận và cả hai giai đoạn. **"Tốn lợi nhuận"** nếu lợi nhuận(A0) < lợi nhuận(A1) theo
  cùng tiêu chuẩn. Kết quả khác nhau giữa hai giai đoạn thì nói thẳng là khác.
- **Một luật "vượt trội" A0** ở một hạn nếu chênh trung bình lợi nhuận ≥ 0 VÀ chênh sụt ≤ 0, ở cả hai giai đoạn, cả hai cận, và ít nhất một chênh khác 0.
- Mức bằng chứng: MẠNH = vượt trội ở cả hai hạn, KTC theo seed và theo thời gian (lợi nhuận) đều loại 0; VỪA = vượt trội ở cả hai hạn, KTC theo seed của lợi nhuận hoặc sụt
  loại 0 ở mỗi giai đoạn; YẾU = vượt trội chỉ về dấu, hoặc chỉ ở một hạn; KHÔNG CÓ = còn lại. Không luật nào vượt trội thì nói vậy.
- **Luật thay thế đưa vào phần B** ("best-on-selection"): trong A1…A4, trung bình (hạn 180, hạn 60) của trung vị lợi nhuận bi quan 2024–2025 cao nhất, trong số có trung vị
  sụt bi quan ≤ 40% ở cả hai hạn; không luật nào đạt thì bỏ điều kiện sụt. Bằng nhau thì lấy sụt nhỏ hơn.

## Phần B: lưới 30 cấu hình

hạn ∈ {14, 21, 30, 45, 60} × độ phủ ∈ {30, 60, 100} × cầu dao ∈ {A0, luật thay thế} = **30**.
**Luật chọn**: trung vị tổng lợi nhuận BI QUAN 2024–2025 cao nhất, với trung vị sụt bi quan ≤ 40% và < 50% seed lỗ (bi quan). Lấy 3 cấu hình đầu. Thiếu 3 thì bổ sung theo lợi nhuận
và ghi rõ "không đạt ràng buộc". Cận lạc quan được báo, không dùng để chọn.
Sau khi commit, chạy trên 2026 CHỈ 3 cấu hình đó, sổ mới (hạn 180, phủ 30, A0) và hạn 60 (phủ 30, A0), cộng 14 cấu hình của phần A.

**"SỐNG SÓT"** khi, trên 2026, cận bi quan: (1) trung vị lợi nhuận > 0; VÀ (2) lớn hơn giữ BTC; VÀ (3) KTC95 theo thời gian của chênh với tiền mặt nằm hẳn trên 0.
Thiếu một điều là "KHÔNG SỐNG SÓT". Chuẩn so sánh: tiền mặt 0%, giữ BTC, rổ top-100 tại thời điểm (cân hằng ngày và 30 ngày) của báo cáo OOS.
Biết trước: chọn 3 trên 30 thổi phồng số của giai đoạn chọn; số 2026 mới là số đáng đọc. Một cấu hình sống sót vẫn chỉ là một năm của một lịch sử giá.

Báo thêm, không dùng để chọn: lợi nhuận từng năm (sổ mở lại mỗi 1 tháng 1: 2024, 2025, 2026) của 3 cấu hình và hai mốc.

## Phần C: con số kiểm được cho sổ đang chạy

Sổ mới (phủ 30, hạn 180, A0) mở vào 12 ngày: ngày 23 của tháng 1, 4, 7, 10 các năm 2024–2026, chạy 56 ngày. Báo khoảng 5–95% ở ngày 28 và 56 của: phiên mở, vốn đã dùng, tiền mặt, tỉ lệ phiên
> 30 ngày, lợi nhuận, số phiên chốt lời; và phân bố ngày bị khoá đầu tiên. Khoảng gộp 12 ngày × 20 seed × hai cận; báo riêng độ trải giữa các ngày.

## Báo cáo dù kết quả ra sao

Mọi cấu hình phần A ở cả hai giai đoạn; cả 30 dòng lưới; hiệu số giữa giai đoạn chọn và 2026 của 3 cấu hình; điều gì đã bị cắt.
Thứ tự cắt nếu hết giờ: phần C → A2n90 → A3f30. Không cắt seed, cận bi quan, hay thứ tự commit.
