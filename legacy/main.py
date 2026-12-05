import threading
import pyaudio
import time
from queue import Queue

class Translator:
    def __init__(self):
        pass

    def translate(self, text):
        # 這裡僅作為範例，實際翻譯功能需要使用翻譯API或庫來實現
        translated_text = f"Translated: {text}"
        return translated_text

class Recorder:
    def __init__(self, chunk_queue):
        self.chunk = 1024
        self.format = pyaudio.paInt16
        self.channels = 2
        self.rate = 16000
        self.p = pyaudio.PyAudio()
        self.chunk_queue = chunk_queue
        self.is_recording = False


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
        stream = audio.open(format=FORMAT,
                    channels=CHANNELS,
                    rate=RATE,
                    input=True,
                    input_device_index=device_index,
                    frames_per_buffer=CHUNK)

    def start_recording(self):
        self.is_recording = True
        stream = self.p.open(format=self.format,
                             channels=self.channels,
                             rate=self.rate,
                             input=True,
                             frames_per_buffer=self.chunk)
        print("Recording...")
        while self.is_recording:
            data = stream.read(self.chunk)
            self.chunk_queue.put(data)

        stream.stop_stream()
        stream.close()
        self.p.terminate()
        print("Recording stopped.")

    def stop_recording(self):
        self.is_recording = False

class RealTimeTranslator:
    def __init__(self):
        self.chunk_queue = Queue()
        self.recorder = Recorder(self.chunk_queue)
        self.translator = Translator()
        self.is_translating = False

    def start(self):
        recording_thread = threading.Thread(target=self.recorder.start_recording)
        translation_thread = threading.Thread(target=self.translate_chunks)

        self.is_translating = True
        recording_thread.start()
        translation_thread.start()

        return recording_thread, translation_thread

    def stop(self):
        self.recorder.stop_recording()
        self.is_translating = False

    def translate_chunks(self):
        while self.is_translating or not self.chunk_queue.empty():
            if not self.chunk_queue.empty():
                chunk = self.chunk_queue.get()
                translated_text = self.translator.translate(f"Simulated text for chunk: {len(chunk)}")
                print(translated_text)
            else:
                time.sleep(0.1)

if __name__ == "__main__":
    rt_translator = RealTimeTranslator()
    recording_thread, translation_thread = rt_translator.start()

    # 持續錄音和翻譯10秒
    time.sleep(10)
    rt_translator.stop()

    # 等待所有線程結束
    recording_thread.join()
    translation_thread.join()
