# Hướng dẫn sử dụng AI API Bridge

AI API Bridge chạy trên máy bạn và đứng giữa Cline với các nhà cung cấp AI (DeepSeek, OpenRouter, OpenAI, Anthropic...). Bạn chỉ cài đặt Cline một lần; muốn đổi model hay nhà cung cấp thì đổi trong app.

```
Cline → AI API Bridge (http://127.0.0.1:8787/v1) → nhà cung cấp AI
```

Có hai loại key, đừng nhầm:

| Key | Lấy ở đâu | Nhập vào đâu |
|---|---|---|
| **API key của nhà cung cấp** | Trang web của nhà cung cấp | App, tab **Providers** |
| **Client key** (bắt đầu bằng `bridge-`) | App tự tạo, xem ở tab **Connections** | Cline |

## 1. Mở app

Chạy `AI API Bridge.exe`. Không cần cài Python. Cửa sổ hiện sau vài giây.

File chưa được ký số nên Windows SmartScreen có thể cảnh báo. Chỉ chạy file do bạn tự build hoặc nhận từ người bạn tin.

Chưa có file `.exe`? Xem cách build hoặc chạy từ mã nguồn trong [README](../README.md#setup).

## 2. Thêm nhà cung cấp

1. Mở tab **Providers**, bấm **Add**.
2. Ở ô **Provider**, chọn nhà cung cấp, ví dụ `deepseek`. App tự điền địa chỉ.
3. Dán API key của bạn vào ô **API key**.
4. Bấm **Save**.

Key được lưu trong Windows Credential Manager, không nằm trong file cài đặt.

Nhà cung cấp không có trong danh sách: chọn `custom`, rồi tự nhập **Name** và **Base URL**. Nhà cung cấp đó phải hỗ trợ OpenAI Chat Completions.

## 3. Thêm model

1. Mở tab **Models**, bấm **Add**.
2. **Name:** tên bạn tự đặt, sẽ nhập vào Cline. Ví dụ `deepseek`.
3. **Provider:** nhà cung cấp vừa thêm.
4. **Provider model:** đúng mã model của nhà cung cấp, chép từ tài liệu của họ. Ví dụ `deepseek-flash`.
5. Các ô giá không bắt buộc. Điền vào thì app ước tính được chi phí.
6. Bấm **Save**.

## 4. Kiểm tra và khởi động

1. Mở tab **Dashboard**, chọn model rồi bấm **Test Provider**. App gửi một yêu cầu rất ngắn, có thể bị tính phí rất nhỏ. Kết quả đúng có dạng `deepseek works: ...`.
2. Bấm **Start Proxy**. Trạng thái chuyển thành **Running**. Lần đầu app hỏi có cho máy khác dùng không: chọn **Yes** nếu cần (xem mục 6), **No** nếu chỉ dùng trên máy này.
3. Bấm **Copy Client Configuration** để chép các giá trị cho Cline.

Giữ app mở khi dùng Cline. Đóng cửa sổ là proxy dừng. Mỗi lần mở lại app, bạn cần bấm **Start Proxy**.

## 5. Cài đặt Cline trong VS Code

> **Cline đang sáp nhập vào Replit.** Theo [thông báo của Cline](https://docs.cline.bot/joining-replit), tiện ích vẫn chạy với nhà cung cấp bạn tự kết nối. Hãy cập nhật Cline lên bản mới nhất, vì các bản cũ sẽ ngừng hoạt động sau ngày 15/01/2027. Bạn không cần tài khoản Cline để dùng với app này.

1. Trong VS Code, nhấn `Ctrl+Shift+X`, tìm `Cline` (nhà phát hành: Cline) và bấm **Install**.
2. Mở Cline ở thanh bên. Nếu có màn hình chào, bỏ qua phần đăng nhập và chọn dùng API key của riêng bạn.
3. Bấm biểu tượng cài đặt (⚙) trong khung Cline.
4. Điền:

| Ô trong Cline | Giá trị |
|---|---|
| API Provider | **OpenAI Compatible** |
| Base URL | `http://127.0.0.1:8787/v1` |
| API Key | Client key, bắt đầu bằng `bridge-` |
| Model / Model ID | Tên ở cột **Name** trong tab **Models**, ví dụ `deepseek` |

5. Trong phần **Model Configuration**, điền **Context Window** và **Max Output Tokens** theo tài liệu của model. Cline không tự biết các số này, vì tên model là do bạn đặt. Chỉ bật hỗ trợ ảnh nếu model đọc được ảnh.
6. Gửi thử một câu, ví dụ "Xin chào". Yêu cầu sẽ hiện trong tab **Logs** của app.

Tên các ô có thể khác đôi chút tùy phiên bản Cline.

**Dùng hai model cho Plan và Act:** thêm cả hai model vào tab **Models** của app. Trong cài đặt Cline, bật **Use different models for Plan and Act**, rồi nhập tên model cho từng chế độ.

**Đổi model mà không sửa Cline:** trong tab **Models**, chọn model, bấm **Edit** rồi đổi **Provider** hoặc **Provider model**. Thay đổi có hiệu lực ngay, nhưng nhớ xem lại Context Window trong Cline.

**VS Code nối tới WSL, SSH hoặc dev container:** tiện ích có thể chạy ở máy bên kia, nên `127.0.0.1` không còn là máy Windows của bạn. Hãy cài Cline ở phía Windows, hoặc dùng cách ở mục 6.

## 6. Dùng Cline trên máy khác

Mặc định app chỉ nhận kết nối từ chính máy này. Máy khác dùng được qua Cloudflare Tunnel; máy đó chỉ cần Cline.

### Cách nhanh: tunnel miễn phí

Không cần tài khoản hay tên miền.

1. Tab **Dashboard** → **Start Proxy**. Lần đầu app hỏi có mở tunnel không: chọn **Yes**. App nhớ lựa chọn này và tải thêm `cloudflared` (54 MB) của Cloudflare.
2. Chờ khoảng nửa phút. Khi hiện **Remote access: ON at https://...trycloudflare.com/v1**, bấm **Copy Remote Configuration**.
3. Nhập các giá trị đó vào Cline ở máy kia.

Cần nhớ:

- **Địa chỉ đổi mỗi lần mở tunnel.** Khi đó sửa **Base URL** trong Cline ở máy kia.
- **Client key là lớp bảo vệ duy nhất.** Dùng xong thì bấm **Stop Proxy** hoặc đóng app, tunnel sẽ đóng theo. Muốn chỉ dùng trên máy này: bỏ dấu tick ở Dashboard.
- Máy này phải bật, không ở chế độ Sleep, và app đang mở.
- Cloudflare chỉ dành loại này cho thử nghiệm và ghi rằng không hỗ trợ streaming. Khi chúng tôi thử (12/2026) thì streaming vẫn chạy. Nếu Cline đứng im, hãy dùng cách dưới.

### Cách lâu dài: tunnel riêng

Địa chỉ cố định và có thêm lớp bảo vệ Cloudflare Access, nhưng cần tài khoản Cloudflare và một tên miền.

1. Làm theo [hướng dẫn Cloudflare Tunnel](cloudflare-tunnel.md) (tiếng Anh). Trong app, mở nó bằng nút **Setup Guide** ở tab **Connections**.
2. Bấm **Turn On Remote Access…** và xác nhận.
3. Bấm **Copy Remote Configuration**, rồi nhập vào Cline ở máy kia.
4. Nếu dùng Cloudflare Access, thêm hai dòng ở mục **Custom Headers** của Cline: `CF-Access-Client-Id` và `CF-Access-Client-Secret`.

## 7. Các client khác

Client nào cho nhập Base URL của API tương thích OpenAI, như Continue, cũng dùng được bốn giá trị ở mục 5.

## 8. Khi gặp lỗi

Xem tab **Logs** trước: cột **Note** thường ghi rõ lý do.

| Hiện tượng | Cách xử lý |
|---|---|
| Cline báo không kết nối được, tab Logs trống | Proxy chưa chạy: bấm **Start Proxy**. Kiểm tra Base URL có đúng cổng và có `/v1`. |
| 401 `invalid_api_key` | Client key trong Cline sai. Chép lại từ tab **Connections**; đừng dán key của nhà cung cấp vào Cline. |
| 404 `Model ... is not configured` | Tên model trong Cline không khớp cột **Name** ở tab **Models**. |
| 502 `refused the request` | Nhà cung cấp từ chối key của họ, hoặc key không được dùng model đó. Sửa ở tab **Providers**. |
| 502 `Could not reach provider` | Lỗi mạng, hoặc Base URL của nhà cung cấp sai. |
| 429 `requests per minute` | Vượt giới hạn của app (120 mỗi phút). Tăng **Most requests** trong **Settings**. |
| 429 khác | Nhà cung cấp giới hạn bạn, hoặc tài khoản hết tiền. |
| 413 `Request exceeds` | Yêu cầu quá lớn. Tăng **Largest request** trong **Settings**, hoặc mở cuộc trò chuyện mới. |
| 504 `timed out` | Nhà cung cấp trả lời quá chậm. Tăng **Timeout** của provider. |
| `Port 8787 cannot be used` | Chương trình khác đang dùng cổng này. Đổi **Port** trong **Settings**, rồi sửa Base URL trong Cline. |
| Cline báo vượt context | Context Window trong Cline lớn hơn mức model cho phép. |

## 9. An toàn và chi phí

- Ai có client key và kết nối được tới app đều dùng được API bằng tiền của bạn. Đừng gửi key cho người khác hay đưa lên GitHub.
- Lỡ lộ key: bấm **New client key** ở tab **Connections**, rồi cập nhật Cline.
- **Copy Client Configuration** chép cả client key vào clipboard. Cẩn thận khi dán.
- App không ghi lại nội dung câu hỏi, câu trả lời hay key. Nội dung vẫn được gửi tới nhà cung cấp bạn chọn.
- Chi phí trong tab **Logs** chỉ là ước tính. Số chính xác nằm ở trang của nhà cung cấp; nên đặt hạn mức chi tiêu ở đó nếu có.
