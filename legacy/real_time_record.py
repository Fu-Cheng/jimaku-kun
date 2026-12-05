import pyaudio
import wave
import numpy as np
import matplotlib.pyplot as plt

# 設定音頻參數
FORMAT = pyaudio.paInt16
CHANNELS = 2
RATE = 16000
CHUNK = 1024
RECORD_SECONDS = 10
OUTPUT_FILENAME = "output.wav"
GAIN = 1.0  # 增益倍数

# 初始化 pyaudio
audio = pyaudio.PyAudio()

# 列出所有可用的音頻設備
print("可用的音頻設備:")
for i in range(audio.get_device_count()):
    dev = audio.get_device_info_by_index(i)
    print(f"{i}: {dev['name']}")

# 找到 BlackHole 2ch 設備的索引
device_index = None
for i in range(audio.get_device_count()):
    dev = audio.get_device_info_by_index(i)
    if "BlackHole 2ch" in dev['name']:
        device_index = i
        break

if device_index is None:
    raise ValueError("找不到 BlackHole 2ch 設備")

# 打開音頻流
stream = audio.open(format=FORMAT,
                    channels=CHANNELS,
                    rate=RATE,
                    input=True,
                    input_device_index=device_index,
                    frames_per_buffer=CHUNK)

print("開始錄音...")

frames = []

# 擷取音頻數據
for i in range(0, int(RATE / CHUNK * RECORD_SECONDS)):
    data = stream.read(CHUNK)
    audio_data = np.frombuffer(data, dtype=np.int16)
    # 增加音量
    audio_data = np.int16(audio_data * GAIN)
    frames.append(audio_data.tobytes())

print("錄音結束")

# 停止和關閉音頻流
stream.stop_stream()
stream.close()
audio.terminate()

# 將錄音數據寫入文件
with wave.open(OUTPUT_FILENAME, 'wb') as wf:
    wf.setnchannels(CHANNELS)
    wf.setsampwidth(audio.get_sample_size(FORMAT))
    wf.setframerate(RATE)
    wf.writeframes(b''.join(frames))

print(f"錄音保存為 {OUTPUT_FILENAME}")

# 檢查錄音文件大小
import os
file_size = os.path.getsize(OUTPUT_FILENAME)
print(f"錄音文件大小: {file_size} bytes")

# 读取 WAV 文件並繪製波形圖
with wave.open(OUTPUT_FILENAME, 'rb') as wf:
    # 获取音频参数
    n_channels = wf.getnchannels()
    sampwidth = wf.getsampwidth()
    framerate = wf.getframerate()
    n_frames = wf.getnframes()
    audio_data = wf.readframes(n_frames)

# 将音频数据转换为 numpy 数组
audio_samples = np.frombuffer(audio_data, dtype=np.int16)

# 生成时间轴
time_axis = np.linspace(0, len(audio_samples) / framerate, num=len(audio_samples))

# 绘制波形图
plt.figure(figsize=(10, 6))
plt.plot(time_axis, audio_samples, label="Audio Signal")
plt.title("Waveform of Recorded Audio")
plt.xlabel("Time [s]")
plt.ylabel("Amplitude")
plt.legend()
plt.show()
