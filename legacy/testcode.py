import pychrome
import requests
import os

# 創建一個瀏覽器實例，連接到正在運行的 Chrome 實例
browser = pychrome.Browser(url="http://127.0.0.1:9222")

# 創建一個新的標籤
tab = browser.new_tab()

# 設置我們將保存影片的目錄
save_dir = "./videos"
os.makedirs(save_dir, exist_ok=True)

# 定義一個事件處理函數，用於處理和輸出攔截到的網絡請求
def request_intercepted(request):
    url = request.get('request', {}).get('url', '')
    # 篩選出包含特定資源類型的請求，例如 '.mp4', '.m3u8' 等影片文件
    if ".mp4" in url or ".m3u8" in url:
        print("Intercepted video request:", url)

        # 下載該影片
        try:
            video_data = requests.get(url, stream=True)
            file_name = url.split("/")[-1]
            file_path = os.path.join(save_dir, file_name)
            
            with open(file_path, 'wb') as f:
                for chunk in video_data.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            
            print(f"Video saved to {file_path}")
        except Exception as e:
            print(f"Failed to download video {url}: {e}")

# 設置網絡請求攔截事件處理函數
tab.Network.requestWillBeSent = request_intercepted

# 啟動標籤
tab.start()

# 啟用網絡請求監聽
tab.Network.enable()

# 導航到某個特定頁面，開始監聽和攔截
tab.Page.navigate(url="https://www.youtube.com/watch?v=xqJDbCTKp-c", _timeout=5)

# 保持連接一段時間，擷取數據
tab.wait(10)

# 關閉標籤
tab.stop()

# 關閉瀏覽器標籤
browser.close_tab(tab)
