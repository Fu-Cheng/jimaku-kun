// SystemAudioTap — 用 Core Audio Process Tap (macOS 14.2+) 擷取「系統正在播放的聲音」。
//
// 不需要 BlackHole 之類的虛擬音效卡，使用者照常從耳機/喇叭聽到聲音。
// 輸出：stdout 送出單聲道 float32 little-endian PCM（原始取樣率）
//       stderr 第一行是 "RATE <取樣率>"，之後是日誌。
//
// 用法：SystemAudioTap [--exclude-pid PID ...]

import AudioToolbox
import CoreAudio
import Foundation

setvbuf(stderr, nil, _IONBF, 0)

func log(_ s: String) { FileHandle.standardError.write((s + "\n").data(using: .utf8)!) }

func fail(_ msg: String, _ status: OSStatus) -> Never {
    log("ERROR \(msg) (OSStatus \(status))")
    exit(1)
}

func getProp<T>(_ obj: AudioObjectID, _ selector: AudioObjectPropertySelector, _ initial: T) -> T {
    var addr = AudioObjectPropertyAddress(
        mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain)
    var value = initial
    var size = UInt32(MemoryLayout<T>.size)
    let st = AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &value)
    if st != noErr { fail("AudioObjectGetPropertyData(\(selector))", st) }
    return value
}

/// 把 PID 轉成 Core Audio 的 process object（用於排除某些程式的聲音）
func processObject(for pid: pid_t) -> AudioObjectID? {
    var addr = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyTranslatePIDToProcessObject,
        mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    var p = pid
    var obj = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    let st = AudioObjectGetPropertyData(
        AudioObjectID(kAudioObjectSystemObject), &addr,
        UInt32(MemoryLayout<pid_t>.size), &p, &size, &obj)
    return (st == noErr && obj != kAudioObjectUnknown) ? obj : nil
}

// ---- 參數 ----
var excludePIDs: [pid_t] = []
var args = CommandLine.arguments.dropFirst()
while let a = args.first {
    args = args.dropFirst()
    if a == "--exclude-pid", let v = args.first, let pid = pid_t(v) {
        excludePIDs.append(pid); args = args.dropFirst()
    }
}
let excluded = excludePIDs.compactMap(processObject(for:))

// ---- 1. 建立全域 tap（混合所有程式的輸出，轉成立體聲）----
let tapDesc = CATapDescription(stereoGlobalTapButExcludeProcesses: excluded)
tapDesc.uuid = UUID()
tapDesc.isPrivate = true
tapDesc.muteBehavior = .unmuted  // 不要把原本的聲音靜音

var tapID = AudioObjectID(kAudioObjectUnknown)
var st = AudioHardwareCreateProcessTap(tapDesc, &tapID)
if st != noErr { fail("AudioHardwareCreateProcessTap — 需要 macOS 14.2 以上", st) }

let tapFormat: AudioStreamBasicDescription = getProp(tapID, kAudioTapPropertyFormat, AudioStreamBasicDescription())

// ---- 2. 建立一個私有的 aggregate device，把 tap 當作它的輸入 ----
let outputDevice: AudioDeviceID = getProp(
    AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyDefaultSystemOutputDevice,
    AudioDeviceID(kAudioObjectUnknown))
let outputUID: CFString = getProp(outputDevice, kAudioDevicePropertyDeviceUID, "" as CFString)

let aggDesc: [String: Any] = [
    kAudioAggregateDeviceNameKey: "字幕君 Tap",
    kAudioAggregateDeviceUIDKey: UUID().uuidString,
    kAudioAggregateDeviceMainSubDeviceKey: outputUID as String,
    kAudioAggregateDeviceIsPrivateKey: true,
    kAudioAggregateDeviceIsStackedKey: false,
    kAudioAggregateDeviceTapAutoStartKey: true,
    kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outputUID as String]],
    kAudioAggregateDeviceTapListKey: [[
        kAudioSubTapDriftCompensationKey: true,
        kAudioSubTapUIDKey: tapDesc.uuid.uuidString,
    ]],
]
var aggID = AudioObjectID(kAudioObjectUnknown)
st = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &aggID)
if st != noErr { fail("AudioHardwareCreateAggregateDevice", st) }

func cleanup() {
    AudioHardwareDestroyAggregateDevice(aggID)
    AudioHardwareDestroyProcessTap(tapID)
}

// ---- 3. IOProc：把收到的音訊混成單聲道 float32 寫到 stdout ----
let channels = Int(tapFormat.mChannelsPerFrame)
let isFloat = tapFormat.mFormatFlags & kAudioFormatFlagIsFloat != 0
let nonInterleaved = tapFormat.mFormatFlags & kAudioFormatFlagIsNonInterleaved != 0
if !isFloat || tapFormat.mBitsPerChannel != 32 {
    log("ERROR 不支援的 tap 格式：flags=\(tapFormat.mFormatFlags) bits=\(tapFormat.mBitsPerChannel)")
    cleanup(); exit(1)
}

let stdout = FileHandle.standardOutput
let ioQueue = DispatchQueue(label: "tap.io", qos: .userInteractive)
var procID: AudioDeviceIOProcID?

st = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, ioQueue) { _, inInputData, _, _, _ in
    let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inInputData))
    guard abl.count > 0, let first = abl[0].mData else { return }

    var mono: [Float]
    if nonInterleaved {
        // 每個 buffer 一個聲道
        let frames = Int(abl[0].mDataByteSize) / MemoryLayout<Float>.size
        mono = [Float](repeating: 0, count: frames)
        let n = Float(abl.count)
        for buf in abl {
            guard let d = buf.mData?.assumingMemoryBound(to: Float.self) else { continue }
            for i in 0..<frames { mono[i] += d[i] / n }
        }
    } else {
        let ch = max(1, Int(abl[0].mNumberChannels))
        let frames = Int(abl[0].mDataByteSize) / MemoryLayout<Float>.size / ch
        let d = first.assumingMemoryBound(to: Float.self)
        mono = [Float](repeating: 0, count: frames)
        for i in 0..<frames {
            var s: Float = 0
            for c in 0..<ch { s += d[i * ch + c] }
            mono[i] = s / Float(ch)
        }
    }
    mono.withUnsafeBufferPointer { p in
        do { try stdout.write(contentsOf: Data(buffer: p)) } catch { cleanup(); exit(0) }  // Python 端關閉
    }
}
if st != noErr { cleanup(); fail("AudioDeviceCreateIOProcIDWithBlock", st) }

st = AudioDeviceStart(aggID, procID)
if st != noErr { cleanup(); fail("AudioDeviceStart", st) }

log("RATE \(Int(tapFormat.mSampleRate))")
log("INFO tap 啟動：\(channels)ch \(Int(tapFormat.mSampleRate))Hz, 輸出裝置 \(outputUID)")

// ---- 收到 SIGINT/SIGTERM 時清理 ----
signal(SIGPIPE, SIG_IGN)
for sig in [SIGINT, SIGTERM] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler {
        AudioDeviceStop(aggID, procID)
        if let p = procID { AudioDeviceDestroyIOProcID(aggID, p) }
        cleanup()
        exit(0)
    }
    src.resume()
    _ = Unmanaged.passRetained(src as AnyObject)
}
dispatchMain()
