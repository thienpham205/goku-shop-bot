# Bot Telegram GoKu Shop

Bot bán hàng trực tiếp trong Telegram. Bot đồng bộ danh mục nguồn hàng, nhận thanh toán SePay, đối soát nạp USDT và giao hàng trong chat.

Web quản trị nằm ở repo riêng và dùng chung cơ sở dữ liệu SQLite trên máy chạy bot. [goku-shop-admin](https://github.com/thienpham205/goku-shop-admin)

Trong menu Telegram, chọn **🌐 Ngôn ngữ** hoặc gửi `/lang` để chuyển giữa **Tiếng Việt** và **English**. Bot lưu lựa chọn cho từng tài khoản và dùng ngôn ngữ đó trong danh mục, ví, thanh toán và thông báo đơn hàng. Khách chọn English thấy tên, mô tả và hướng dẫn sản phẩm qua Google Dịch (bản không cần khóa, bản dịch lưu trong `translations.sqlite3`); khi chưa dịch được, bot hiện nội dung gốc.

## Chạy trên Windows

Cần Python 3.10 trở lên. Bot dùng thư viện chuẩn và SQLite.

1. Dùng `/newbot` với [@BotFather](https://t.me/BotFather) để tạo bot và nhận token. Chọn tên, ảnh đại diện và username cho cửa hàng của bạn.
2. Trong PowerShell tại thư mục dự án, sao chép cấu hình mẫu.

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

3. Điền `BOT_TOKEN` và chỉnh `SHOP_NAME` trong `.env`. Lưu token trong file này và giữ file ở chế độ riêng tư. Chạy bot.

   ```powershell
   py -3 -m app.main
   ```

4. Mở chat riêng với bot, nhấn **Start**, rồi gửi `/id`. Điền ID trả về vào `ADMIN_IDS` và khởi động lại bot. Nếu cần nhiều quản trị viên, phân cách các ID bằng dấu phẩy. Gửi `/admin` để xem lệnh quản trị.
5. Muốn tự động đăng thông báo, thêm bot làm quản trị viên kênh với quyền đăng bài rồi điền `ANNOUNCE_CHAT`, ví dụ `@kenh_cua_hang` hoặc ID số `-100…` của kênh riêng. Nút Hỗ trợ dẫn tới @username đầu tiên trong `ADMIN_IDS` (nhận cả ID số và @username). Sau khi đổi `.env`, khởi động lại bot.
   Muốn khách phải tham gia nhóm/kênh trước khi dùng bot, thêm bot làm quản trị viên ở đó rồi điền `JOIN_GROUP` và/hoặc `JOIN_CHANNEL` (`https://t.me/ten_nhom`; link mời kín thì thêm ID phía sau: `https://t.me/+… -100…`). Để trống thì bot dùng như bình thường. Bot Global không dùng chung hai ô này với bot Việt Nam.

## Tạo sản phẩm và nhập kho

Gửi các lệnh từ chat riêng với bot khi đăng nhập bằng tài khoản quản trị.

```text
/product mau_hoc | 15 | Bộ mẫu học tập | Tài liệu
```

Sau đó gửi một tin nhắn nhiều dòng, mỗi mã hoặc liên kết nằm trên một dòng. Hai mã dưới đây chỉ để minh họa cú pháp.

```text
/restock mau_hoc
MA-MAU-001
MA-MAU-002
```

Bot tính số lượng từ các mã riêng biệt đã nhập. `/product` với cùng SKU sẽ cập nhật tên và giá. Bạn có thể điền nhóm mới hoặc bỏ trống để giữ nhóm hiện tại. `/announce mau_hoc` đăng lại tồn kho hiện tại. `/hide mau_hoc` ẩn sản phẩm khỏi danh mục và ngừng phát hành hóa đơn mới.

Khách có thể dùng `/orders` để lấy lại mã. Quản trị viên có thể hoàn Stars bằng `/refund MA_DON`. Mã đã cấp vẫn được đánh dấu đã bán sau khi hoàn tiền.

## Đồng bộ danh mục nguồn hàng

Điền khóa mới vào `CANBOSO_API_KEY` trong `.env`. Bot lấy danh mục khi khởi động và mỗi 900 giây. Đổi `CANBOSO_SYNC_SECONDS` để chỉnh khoảng thời gian, hoặc đặt `0` để chỉ đồng bộ khi quản trị viên gửi `/sync` hay bấm **Đồng bộ**. **Mua hàng** hiển thị các nhóm theo thương hiệu khi kho riêng trống. Bấm vào một nhóm để xem các gói của nhóm đó. Khách có thể chuyển sang **Theo loại**, lọc hàng còn kho hoặc tìm bằng nút **Tìm sản phẩm** và lệnh `/search Canva`. Nếu shop có sản phẩm riêng, khách chọn **Danh mục sản phẩm** hoặc gửi `/source`.

Để tải danh mục từ PowerShell mà chưa cần token Telegram, chạy lệnh sau.

```powershell
py -3 -m app.main --sync-products
```

Khi nguồn hàng trả về `availability.available = null`, bot hiển thị **∞** và cho đặt hàng theo giá API. Shop vẫn có thể giới hạn số lượng bán. Tồn kho bằng 0 thì bot ẩn sản phẩm. Các gói slot yêu cầu email vẫn nhận một email cho mỗi đơn.

Mục **Gemini** ưu tiên chín gói trong `app/bot/navigation.py` theo tên sản phẩm. Gói Google One 100GB hiện trong cả hai mục Gemini và Google One, dùng chung mã hàng và giới hạn bán.

API nguồn hàng cung cấp danh mục, giá, tồn kho và điều kiện mua. Bot giữ bản đồng bộ gần nhất trong tệp SQLite danh mục cạnh cơ sở dữ liệu cửa hàng khi API lỗi. Với gói hỗ trợ thanh toán VND, bot bán theo giá bot shop đặt trong trang quản trị (mặc định là giá nguồn hàng), kiểm tra số dư nhập hàng và đặt hàng ở nguồn theo giá nguồn sau khi xác nhận thanh toán. Hàng tự nhập (sản phẩm và tài khoản thêm từ trang quản trị) hiện chung danh mục, trong mục thương hiệu shop chọn (để trống thì đoán theo tên), kèm mô tả trong trang chi tiết; bot bán qua chuyển khoản hoặc ví, tự giao lần lượt từng tài khoản trong kho rồi gửi hướng dẫn sử dụng nếu có; khi kho hết sau một đơn, bot báo quản trị viên nếu bật `NOTIFY_SOLDOUT`.

Khi đặt `MARKET_DB` (tệp `market.sqlite3` dùng chung) và `MARKET_ACCOUNT` (tên tài khoản web của shop), bot bán thêm gói shop lấy từ chợ của trang quản trị. Gói chỉ hiện khi giá bot từ giá tối thiểu treo trở lên, và khách chỉ đặt được khi ví chợ shop đủ trả giá chợ. Sau khi khách trả tiền, bot lấy tài khoản từ kho của người bán, trừ ví chợ shop và cộng ví chợ người bán; người bán hết hàng thì bot hoàn ví chợ và hoàn tiền vào ví khách.

Khi có `MARKET_DB`, bot không dùng `CANBOSO_API_KEY` riêng để bày bán nữa (khóa cũ chỉ để xử lý nốt các đơn nguồn đã tạo). Nguồn hàng là của quản trị viên: khóa API lưu trong `market.sqlite3`, danh mục nằm ở `source.sqlite3` cạnh đó, và mỗi gói nguồn là một gói chợ có giá chợ bằng giá nguồn. Shop lấy gói xuống treo và đặt giá như hàng chợ khác. Khi khách trả tiền, bot mua ở nguồn bằng khóa của quản trị viên; nguồn nhận đơn thì ví chợ shop bị trừ giá nguồn và cộng cho quản trị viên, nguồn hủy thì tiền về lại ví chợ shop. Không có khóa thì các gói nguồn tạm hết hàng.

`app/assets/brand-icons.json` lưu bộ emoji Telegram cho logo trên nút. Bot gắn logo trực tiếp vào nút nếu có quyền dùng emoji tùy chỉnh và dùng biểu tượng nhận diện có sẵn khi cần. Hình nhận diện lấy từ trang của từng thương hiệu cùng các bộ icon công khai. [Telegram Bot API](https://core.telegram.org/bots/api#inlinekeyboardbutton) · [Simple Icons](https://github.com/simple-icons/simple-icons) · [Lobe Icons](https://github.com/lobehub/lobe-icons) · [Devicon](https://github.com/devicons/devicon)

## Dữ liệu và kiểm thử

Dữ liệu lưu trong `data/shop-<bot_id>.sqlite3`. File chứa mã hàng và dữ liệu giao dịch, nên cần lưu bản sao ở nơi riêng tư. Dừng bot trước khi sao chép SQLite để tạo bản sao. Chỉ chạy một tiến trình polling cho mỗi bot.

```powershell
py -3 -m unittest discover -v
```

Bộ kiểm thử dùng SQLite thật cùng phản hồi giả lập của Telegram và nguồn hàng. Để thử thanh toán trên máy chủ thử nghiệm của Telegram, cần bot và tài khoản trên môi trường test của Telegram, sau đó đặt `TELEGRAM_TEST=1`. Cơ sở dữ liệu đơn hàng test được lưu riêng. [Môi trường thử nghiệm của Telegram](https://core.telegram.org/bots/features#dedicated-test-environment)

Telegram quy định dùng Stars cho hàng số bán qua bot. Khi chưa bán qua chuyển khoản, giá bán và hóa đơn của kho cửa hàng dùng Stars; khi đã bật SePay, kho cửa hàng tính giá bằng VND như danh mục nguồn hàng. Danh mục nguồn hàng hiển thị giá do nguồn cung cấp theo VND hoặc USD. [Tài liệu thanh toán hàng số của Telegram](https://core.telegram.org/bots/payments-stars)

## Đối soát SePay trên Telegram

Gửi `/sepay` trong chat riêng với bot bằng tài khoản thuộc `ADMIN_IDS`. Bot đọc tối đa năm giao dịch tiền vào gần nhất qua SePay API v2. Mỗi dòng hiện số tiền, thời điểm và mã nạp Tiệm Mã Số nếu có.

Trong `.env`, điền `SEPAY_API_TOKEN` từ SePay và `SEPAY_BANK_ACCOUNT_ID` là UUID tài khoản nhận tiền trong API v2. Với môi trường thử nghiệm, đặt `SEPAY_SANDBOX=1` và dùng token, UUID sandbox. Khởi động lại bot để nạp cấu hình. Giữ token ở máy chủ.

- [Bắt đầu với SePay API v2](https://developer.sepay.vn/vi/sepay-api/v2/bat-dau-nhanh)


## Đặt hàng SePay trên Telegram

Bot nhận thanh toán trực tiếp bằng QR theo mã đơn. Ba biến `SEPAY_QR_ACCOUNT`, `SEPAY_QR_BANK`, `SEPAY_QR_PREFIX` dùng để tạo QR, còn `SEPAY_API_TOKEN` và `SEPAY_BANK_ACCOUNT_ID` dùng để đọc tiền vào từ đúng tài khoản. Với VietinBank dùng nội dung bắt đầu bằng `SEVQR` khi SePay yêu cầu tiền tố này.

Giá bán của các gói tài khoản, nâng cấp và suất đăng ký lấy từ API nguồn hàng. Khách nhập email nhận lời mời hoặc mã tài khoản nếu gói yêu cầu. Đơn chờ nhà cung cấp hoàn tất có trạng thái **Đơn đang được xử lý**. Đơn lệch số tiền, đến muộn hoặc chưa xác định kết quả giao hàng hiển thị **Cần đối soát**.

[Quy định thanh toán hàng số của Telegram](https://core.telegram.org/bots/payments-stars)

## Nạp ví qua Binance

Điền `BINANCE_API_KEY` và `BINANCE_API_SECRET` của tài khoản nhận USDT vào `.env` trên máy chạy bot. Khóa cần quyền đọc lịch sử giao dịch. Đặt `BINANCE_USDT_VND_RATE` bằng số VND mà shop cộng cho 1 USDT. Tỷ giá, số USDT chính xác và số VND được cộng được khóa khi bot tạo yêu cầu nạp.

- **Nạp với Binance** lấy Binance User ID (UID) từ tài khoản gắn với khóa trên. Bot đối soát giao dịch nhận USDT qua Binance Pay.
- **Nạp USDT (BEP20)** bật bằng `BINANCE_BEP20_ENABLED=1`. Bot lấy địa chỉ nhận USDT trên BNB Smart Chain từ cùng tài khoản Binance và đối soát theo lịch sử nạp đã xác nhận.

Khởi động lại bot sau khi điền cấu hình. Khách nhập lượng USDT trong menu **Ví**. Bot đưa ra số USDT riêng để đối soát và hiển thị số VND sẽ cộng vào ví hiện tại. Xem phương thức, số USDT thực nhận và trạng thái trong mục **Nạp ví** tại trang quản trị. Thanh toán đến sau hạn cần đối soát.

[Lịch sử Binance Pay](https://developers.binance.com/en/docs/catalog/investment-and-services-pay/api/rest-api/~) · [Lịch sử và địa chỉ nạp Binance](https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/capital)

## Ví Telegram

Mở **Ví** bằng nút ở menu hoặc lệnh `/vi`. Chọn **Nạp tiền** và nhập số tiền VND, hoặc gửi `/nap 50000`. Bot gửi QR VietQR kèm mã nạp riêng. Ví chỉ cộng tiền khi giao dịch đến đúng tài khoản SePay, đúng mã nạp, đúng số tiền và đúng hạn hiển thị. Các khoản lệch hoặc đến muộn xuất hiện trong mục **Nạp ví** của trang quản trị để đối soát.

Với gói đủ điều kiện mua, nút **Mua ngay** hiện QR SePay. Nút **Mua qua ví** hiện số dư và yêu cầu xác nhận trước khi trừ tiền. Nếu giá nguồn hàng đổi, khách cần mở lại gói để lấy giá mới. Nếu nhà cung cấp xác nhận không nhận đơn, số tiền mua từ ví được hoàn về ví. Tình huống chưa rõ kết quả giao hàng xuất hiện ở trạng thái cần đối soát.
