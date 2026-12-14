# Hướng dẫn cài đặt & sử dụng JAVIS SmartIR với bộ Zigbee IR UFO-R4Z

Tài liệu dành cho **kỹ thuật viên JAVIS và đại lý** khi triển khai mới hoặc nâng cấp tích hợp **SmartIR (bản JAVIS tối ưu cho UFO-R4Z)** trên bộ trung tâm **JAVIS HC**.

---

## 1. Tổng quan & Yêu cầu hệ thống

### Thiết bị hỗ trợ
- **Bộ phát/thu hồng ngoại Zigbee:** **Tuya UFO-R4Z**
  - Fingerprint trong Zigbee2MQTT: `modelID: TS1201`, `manufacturerName: _TZ3290_gnl5a6a5xvql7c2a`.
- Hỗ trợ vừa **phát lệnh điều khiển điều hòa từ HA/App (TX)** vừa **nhận phản hồi khi người dùng bấm remote vật lý (RX)**.

### Yêu cầu phiên bản & môi trường
| Thành phần | Yêu cầu tối thiểu | Lưu ý quan trọng |
|---|---|---|
| **Home Assistant** | **`>= 2024.10.0`** (SmartIR `2026.12.0`, chạy tới `2026.11+`) | Đã cài và kết nối **MQTT integration** tới Mosquitto broker trên HC. |
| **Zigbee2MQTT (Z2M)** | **`>= 2.14.3`** (`zigbee-herdsman-converters >= 26.125.0`) | Phải có `learned_ir_timings` và `ir_emitter`. **Không dùng bản Z2M `2.14.1` cũ** vì thiếu hai hàm này và sẽ báo lỗi `e.learned_ir_timings is not a function`. |
| **Thời gian hệ thống (NTP)** | HA & Z2M đồng bộ giờ | Nếu HA và Z2M lệch giờ quá `5 giây`, SmartIR sẽ bỏ qua gói RX từ remote vì coi là timestamp cũ/không hợp lệ. |

### Bộ file triển khai cần chuẩn bị
- **Qua HACS (khuyến nghị):** Tải bản phát hành mới nhất (`smartir.zip`) trực tiếp từ **HACS → SmartIR** (GitHub `javishome/SmartIR`), đã đóng gói sẵn toàn bộ `custom_components/smartir/` và `codes_builtin.zip`.
- **Hoặc copy thủ công:** Thư mục integration `custom_components/smartir/` (gồm `codes_builtin.zip`).
- External converter cho Z2M: [tools/z2m/ufo-r4z-learn-stop.mjs](../tools/z2m/ufo-r4z-learn-stop.mjs) (có đính kèm sẵn trong GitHub Release assets).

> **Tách biệt thư viện sẵn và mã học mới (HC Tool):** Toàn bộ 519 codebook mặc định nằm trong `custom_components/smartir/codes_builtin.zip` và tự cập nhật theo bản phát hành SmartIR. Các bộ mã điều hòa, TV, quạt do **JAVIS HC Tool** học thêm nằm riêng tại `/config/custom_components/smartir/codes/` (được HACS giữ lại qua `persistent_directory: "codes"`) và luôn được ưu tiên đọc trước.

### Nguyên tắc bắt buộc khi cấu hình
1. **Cấu hình điều hòa UFO-R4Z hoàn toàn trên giao diện HA (UI Config Flow)** — **không** khai báo YAML (`climate: - platform: smartir`) cho UFO-R4Z.
2. Các cấu hình SmartIR cũ (Broadlink, EasyIOT, Xiaomi, LOOKin, MQTT...) đang chạy qua YAML vẫn giữ nguyên hoạt động bình thường.
3. **1 bộ UFO-R4Z ↔ 1 điều hòa SmartIR** (khớp duy nhất 1 MQTT base topic).
4. **Không** chạy song song automation, Node-RED hoặc script khác tự gửi `learn_ir_code` vào cùng bộ UFO-R4Z khi SmartIR đang quản lý thiết bị đó. Nếu dùng **HC Tool** để học một bộ remote IR mới trên UFO-R4Z đang bật phản hồi, hãy gọi service **`smartir.set_feedback_pause`** (`paused: true`) trước khi học và gọi lại với `paused: false` sau khi học xong (có `timeout` mặc định `300s` tự khôi phục an toàn; kiểm tra trạng thái qua attribute `feedback_paused` trên entity `climate.*`).

---

## 2. Bước 1: Pair UFO-R4Z & nạp External Converter trên Zigbee2MQTT (`2.14.3`)

### 2.1. Pair thiết bị và lấy MQTT base topic
1. Mở giao diện **Zigbee2MQTT** → bật **Permit join** → nhấn giữ nút reset trên UFO-R4Z để pair vào mạng Zigbee.
2. Sau khi pair xong, mở thiết bị và ghi lại **Friendly name** (hoặc dùng địa chỉ IEEE mặc định).
   - **MQTT base topic** có dạng: `zigbee2mqtt/<Friendly_name>` (ví dụ `zigbee2mqtt/0xb0e8e8fffe3b0dc6`).
   - **Lưu ý định dạng:** **KHÔNG thêm `/set`**, **KHÔNG có dấu `/` ở cuối**, không chứa ký tự wildcard (`+`, `#`).

### 2.2. Bật External JS trên Zigbee2MQTT
1. Vào **Settings → Advanced → Enable external JS** (`advanced.enable_external_js: true`), tích bật nếu đang tắt.
2. Nhấn **Save** và **Restart Zigbee2MQTT** khi được yêu cầu.

### 2.3. Nạp file `ufo-r4z-learn-stop.mjs`
External converter này sửa lỗi dừng học IR (`study:1`), khôi phục frame IR khi mất/lệch gói Zigbee, và bổ sung tùy chọn `auto_rearm_after_rx` (mặc định `OFF`).

- **Cách 1 — Qua giao diện Zigbee2MQTT (khuyến nghị):**
  1. Mở toàn bộ nội dung file [tools/z2m/ufo-r4z-learn-stop.mjs](../tools/z2m/ufo-r4z-learn-stop.mjs) trên máy tính và copy.
  2. Vào **Settings → Dev console → External converters** trong Z2M (không phải Dev console nằm trong trang từng thiết bị).
  3. Tạo file mới tên **`ufo-r4z-learn-stop.mjs`**, dán nguyên nội dung vừa copy và bấm **Save**.
  4. Restart Z2M nếu trang thiết bị chưa chuyển sang external definition.

- **Cách 2 — Qua SSH trên HC Supervised:**
  1. Copy file vào thư mục `external_converters` của Zigbee2MQTT (ví dụ `/usr/share/hassio/share/zigbee2mqtt/external_converters/ufo-r4z-learn-stop.mjs`).
  2. Khởi động lại add-on Zigbee2MQTT.

### 2.4. Kiểm tra Z2M sau khi nạp
1. Mở lại trang thiết bị UFO-R4Z → tab **About**:
   - `Definition source` phải là **`external`**.
   - `Description` hiển thị **`Universal smart IR remote control (JAVIS G1 learn STOP + RX recovery)`**.
2. Mở tab **Exposes**, xác nhận có đủ **6 mục**:
   - `learn_ir_code`, `learned_ir_code`, `learned_ir_timings`, `ir_code_to_send`, `ir_emitter`, và **`auto_rearm_after_rx`** (đang ở **`OFF`**).
3. Test nhanh lệnh STOP (nếu cần kiểm chứng trước khi sang HA):
   - Bật `learn_ir_code` = `ON` (đèn học trên UFO sáng) → chờ 2s → bấm `OFF` (đèn tắt ngay) → bấm remote thật thấy `learned_ir_code` **không** cập nhật thêm.

---

## 3. Bước 2: Cài đặt component SmartIR lên HC

### Trường hợp A — HC mới chưa cài SmartIR
> Không dùng `tools/deploy_smartir.py` cho HC mới tinh, vì script đó yêu cầu thư mục `custom_components/smartir` đã tồn tại từ trước để tạo bản sao lưu.

1. Copy toàn bộ thư mục `custom_components/smartir/` vào thư mục cấu hình của Home Assistant (`/config/custom_components/smartir/`, tương ứng `/usr/share/hassio/homeassistant/custom_components/smartir/` trên JAVIS HC Supervised). Có thể dùng **File Editor / Samba**, hoặc chạy lệnh từ máy tính có SSH vào HC:
   ```bash
   COPYFILE_DISABLE=1 tar --exclude='__pycache__' --exclude='.DS_Store' --exclude='*.pyc' -czf - -C custom_components smartir \
     | ssh root@<IP_HC> 'mkdir -p /usr/share/hassio/homeassistant/custom_components && tar --no-same-owner -xzf - -C /usr/share/hassio/homeassistant/custom_components'
   ```
2. Khởi động lại **Home Assistant Core** (**Settings → System → Restart**, hoặc chạy `ha core restart` qua SSH).

### Trường hợp B — HC đã có SmartIR sẵn (nâng cấp & tự động backup)
Dùng script [tools/deploy_smartir.py](../tools/deploy_smartir.py) để đóng gói, sao lưu bản cũ và tự động khởi động lại HA Core:

```bash
# 1. Kiểm tra trước (không đụng vào HC)
python3 tools/deploy_smartir.py plan --ssh root@<IP_HC>

# 2. Cài đặt lên HC và restart HA Core (ghi lại Backup ID in ra màn hình)
python3 tools/deploy_smartir.py deploy --ssh root@<IP_HC>

# 3. Hoàn tác về bản cũ nếu gặp sự cố
python3 tools/deploy_smartir.py rollback --ssh root@<IP_HC> --backup-id <BACKUP_ID>
```
*(Nếu user SSH không phải `root`, thêm cờ `--sudo`; nếu đường dẫn `/config` khác chuẩn docker inspect, truyền `--remote-config /duong/dan/host`.)*

### Lưu ý về Updater của SmartIR
- Giữ `check_updates: false` (mặc định tắt).
- **Không** chạy dịch vụ `smartir.update_component`: bản JAVIS đã khóa cơ chế cập nhật trực tuyến để tránh tải đè code gốc từ GitHub làm mất tính năng UFO-R4Z.

---

## 4. Bước 3: Thêm & cấu hình điều hòa UFO-R4Z trên Home Assistant UI

1. Vào **Settings → Devices & services → + Add Integration → SmartIR**.
   *(Nếu HC đã có entry Updater cũ của SmartIR, vẫn nhấn **Add Integration → SmartIR** để thêm entry điều hòa mới.)*
2. Chọn menu **Climate UFO-R4Z (thử nghiệm)** (*UFO-R4Z climate (experimental)*).
3. **Chọn hãng điều hòa (`Brand` / `Hãng`):** chọn đúng hãng điều hòa của khách (Daikin, Panasonic, Mitsubishi, LG, Gree, Casper...) → nhấn **Submit / Gửi**.
4. **Nhận diện remote (`Identify remote` / `Nhận diện remote`):**
   - **MQTT base topic (không có /set):** nhập chính xác topic đã lấy ở Bước 1 (vd `zigbee2mqtt/0xb0e8e8fffe3b0dc6`).
   - **Model remote hoặc điều hòa (không bắt buộc):** nhập mã model trên vỏ remote/máy để dễ quản lý sau này (nếu muốn).
   - Nhấn **Submit / Gửi**, sau đó **trong vòng 30 giây**, chĩa remote vật lý vào UFO-R4Z và **bấm 1 phím bất kỳ** (ví dụ nút Tăng/Giảm nhiệt độ). Bước này chỉ thu hẹp danh sách mã thư viện phù hợp, chưa thay đổi trạng thái điều hòa.
5. **Chọn mã thư viện (`Choose library code` / `Chọn mã thư viện`):**
   - Chọn mã được đề xuất dạng `<device_code> — <models>` → nhấn **Submit / Gửi**.
6. **Xem lại, thử phát lệnh và tạo Verified Overlay (`Review and test` / `Xem lại và thử`):**
   - Đặt **Tên (`Name`)** cho điều hòa (ví dụ `Điều hòa Phòng Khách`).
   - Thiết lập các thông số vận hành theo **Bảng mục 5** bên dưới.
   - **Kiểm tra phát IR thật (bắt buộc làm trước khi lưu):**
     - Chọn **`Test a valid ON state`** ở mục `Action` → bấm **Submit** → kiểm tra điều hòa thật có kêu bíp và bật đúng chế độ Cool không.
     - Thử thêm **`Test the lowest temperature`**, **`Test the highest temperature`**, và **`Test OFF`** để chắc chắn bộ mã khớp hoàn toàn với dàn lạnh. Nếu không nhận → quay lại chọn mã khác trong danh sách.
   - **Tạo Verified Overlay (nếu muốn đồng bộ trạng thái 2 chiều khi bấm remote vật lý):**
     1. Ngay sau khi vừa **`Test ...`** thành công 1 trạng thái (ví dụ `cool/auto/24`), cầm remote thật chỉnh đúng trạng thái đó.
     2. Ở mục `Action`, chọn **`Capture the remote once for the tested state`** → **Submit** → trong 30 giây bấm gửi trạng thái đó từ remote thật về phía UFO-R4Z.
     3. Tiếp tục chọn **`Capture the same remote state a second time`** → **Submit** → bấm lại đúng trạng thái đó lần thứ hai để xác thực (`holdout verification`).
     4. Khi mô tả báo đã xác thực xong hai lần thu, chọn **`Save climate`** → **Submit** để tạo overlay và lưu thiết bị.
     - *(Nếu chỉ cần điều khiển từ HA và theo dõi chẩn đoán, có thể chọn thẳng `Save climate` sau khi test TX xong.)*

> **Vị trí lưu Verified Overlay:** `/config/javis_ir/feedback/climate/<device_code>.json`. Để bảo vệ dữ liệu khách hàng, SmartIR không tự ghi đè file overlay đã tồn tại.

---

## 5. Ý nghĩa thông số & Cấu hình khuyến nghị cho Production

### 5.1. Chọn chế độ phản hồi (`feedback_mode`)

| Giá trị `feedback_mode` | Ý nghĩa & Hành vi thực tế | Khi nào nên dùng |
|---|---|---|
| **`off`** | Tắt thu IR từ remote; chỉ điều khiển 1 chiều từ HA/App. | Khách chỉ dùng App/giọng nói, không cần đồng bộ khi bấm remote cầm tay. |
| **`observe`** | Bật mắt thu và đối chiếu thư viện để ghi thông số chẩn đoán vào attribute **`smartir_feedback`** (`status`, `state`, `nearest`, `received_at`); **không tự thay đổi** trạng thái thẻ `climate`. | Dùng lúc khảo sát, test tại công trình hoặc kiểm tra độ khớp mã thư viện. |
| **`candidate`** | Ghi kết quả khớp mã ứng viên vào **`smartir_feedback`**; **không tự áp** lên trạng thái thẻ `climate`. | Dùng cho kiểm thử/chẩn đoán nâng cao mà chưa muốn thay đổi UI `climate`. |
| **`verified`** | **Chế độ duy nhất tự động cập nhật trạng thái `climate`** (`hvac_mode`, `temperature`, `fan_mode`, `swing_mode`, `state_source: remote_rx`, `last_remote_rx`) khi người dùng bấm remote vật lý. | Dùng chính thức cho khách hàng muốn đồng bộ 2 chiều. **Lưu ý:** chỉ trạng thái đã xác thực trong overlay (`/config/javis_ir/feedback/climate/<device_code>.json`) mới tự cập nhật thẻ `climate`; trạng thái chưa xác thực vẫn được ghi trong `smartir_feedback`. |

### 5.2. Bảng tham số tối ưu cho UFO-R4Z (Z2M `2.14.3`)

| Thông số | Mặc định mới | Khuyến nghị Production | Giải thích |
|---|---:|---|---|
| **`feedback`** | `False` | `True` (nếu dùng `observe`/`candidate`/`verified`) | Bật/tắt vòng lặp nghe IR trên UFO-R4Z. |
| **`feedback_mode`** | `off` | `observe` (lúc test) / `verified` (đã tạo overlay) | Chọn cơ chế xử lý tín hiệu RX. |
| **`tx_guard`** | `2.0` s | **`2.0` s** (`0–30`) | Thời gian khóa mắt thu ngay sau khi HA phát IR để UFO-R4Z không tự thu lại sóng của chính mình (`self-echo`). |
| **`stop_wait`** | `0.5` s | **`0.5` s** (`0–30`) | Thời gian chờ sau lệnh tắt học (`learn_ir_code: OFF`) trước khi phát IR thật. |
| **`rearm_delay`** | **`0.0` s** | **`0.0` s** (`0–30`) | Độ trễ trước khi SmartIR bật lại mắt thu sau mỗi lần nhận remote. Thực đo lab cho `0` lỗi rơi `study:0` ở `0.0s` (giảm trễ re-arm từ ~`307 ms` xuống ~`33 ms`). |
| **`converter_auto_rearm`** | **`False`** | **`False`** cho đa số máy;<br>chỉ bật **`True`** cho mã khung dài (`400–580` xung) trên HC RPi4 | **Tầng 2 opt-in:** yêu cầu external converter `ufo-r4z-learn-stop.mjs` gửi `{study: 0}` ngay trong Z2M sau `Code05`, bỏ qua độ trễ xử lý codebook lớn trên HA. **Chỉ bật khi đã nạp đúng converter ở Bước 1.** |

*(Nhãn hiển thị trên giao diện HA tiếng Việt: `feedback_mode` = **Chế độ phản hồi**, `rearm_delay` = **Độ trễ bật lại mắt thu sau RX (giây)**, `converter_auto_rearm` = **Tự bật lại mắt thu trên Z2M (opt-in Z2M 2.14.3)**.)*

### 5.3. Thay đổi cấu hình hoặc đổi UFO-R4Z sau khi cài
- **Đổi tên, đổi mã điều hòa hoặc chỉnh `feedback_mode` / `tx_guard` / `stop_wait` / `rearm_delay` / `converter_auto_rearm`:** vào **Settings → Devices & services → SmartIR → Configure** trên entry điều hòa tương ứng.
- **Đổi sang bộ UFO-R4Z khác (khác MQTT base topic):** không đổi được `controller_data` trong màn hình Options — cần **Delete** entry điều hòa cũ rồi thêm lại với topic mới (file verified overlay trong `/config/javis_ir/` vẫn giữ nguyên theo `device_code`).

---

## 6. Lưu ý lắp đặt & Hướng dẫn khách hàng sử dụng

1. **Vị trí lắp đặt UFO-R4Z:**
   - Đặt ở nơi thoáng, nhìn thẳng được cả dàn lạnh điều hòa lẫn vị trí người dùng thường cầm remote bấm.
   - Tránh ánh nắng gắt chiếu thẳng vào mắt thu hoặc đặt sát nguồn nhiễu hồng ngoại mạnh.
2. **Thao tác bấm liên tiếp trên remote cầm tay (ví dụ giảm nhanh `26°C → 18°C`):**
   - **Với điều hòa khung IR ngắn (`< 200` xung, vd Daikin `1000`, Mitsubishi `1692`):** UFO-R4Z theo kịp ở nhịp bấm khoảng `0.8s/lần`; nếu bấm dồn nhanh `0.5s`, chỉ cần **dừng tay 1 giây ở nhiệt độ cuối** là HA bắt đúng `18°C` (`100%` qua kiểm chứng lab).
   - **Với điều hòa khung IR dài (`400–580` xung, vd `1026`, `1129`):** mỗi khung IR truyền qua Zigbee mất khoảng `1.1–1.7 giây`. Nhắc khách hàng **bấm chậm ở 1–2 nhịp cuối (nghỉ khoảng `1.2–1.5 giây`)** để lệnh cuối không rơi vào khoảng mù truyền Zigbee của lệnh trước đó.
3. **Thao tác liên tiếp trên App / HA:**
   - Mỗi lần điều khiển từ HA mất khoảng `2.5 giây` (`stop_wait 0.5s` + `tx_guard 2.0s`). Nếu nhấn đổi nhiệt độ quá liên tục trong lúc máy đang gửi, HA sẽ báo **`IR controller is busy or disconnected`** để tránh kẹt hàng đợi — chỉ cần đợi 2–3 giây rồi thao tác lại.

---

## 7. Checklist nghiệm thu bàn giao & Xử lý sự cố (Troubleshooting)

### Checklist 6 bước trước khi rời công trình
- [ ] Trang thiết bị UFO-R4Z trên Z2M hiển thị `Definition source: external` (`JAVIS G1 learn STOP + RX recovery`) và đủ 6 exposes; `auto_rearm_after_rx` ở `OFF` (nếu không bật `converter_auto_rearm`).
- [ ] **Settings → System → Logs** không có lỗi `Error`/`Traceback` từ `custom_components.smartir`.
- [ ] Thử từ thẻ điều hòa HA: Bật (`cool`), Đổi nhiệt độ, Đổi quạt, Tắt (`off`) → dàn lạnh đáp ứng đủ, đúng chế độ.
- [ ] Sau khi HA phát IR xong `3 giây`, không phát sinh nhảy trạng thái giả (`self-echo`) trên HA.
- [ ] Khi bật feedback và bấm remote thật về phía UFO-R4Z: kiểm tra **Developer Tools → States** của entity `climate.*` thấy cập nhật `smartir_feedback` (chế độ `observe`/`candidate`) hoặc `state_source: remote_rx` & `last_remote_rx` (chế độ `verified` cho trạng thái đã học overlay).
- [ ] Hướng dẫn khách hàng cách bấm chậm ở nhịp cuối khi chỉnh nhiệt độ nhiều nấc liên tiếp đối với điều hòa khung dài.

### Bảng xử lý sự cố thường gặp

| Triệu chứng / Thông báo lỗi | Nguyên nhân | Cách khắc phục |
|---|---|---|
| Z2M báo lỗi `e.learned_ir_timings is not a function` | Z2M đang ở bản `2.14.1` (ZHC cũ) thiếu helper mới. | Cập nhật add-on **Zigbee2MQTT lên `>= 2.14.3`** (`ZHC >= 26.125.0`), rồi nạp lại `ufo-r4z-learn-stop.mjs`. |
| **`capture_failed`** *(Không nhận được capture remote mới kịp thời)* | Sai base topic (gõ nhầm `/set`), Z2M chưa nạp converter/bị timeout, remote bấm quá xa hoặc hết 30s, hoặc HA/Z2M lệch giờ > 5s. | Kiểm tra topic chuẩn `zigbee2mqtt/<tên>`, quan sát đèn học UFO-R4Z có sáng khi bấm Submit không, đưa remote lại gần 1–2m và kiểm tra lại đồng bộ giờ NTP. |
| **`test_failed`** *(Không gửi được lệnh thử)* | MQTT integration chưa kết nối, sai topic, hoặc UFO-R4Z mất kết nối Zigbee. | Kiểm tra trang UFO-R4Z trên Z2M xem còn online/LQI ổn định không, thử gửi từ Z2M trước rồi thử lại trên HA. |
| **`invalid_profile_or_controller`** | Base topic đã được gán cho một điều hòa SmartIR khác; topic chứa `/set`, `/`, `+`, `#`; bật `off` cho profile RX-only; hoặc cố đổi `controller_data` trong Configure/Options. | Mỗi UFO-R4Z chỉ gắn 1 climate; bỏ `/set` ở cuối topic; muốn đổi UFO khác phải xóa entry cũ và tạo mới. |
| **`holdout_failed`** *(Capture lần hai không khớp reference)* | Lần bấm remote thứ 2 khác chế độ/nhiệt độ so với lần 1, hoặc bị nhiễu IR môi trường. | Bắt đầu lại từ bước `Capture the remote once...` và giữ nguyên trạng thái trên màn hình remote khi bấm lần 2. |
| **`overlay_failed`** | File `/config/javis_ir/feedback/climate/<device_code>.json` đã tồn tại từ trước (cơ chế chống ghi đè). | Kiểm tra lại file cũ trên HC; sao lưu rồi xóa/đổi tên file nếu muốn học lại overlay mới cho mã đó. |
| **`IR controller is busy or disconnected`** | Đang bấm lệnh TX mới trong lúc giao dịch trước chưa hết `tx_guard` (`2s`), hoặc mất kết nối MQTT broker. | Chờ khoảng 3 giây rồi bấm lại; nếu lỗi kéo dài, kiểm tra trạng thái kết nối MQTT integration. |
| Bấm remote thật nhưng thẻ `climate` trên HA không cập nhật | Đang để `feedback_mode` là `observe`/`candidate`/`off`; trạng thái đó chưa có trong verified overlay; hoặc HA và Z2M lệch giờ > 5s. | Kiểm tra `smartir_feedback` trong **Developer Tools → States**: nếu thấy `status: matched` mà card chưa đổi, kiểm tra `feedback_mode == verified` và đã tạo overlay cho trạng thái đó chưa. Nếu không có event mới, kiểm tra đồng bộ NTP giữa HA và Z2M. |

### Gỡ bỏ / Làm sạch khi không dùng nữa
1. Vào **Settings → Devices & services → SmartIR → chọn entry điều hòa → Delete**: SmartIR tự gửi lệnh `learn_ir_code: OFF` và tắt `auto_rearm_after_rx: OFF` về UFO-R4Z.
2. Nếu không dùng UFO-R4Z cho SmartIR nữa, vào Z2M **Settings → Dev console → External converters** xóa `ufo-r4z-learn-stop.mjs`.
