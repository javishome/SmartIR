# JAVIS SmartIR

Integration điều khiển và phản hồi hồng ngoại (Climate, Fan, Light, Media Player) dành cho hệ thống **JAVIS HC** trên **Home Assistant**, hỗ trợ các bộ phát/thu IR **Broadlink**, **EasyIOT (`ZB-IR01`)**, **Xiaomi**, **LOOK.in**, **ESPHome**, **MQTT** và **Tuya Zigbee IR `UFO-R4Z`** (qua Zigbee2MQTT).

---

## Khả năng tương thích

| Thành phần | Phiên bản hỗ trợ | Ghi chú |
|---|---|---|
| **Home Assistant Core** | **`>= 2024.10.0`** (đã kiểm chứng tới `2026.11+`) | Tương thích `OptionsFlow` cũ/mới (`2024.10` → `2026.11+`) và sự kiện `async_track_state_change_event`. |
| **Zigbee2MQTT (cho UFO-R4Z)** | **`>= 2.14.3`** (`ZHC >= 26.125.0`) | Bắt buộc nạp external converter [tools/z2m/ufo-r4z-learn-stop.mjs](tools/z2m/ufo-r4z-learn-stop.mjs). |
| **MQTT Integration** | Đã cấu hình & kết nối broker | Dùng cho EasyIOT, MQTT và UFO-R4Z. |

---

## Cài đặt qua HACS (khuyến nghị)

1. Mở **HACS → Integrations** trên Home Assistant.
2. Thêm custom repository `https://github.com/javishome/SmartIR` (Category: **Integration**) nếu chưa có trong danh mục JAVIS HACS.
3. Chọn **SmartIR → Download** (HACS sẽ tự tải asset `smartir.zip` từ GitHub Release) và khởi động lại Home Assistant Core.
4. Nếu dùng **UFO-R4Z**, nạp thêm file [tools/z2m/ufo-r4z-learn-stop.mjs](tools/z2m/ufo-r4z-learn-stop.mjs) vào Zigbee2MQTT theo hướng dẫn chi tiết.

---

## Kiến trúc thư viện mã IR & Tích hợp HC Tool

- **Thư viện tích hợp sẵn (`codes_builtin.zip`):** Đóng gói đủ **519** codebook (`climate`, `fan`, `light`, `media_player`) trong 1 file nén (~`7,7 MB`) giúp cài đặt/nâng cấp HACS nhanh gọn, giữ tổng dung lượng repo rất nhỏ (`< 10 MB`) và tách biệt hoàn toàn với file người dùng.
- **Thư mục mã tùy biến (`/config/custom_components/smartir/codes/`):** Được HACS giữ lại qua các lần cập nhật (`persistent_directory: "codes"`). Khi **JAVIS HC Tool** học một bộ mã IR mới cho điều hòa, TV hoặc quạt và ghi vào thư mục này, SmartIR luôn **ưu tiên đọc file ngoài đĩa trước** rồi mới tra `codes_builtin.zip`.
- **Verified feedback overlay (UFO-R4Z):** Lưu độc lập tại `/config/javis_ir/feedback/climate/<device_code>.json`, không bị ghi đè khi nâng cấp integration.

### Tạm dừng thu phản hồi khi HC Tool học remote mới (`smartir.set_feedback_pause`)

Khi cần dùng **HC Tool** để học một bộ remote IR mới trên bộ **UFO-R4Z** đang bật chế độ thu phản hồi liên tục, gọi service `smartir.set_feedback_pause` (qua HA Service hoặc REST API) để nhả mắt thu tạm thời và tự khôi phục an toàn:

```yaml
# Tạm dừng thu phản hồi liên tục (tối đa timeout 5–1800s, mặc định 300s tự mở lại)
service: smartir.set_feedback_pause
data:
  controller_data: zigbee2mqtt/0xb0e8e8fffe3b0dc6 # hoặc entity_id: climate.dieu_hoa_phong_khach
  paused: true
  timeout: 300
```

```yaml
# Mở lại chế độ phản hồi bình thường sau khi HC Tool học xong
service: smartir.set_feedback_pause
data:
  controller_data: zigbee2mqtt/0xb0e8e8fffe3b0dc6
  paused: false
```

---

## Tài liệu hướng dẫn

- [Hướng dẫn cài đặt & sử dụng JAVIS SmartIR với bộ Zigbee IR UFO-R4Z](docs/smartir-ufo-r4z-install-guide.md)
- [Tài liệu tổng quan nền tảng](docs/README.md)
- [Climate](docs/CLIMATE.md) · [Fan](docs/FAN.md) · [Light](docs/LIGHT.md) · [Media Player](docs/MEDIA_PLAYER.md)
