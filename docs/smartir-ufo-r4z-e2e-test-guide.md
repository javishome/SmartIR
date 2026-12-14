# Hướng dẫn Test E2E hoàn chỉnh: UFO-R4Z + Zigbee2MQTT Dev + SmartIR (Matching & Phản hồi)

Tài liệu hướng dẫn từng bước thực hành kiểm thử **từ đầu đến cuối (End-to-End)** chu trình: cài đặt SmartIR qua HACS → kết nối **UFO-R4Z** vào **Zigbee2MQTT bản dev (`>= 2.14.3`)** → thêm điều hòa trong Home Assistant bằng **matching remote thật** → tạo **verified overlay** → kiểm thử đầy đủ **phát lệnh (TX), nhận phản hồi (RX), chống tự thu lại (`self-echo`), bấm liên tiếp và tạm dừng cho HC Tool**.

> **Nguyên tắc an toàn trước khi test:**
> - Không dùng YAML (`climate: - platform: smartir`) cho thiết bị UFO-R4Z đang test; cấu hình hoàn toàn qua giao diện HA (UI Config Flow).
> - Không chạy song song automation, Node-RED hoặc script khác tự gửi `learn_ir_code` vào cùng topic MQTT của UFO-R4Z.
> - Nếu test ở nơi có điều hòa thật, đảm bảo dàn lạnh đang có người quan sát để kiểm tra tiếng bíp và trạng thái thực tế.

---

## Phần 0 — Chuẩn bị môi trường & Kiểm tra điều kiện tiên quyết

Trước khi bắt đầu, xác nhận trên bộ JAVIS HC (`<IP_HC>`) đã đạt đủ 4 điều kiện sau:

| Thành phần | Yêu cầu bắt buộc | Cách kiểm tra nhanh |
|---|---|---|
| **Home Assistant Core** | `>= 2024.10.0` (hỗ trợ tới `2026.11+`) | **Settings → About** trên giao diện HA. |
| **MQTT Integration & Broker** | Đang chạy và kết nối ổn định (vd Mosquitto) | **Settings → Devices & services → MQTT** không báo lỗi kết nối. |
| **Zigbee2MQTT bản dev** | **`>= 2.14.3`** (`ZHC >= 26.125.0`) | Mở giao diện add-on **Zigbee2MQTT Dev → Settings → About** kiểm tra phiên bản Z2M & `zigbee-herdsman-converters`. **Không dùng bản `2.14.1` cũ** vì thiếu `learned_ir_timings` và `ir_emitter`. |
| **Đồng bộ giờ (NTP)** | HA và Z2M lệch nhau `< 5 giây` | Kiểm tra giờ hệ thống trên HC (SmartIR tự loại bỏ gói RX lệch quá 5 giây so với giờ HA). |

### Đặt vị trí UFO-R4Z khi test
- Đặt **UFO-R4Z** cách dàn lạnh điều hòa ở khoảng thông thoáng, không bị che khuất, tránh nắng gắt chiếu thẳng vào mắt thu.
- Khi dùng **remote vật lý** bấm về phía UFO-R4Z để matching hoặc test RX: giữ khoảng cách **`0,5 – 2 m`** (tránh dí sát `< 20 cm` gây bão hòa mắt thu IR).

---

## Phần 1 — Cài đặt JAVIS SmartIR (`v2026.12.0-beta.1`) qua HACS

1. Mở **HACS → Integrations** trên Home Assistant.
2. Nếu chưa có repository `https://github.com/javishome/SmartIR`, bấm menu góc trên phải **`⋮` → Custom repositories** → dán URL `https://github.com/javishome/SmartIR`, Category chọn **Integration** → **Add**.
3. Tìm và mở thẻ **SmartIR**:
   - Nếu đang test bản beta, bấm **`⋮` → Redownload** (hoặc **Update information**), bật **Show beta versions**, chọn phiên bản **`v2026.12.0-beta.1`** (HACS sẽ tải trực tiếp asset `smartir.zip` đã đóng gói sẵn 519 codebook trong `codes_builtin.zip`).
   - Nếu đang test bản phát hành chính thức mới hơn, chọn bản release mới nhất tương ứng.
4. Khi HACS tải xong, vào **Settings → System → Restart → Restart Home Assistant** để nạp bản integration mới.
5. Sau khi HA khởi động lại xong (`RUNNING`), kiểm tra **Settings → System → Logs** không có lỗi từ `custom_components.smartir`.

---

## Phần 2 — Kết nối UFO-R4Z vào Zigbee2MQTT Dev & Kiểm tra Converter

### 2.1. Bật External JS trên Zigbee2MQTT Dev
1. Mở giao diện **Zigbee2MQTT Dev**.
2. Vào **Settings → Advanced** → tìm mục **`Enable external JS`** (`advanced.enable_external_js`), tích bật **`true`** → bấm **Save**.
3. Khởi động lại add-on Zigbee2MQTT Dev nếu giao diện yêu cầu.

### 2.2. Pair UFO-R4Z vào mạng Zigbee
1. Bấm **Permit join (All)** trên Zigbee2MQTT Dev.
2. Nhấn giữ nút reset trên bộ **UFO-R4Z** cho tới khi đèn nháy chế độ ghép nối, chờ Z2M interview hoàn tất.
3. Mở trang chi tiết thiết bị vừa ghép:
   - Kiểm tra nhận đúng phần cứng Tuya UFO-R4Z (`modelID: TS1201`, `manufacturerName: _TZ3290_gnl5a6a5xvql7c2a`).
   - Ghi lại **Friendly name** (hoặc địa chỉ IEEE mặc định).
   - **MQTT base topic** chuẩn để điền vào SmartIR có dạng:
     ```text
     zigbee2mqtt/<ten_thiet_bi>
     ```
     *(Ví dụ: `zigbee2mqtt/0xb0e8e8fffe3b0dc6` — **tuyệt đối không** thêm `/set` hay `/` ở cuối.)*

### 2.3. Nạp External Converter `ufo-r4z-learn-stop.mjs`
1. Tải file **`ufo-r4z-learn-stop.mjs`** đính kèm ngay tại trang GitHub Release (`v2026.12.0-beta.1` trở lên) hoặc lấy từ [tools/z2m/ufo-r4z-learn-stop.mjs](../tools/z2m/ufo-r4z-learn-stop.mjs).
2. Trong Zigbee2MQTT Dev, vào **Settings → Dev console → External converters** *(lưu ý: Dev console ở thanh Settings chung, không phải Dev console trong trang thiết bị)*.
3. Tạo mới file tên chính xác là **`ufo-r4z-learn-stop.mjs`**, dán toàn bộ nội dung file vào và bấm **Save**.
4. Khởi động lại add-on **Zigbee2MQTT Dev**.

### 2.4. Kiểm tra xác nhận trên Z2M trước khi sang HA
1. Mở lại thiết bị UFO-R4Z → tab **About**:
   - `Definition source` phải là **`external`**.
   - `Description` hiển thị: **`Universal smart IR remote control (JAVIS G1 learn STOP + RX recovery)`**.
2. Mở tab **Exposes**, xác nhận có đủ **6 mục**:
   - `learn_ir_code`
   - `learned_ir_code`
   - `learned_ir_timings`
   - `ir_code_to_send`
   - `ir_emitter`
   - `auto_rearm_after_rx` (đang ở **`OFF`**)
3. **Test nhanh lệnh STOP ngay trên Z2M (khuyến nghị):**
   - Trong tab **Exposes**, bật `learn_ir_code` = **`ON`** → quan sát đèn học IR trên UFO-R4Z sáng.
   - Đợi 2 giây → bấm `learn_ir_code` = **`OFF`** → đèn học phải **tắt ngay lập tức**.
   - Chĩa remote điều hòa thật vào UFO-R4Z bấm 1 phím → kiểm tra `learned_ir_code` và `learned_ir_timings` **không** cập nhật thêm giá trị mới. *(Nếu vẫn cập nhật sau khi đã bấm OFF, kiểm tra lại Z2M đã dùng đúng external converter chưa.)*

---

## Phần 3 — Thêm điều hòa bằng Remote Matching & Tạo Verified Overlay trên HA

### 3.1. Bước 1–3: Chọn hãng và dùng remote thật để Matching (`shortlist`)
1. Trên Home Assistant, vào **Settings → Devices & services → + Add Integration → SmartIR**.
2. Ở menu đầu tiên, chọn **`Climate UFO-R4Z (thử nghiệm)`** *(tiếng Anh: `UFO-R4Z climate (experimental)`)*.
3. **Màn hình 1 — Chọn hãng điều hòa (`Brand` / `Hãng`):**
   - Chọn đúng hãng của dàn lạnh cần test (ví dụ `Daikin`, `Panasonic`, `Mitsubishi Heavy`, `Mitsubishi Electric`, `LG`, `Samsung`, `Gree`, `Midea`, `Toshiba`...) → bấm **Submit / Gửi**.
4. **Màn hình 2 — Nhận diện remote (`Identify remote` / `Nhận diện remote`):**
   - **MQTT base topic (không có /set):** nhập chính xác topic đã lấy ở Phần 2.2 (ví dụ `zigbee2mqtt/<ten_thiet_bi>`).
   - **Model remote hoặc điều hòa (không bắt buộc):** nhập mã in trên vỏ remote/dàn lạnh (ví dụ `RKX502A001B`) để lưu metadata nếu muốn.
   - Chuẩn bị sẵn remote thật trên tay → bấm **Submit / Gửi**.
   - **Ngay trong vòng 30 giây** (khi đèn học trên UFO-R4Z sáng), chĩa remote thật về phía UFO-R4Z cách ~1 m và **bấm dứt khoát 1 phím bất kỳ** (ví dụ nút Tăng hoặc Giảm nhiệt độ ở chế độ `Cool`).
   - *Kết quả mong đợi:* UI chuyển sang màn hình chọn mã, mô tả hiển thị kết quả matching (`candidate`, `ambiguous`, hoặc `unknown` nếu mẫu remote đó hơi khác timing thư viện) và thu hẹp danh sách mã tương ứng.
5. **Màn hình 3 — Chọn mã thư viện (`Choose library code` / `Chọn mã thư viện`):**
   - Chọn mã đầu tiên trong danh sách đề xuất (dạng `<device_code> — <models>`) → bấm **Submit / Gửi**.

### 3.2. Bước 4: Test phát IR thật (`TX`) & Học Verified Overlay (`Reference + Holdout`)
Tại màn hình **`Xem lại và thử` (`Review and test`)**:

1. **Điền thông tin cơ bản (để mặc định tối ưu cho lượt test đầu):**
   - **Tên (`Name`):** đặt tên dễ nhận biết (ví dụ `Dieu hoa Phong Test`).
   - **Bật phản hồi remote (`feedback`):** giữ mặc định hoặc bật `True` cùng **`Chế độ phản hồi` (`feedback_mode`) = `observe`** trước để khảo sát an toàn *(chú ý: chọn xong hết ở bước cuối trước khi `Save climate`)*.
   - Các tham số thời gian giữ mặc định Tầng 1: `tx_guard = 2.0`, `stop_wait = 0.5`, `rearm_delay = 0.0`, `converter_auto_rearm = False`.

2. **Kiểm tra phát IR thật tới dàn lạnh (làm đủ 4 phép thử TX):**
   - Ở mục **Thao tác (`Action`)**, lần lượt chọn và bấm **Submit** cho từng mục sau (chờ ~3 giây giữa mỗi lần bấm để hết `tx_guard`):
     1. **`Test a valid ON state`** → kiểm tra dàn lạnh thật kêu bíp, bật đúng chế độ/nhiệt độ hiển thị trên màn hình review.
     2. **`Test the lowest temperature`** → kiểm tra dàn lạnh nhận mức nhiệt thấp nhất (vd `16°C` hoặc `18°C`).
     3. **`Test the highest temperature`** → kiểm tra dàn lạnh nhận mức nhiệt cao nhất (vd `30°C`).
     4. **`Test OFF`** → kiểm tra dàn lạnh tắt hẳn.
   - *Nếu dàn lạnh không kêu bíp hoặc sai chế độ:* bấm mũi tên quay lại bước **Chọn mã thư viện** và thử mã tiếp theo trong shortlist.

3. **Tạo Verified Overlay từ remote thật (bắt buộc nếu muốn test chế độ `verified`):**
   - Chọn 1 trạng thái cần xác thực (ví dụ chạy lại **`Test a valid ON state`**, màn hình review sẽ ghi rõ trạng thái vừa test, ví dụ `cool/auto/24`).
   - Chỉnh remote vật lý thật về **đúng y hệt trạng thái đó** (`Cool`, quạt `Auto`, `24°C`). *(Mẹo: che tay trước mắt phát remote khi bấm chỉnh sẵn trên màn hình remote nếu không muốn dàn lạnh nhận nhầm trước lúc capture.)*
   - **Lần thu 1 (`Reference`):** ở mục `Action`, chọn **`Capture the remote once for the tested state`** → bấm **Submit** → trong 30 giây chĩa remote thật vào UFO-R4Z bấm gửi đúng trạng thái `cool/auto/24` đó.
     - *Mong đợi:* màn hình review giữ nguyên form và hiện thông báo `...: reference captured; press the same remote state once more.`
   - **Lần thu 2 (`Holdout verification`):** giữ nguyên trạng thái trên màn hình remote → chọn **`Capture the same remote state a second time`** → bấm **Submit** → bấm gửi lại lần nữa (nếu remote tắt mất trạng thái đó sau lần trước, chỉnh lại đúng trạng thái đó trước khi bấm về UFO-R4Z).
     - *Mong đợi:* màn hình báo `...: verified by two remote captures; save to create overlay.`
   - **Lưu thiết bị & ghi overlay:**
     - Kiểm tra lại `feedback_mode`: chọn **`observe`** (để làm Bước 4.3 trước) hoặc **`verified`** (nếu muốn áp thẳng).
     - Chọn **`Action` = `Save climate`** → bấm **Submit**.
   - **Xác minh file overlay đã được tạo:** trên HC kiểm tra tồn tại file `/config/javis_ir/feedback/climate/<device_code>.json` (chỉ có 1 file tương ứng với `<device_code>` vừa chọn).

---

## Phần 4 — Test hoàn chỉnh Chu trình Phát lệnh & Phản hồi

Mở song song 2 tab trên trình duyệt để quan sát theo thời gian thực:
- **Tab 1:** **Developer Tools → States** → lọc entity `climate.<ten_dieu_hoa>` vừa tạo.
- **Tab 2:** **Settings → Devices & services → SmartIR** (dùng để chuyển `feedback_mode` qua nút **Configure**).

### 4.1. Test TX từ HA & kiểm tra chống `self-echo`
1. Trên thẻ điều hòa HA (hoặc **Developer Tools → Actions**), thực hiện lần lượt:
   - Bật điều hòa ở chế độ `cool`, đặt `24°C`, quạt `auto`.
   - Đợi **3 giây** sau khi dàn lạnh kêu bíp, bấm đổi lên `26°C`, rồi đổi quạt `high`, rồi bấm `OFF`.
2. **Kiểm tra đạt chuẩn:**
   - Dàn lạnh đáp ứng đủ từng lệnh.
   - Trong `Developer Tools → States` của entity: `state_source` đổi thành **`ha_tx_optimistic`**.
   - Trong vòng `3–5 giây` sau mỗi lần HA phát IR, **`last_remote_rx` KHÔNG đổi** và trạng thái trên HA **không bị nhảy ngược** (xác nhận `tx_guard` + `learn_ir_code: OFF` chặn `self-echo` sạch).
   - Nếu bấm đổi nhiệt độ liên tục khi lệnh trước chưa hết `tx_guard` (`2s`), HA báo **`IR controller is busy or disconnected`** để tránh kẹt hàng đợi (không treo integration).

### 4.2. Test RX ở chế độ `observe` (Chẩn đoán không đổi thẻ Climate)
1. Vào **Settings → Devices & services → SmartIR → Configure** trên entry điều hòa vừa tạo, đặt **`Chế độ phản hồi` (`feedback_mode`) = `observe`**, bật `feedback = true` → **Submit**.
2. Kiểm tra trong **Developer Tools → States** rằng entity vừa reload xong (đèn học UFO-R4Z sẽ tự arm qua Z2M).
3. Cầm remote thật chỉnh từ từ qua vài mức khác nhau (ví dụ `24°C`, `25°C`, `OFF`), cách nhau `2 giây/lần` và chĩa vào UFO-R4Z.
4. **Kiểm tra đạt chuẩn:**
   - Thuộc tính **`smartir_feedback`** trên entity cập nhật ngay sau mỗi lần bấm (`received_at` mới, `source: candidate`, `status: matched` cho các trạng thái khớp thư viện).
   - **Trạng thái chính của thẻ `climate` (`state`, `temperature`, `fan_mode`) KHÔNG tự thay đổi** theo remote khi đang ở `observe` (an toàn đúng thiết kế).

### 4.3. Test RX ở chế độ `verified` (Đồng bộ 2 chiều thực tế)
1. Vào **Configure** của entry điều hòa, chuyển **`Chế độ phản hồi` (`feedback_mode`) = `verified`** → **Submit**.
2. Kiểm tra trên `Developer Tools → States`:
   - `smartir_feedback_verified_states >= 1`.
   - `feedback_paused: false`.
3. **Test trạng thái ĐÃ học overlay** (ví dụ `cool/auto/24` đã capture ở Phần 3.2):
   - Đặt tạm trên HA sang một trạng thái khác (vd `20°C` hoặc `OFF`, đợi 3s hết `tx_guard`).
   - Cầm remote thật bấm gửi đúng trạng thái `cool/auto/24` về phía UFO-R4Z.
   - **Kết quả mong đợi:** trong vòng ~`0,5 – 1,5 giây`, thẻ `climate` trên HA **tự nhảy đúng sang `cool` / `24°C` / `auto`**, thuộc tính **`state_source: remote_rx`**, **`last_remote_rx`** cập nhật timestamp UTC mới, **`smartir_feedback.source: verified`** — và **dàn lạnh không phát ngược thêm tiếng bíp nào từ HA** (0 reverse TX).
4. **Test trạng thái CHƯA có trong overlay** (ví dụ `cool/auto/25` nếu bạn mới capture `24°C`):
   - Bấm `25°C` trên remote thật về phía UFO-R4Z.
   - **Kết quả mong đợi:** `smartir_feedback` vẫn ghi nhận thông số chẩn đoán (`source: candidate`), nhưng **trạng thái chính của thẻ `climate` không bị ghi đè** bởi dữ liệu chưa verified (`state_source` không đổi sai).

### 4.4. Test bấm nhiều nhịp liên tiếp (`26°C → 18°C`) & Opt-in Tầng 2 (`converter_auto_rearm`)
1. Với các trạng thái đã verified (hoặc test bằng `smartir_feedback` ở chế độ `observe`), thử bấm giảm nhanh nhiều nấc trên remote thật (`26°C → 18°C`, mỗi nhịp ~`0,8–1,0 giây`):
   - **Điều hòa khung IR ngắn (`< 200` xung, vd Daikin `1000`, Mitsubishi `1692`):** dừng tay 1 giây ở nhiệt độ cuối `18°C`, kiểm tra HA bắt đúng nhịp cuối.
   - **Điều hòa khung IR dài (`400–580` xung, vd `1026`, `1129`):** bấm chậm khoảng `1,2–1,5 giây` ở 1–2 nhịp cuối để không rơi vào khoảng truyền Zigbee của khung trước.
2. *(Chỉ bật khi cần cho codebook lớn >1.500 refs như `1129` trên HC RPi4)*: vào **Configure** → bật **`Tự bật lại mắt thu trên Z2M` (`converter_auto_rearm`) = `True`** → **Submit** → kiểm tra trên Z2M Exposes thấy `auto_rearm_after_rx` tự chuyển `ON` và không phát sinh spam MQTT `learn_ir_code: ON` trùng lặp.

### 4.5. Test tạm dừng & mở lại phản hồi cho HC Tool (`smartir.set_feedback_pause`)
Bài test này mô phỏng lúc add-on **JAVIS HC Tool** cần chiếm quyền UFO-R4Z để học một bộ remote IR mới:

1. Vào **Developer Tools → Actions** (hoặc **Services**), chuyển sang YAML mode và gọi lệnh **tạm dừng**:
   ```yaml
   action: smartir.set_feedback_pause
   data:
     entity_id: climate.<ten_dieu_hoa>
     paused: true
     timeout: 60
   ```
   *(Có thể thay `entity_id` bằng `controller_data: zigbee2mqtt/<ten_thiet_bi>`.)*
2. **Xác nhận trạng thái tạm dừng:**
   - Trong **Developer Tools → States**: `feedback_paused: true` và có `feedback_pause_until`.
   - Trên Z2M Exposes: `learn_ir_code` ở `OFF` (và `auto_rearm_after_rx` ở `OFF` nếu có bật).
   - Bấm thử remote thật về phía UFO-R4Z → HA **không** cập nhật `last_remote_rx` hay `smartir_feedback` (mắt thu đã nhả sạch cho HC Tool sử dụng).
   - Thử điều khiển từ thẻ `climate` trên HA → báo lỗi `IR controller is paused for external learning` (chặn TX tránh xung đột khi HC Tool đang học).
3. **Test mở lại thủ công:**
   ```yaml
   action: smartir.set_feedback_pause
   data:
     entity_id: climate.<ten_dieu_hoa>
     paused: false
   ```
   - Kiểm tra `feedback_paused: false`, `feedback_pause_until: null`, các frame phát sinh lúc đang pause **không** bị đọc lại (`stale`), và bấm remote thật trở lại bình thường.
4. *(Tùy chọn)* Test an toàn tự mở lại khi quá hạn: gọi lại với `paused: true, timeout: 10`, không gọi `paused: false`, chờ 12 giây kiểm tra `feedback_paused` tự chuyển về `false` và log HA có cảnh báo timeout tự phục hồi.

---

## Phần 5 — Bảng Checklist Nghiệm thu & Xử lý sự cố nhanh

### Checklist nghiệm thu cuối (Pass / Fail)

| STT | Hạng mục kiểm tra | Tiêu chí đạt | Kết quả |
|---:|---|---|---|
| 1 | HACS cài bản `v2026.12.0-beta.1` (`smartir.zip`) | Không lỗi load integration, log `custom_components.smartir` = 0 lỗi | `[ ]` |
| 2 | Z2M Dev (`>= 2.14.3`) + `ufo-r4z-learn-stop.mjs` | `Definition source: external`, đủ 6 exposes, test `learn_ir_code: OFF` chặn RX ngay | `[ ]` |
| 3 | UI Matching & TX thật 4 lệnh (`ON`, `min`, `max`, `OFF`) | Shortlist khớp hãng, dàn lạnh nhận đủ 4 lệnh test | `[ ]` |
| 4 | Reference + Holdout tạo Verified Overlay | Tạo được `/config/javis_ir/feedback/climate/<device_code>.json`, không báo `holdout_failed` | `[ ]` |
| 5 | HA TX & chống `self-echo` | `state_source: ha_tx_optimistic`, sau 3s `last_remote_rx` không nhảy giả | `[ ]` |
| 6 | RX chế độ `observe` | `smartir_feedback` cập nhật chuẩn, thẻ `climate` giữ nguyên trạng thái | `[ ]` |
| 7 | RX chế độ `verified` | Trạng thái đã học tự đồng bộ `state_source: remote_rx`, 0 TX ngược ra dàn lạnh | `[ ]` |
| 8 | `smartir.set_feedback_pause` | `paused: true` nhả UFO-R4Z hoàn toàn, `paused: false` (hoặc timeout) tự khôi phục bình thường | `[ ]` |

### Bảng xử lý sự cố thường gặp khi test

| Thông báo / Triệu chứng | Nguyên nhân | Cách xử lý |
|---|---|---|
| Z2M báo `e.learned_ir_timings is not a function` | Z2M chưa ở bản `>= 2.14.3` (ZHC cũ) | Chuyển sang add-on Z2M Dev `>= 2.14.3`, nạp lại `ufo-r4z-learn-stop.mjs` và restart Z2M. |
| **`capture_failed`** | Sai base topic (dư `/set`), quên nạp converter, chưa bấm remote trong 30s, hoặc lệch NTP > 5s | Kiểm tra topic `zigbee2mqtt/<ten_thiet_bi>`, quan sát đèn học trên UFO-R4Z có sáng khi Submit không, đồng bộ lại giờ HC. |
| **`test_failed`** | MQTT integration mất kết nối hoặc UFO-R4Z offline trên Z2M | Thử gửi IR trực tiếp ở tab Exposes trên Z2M trước rồi quay lại HA thử lại. |
| **`invalid_profile_or_controller`** | Topic đã gán cho climate khác; topic có `/set`, `/`, `+`, `#`; hoặc cố đổi topic trong Options | Mỗi UFO-R4Z chỉ gắn 1 climate; xóa entry cũ nếu muốn đổi sang bộ UFO-R4Z khác. |
| **`holdout_failed`** | Lần bấm 2 khác trạng thái lần 1 hoặc bị nhiễu IR khác | Chọn lại `Capture the remote once...`, chỉnh đúng trạng thái trên remote rồi bấm lại 2 lần giống hệt nhau. |
| **`overlay_failed`** | File `/config/javis_ir/feedback/climate/<device_code>.json` đã tồn tại từ trước | Sao lưu rồi xóa/đổi tên file overlay cũ trên HC nếu muốn học lại từ đầu cho mã đó. |
| **`IR controller is busy or disconnected`** | Bấm TX khi chưa hết `tx_guard` (`2s`) hoặc mất kết nối MQTT | Chờ 3 giây rồi thử lại. |
| Bấm remote thật nhưng thẻ `climate` không đổi | Đang ở `observe`/`candidate`/`off`; trạng thái đó chưa nằm trong verified overlay; hoặc đang bật `feedback_paused: true` | Kiểm tra `feedback_mode`, `feedback_paused` và `smartir_feedback` trong **Developer Tools → States**. |

### Dọn sạch sau khi test (nếu cần)
1. Nếu muốn xóa entry test: vào **Settings → Devices & services → SmartIR → `⋮` → Delete** trên entry điều hòa test (SmartIR tự gửi `learn_ir_code: OFF` và tắt `auto_rearm_after_rx: OFF` về UFO-R4Z).
2. Nếu muốn học lại verified overlay sạch cho cùng mã `<device_code>`: sao lưu và xóa file `/config/javis_ir/feedback/climate/<device_code>.json` trên HC.
