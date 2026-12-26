import Foundation
import AVFoundation

/*
 * [INPUT]: 依赖 Foundation/AVFoundation(AVAudioEngine + AVAudioConverter)
 * [OUTPUT]: 对外提供 NativeMicRecorder（原生 16kHz 单声道有效人声采集器，实时回调 dBFS 电平并落盘临时 WAV 供声纹提取）
 * [POS]: mac/YanRang 麦克风声纹采集层，被 WorkshopEngine 调用；规避 PortAudio 阻塞读死锁与子进程 TCC 权限崩溃
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */

final class NativeMicRecorder: @unchecked Sendable {
    private let engine = AVAudioEngine()
    private let lock = NSLock()
    private let targetSeconds: Double
    private let floorDbfs: Double
    private let onProgress: @Sendable (Double, Double) -> Void
    private let onFinish: @Sendable (URL) -> Void
    private let onError: @Sendable (String) -> Void

    private var samples: [Float] = []
    private var finished = false
    private var lastEmit: CFAbsoluteTime = 0

    init(
        targetSeconds: Double,
        floorDbfs: Double = -45.0,
        onProgress: @escaping @Sendable (Double, Double) -> Void,
        onFinish: @escaping @Sendable (URL) -> Void,
        onError: @escaping @Sendable (String) -> Void
    ) {
        self.targetSeconds = targetSeconds
        self.floorDbfs = floorDbfs
        self.onProgress = onProgress
        self.onFinish = onFinish
        self.onError = onError
    }

    func start() throws {
        let input = engine.inputNode
        let hwFormat = input.outputFormat(forBus: 0)
        guard hwFormat.channelCount > 0, hwFormat.sampleRate > 0 else {
            throw NSError(domain: "YanRangMic", code: 1, userInfo: [NSLocalizedDescriptionKey: "未检测到可用麦克风输入设备"])
        }
        guard let targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatFloat32, sampleRate: 16000, channels: 1, interleaved: false
        ), let converter = AVAudioConverter(from: hwFormat, to: targetFormat) else {
            throw NSError(domain: "YanRangMic", code: 2, userInfo: [NSLocalizedDescriptionKey: "音频重采样初始化失败"])
        }

        let ratio = 16000.0 / hwFormat.sampleRate
        input.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { [weak self] buffer, _ in
            guard let self else { return }
            let outFrames = AVAudioFrameCount(max(64, ceil(Double(buffer.frameLength) * ratio) + 32))
            guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outFrames) else { return }
            var err: NSError?
            var consumed = false
            converter.convert(to: outBuf, error: &err) { _, outStatus in
                if consumed {
                    outStatus.pointee = .noDataNow
                    return nil
                }
                consumed = true
                outStatus.pointee = .haveData
                return buffer
            }
            guard err == nil, outBuf.frameLength > 0, let ptr = outBuf.floatChannelData?[0] else { return }
            let count = Int(outBuf.frameLength)
            var sumSq: Double = 0
            for i in 0..<count {
                let v = Double(ptr[i])
                sumSq += v * v
            }
            let rms = sqrt(sumSq / Double(count))
            let dbfs = 20.0 * log10(max(rms, 1e-6))
            let level = min(1.0, max(0.0, (dbfs + 55.0) / 40.0))

            var voicedSecNow = 0.0
            var shouldEmit = false

            self.lock.lock()
            if !self.finished {
                if dbfs > self.floorDbfs {
                    let chunk = UnsafeBufferPointer(start: ptr, count: count)
                    self.samples.append(contentsOf: chunk)
                }
                voicedSecNow = Double(self.samples.count) / 16000.0
                let now = CFAbsoluteTimeGetCurrent()
                if now - self.lastEmit >= 0.08 {
                    self.lastEmit = now
                    shouldEmit = true
                }
                if voicedSecNow >= self.targetSeconds {
                    self.finished = true
                    let captured = self.samples
                    self.samples.removeAll(keepingCapacity: false)
                    self.lock.unlock()
                    self.stopEngine()
                    do {
                        let url = try Self.writeTempWav16k(samples: captured)
                        self.onProgress(self.targetSeconds, 0.0)
                        self.onFinish(url)
                    } catch {
                        self.onError("写入临时声纹缓冲失败：\(error.localizedDescription)")
                    }
                    return
                }
            }
            self.lock.unlock()

            if shouldEmit {
                self.onProgress(voicedSecNow, level)
            }
        }

        engine.prepare()
        try engine.start()
    }

    func cancel() {
        lock.lock()
        finished = true
        samples.removeAll(keepingCapacity: false)
        lock.unlock()
        stopEngine()
    }

    private func stopEngine() {
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
    }

    private static func writeTempWav16k(samples: [Float]) throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("yanrang_enroll_\(UUID().uuidString).wav")
        let sr: UInt32 = 16000
        let dataBytes = UInt32(samples.count * 2)
        var data = Data(capacity: 44 + Int(dataBytes))
        func appendLE<T: FixedWidthInteger>(_ val: T) {
            var le = val.littleEndian
            withUnsafeBytes(of: &le) { data.append(contentsOf: $0) }
        }
        data.append(contentsOf: "RIFF".utf8)
        appendLE(UInt32(36) + dataBytes)
        data.append(contentsOf: "WAVEfmt ".utf8)
        appendLE(UInt32(16))
        appendLE(UInt16(1))
        appendLE(UInt16(1))
        appendLE(sr)
        appendLE(sr * 2)
        appendLE(UInt16(2))
        appendLE(UInt16(16))
        data.append(contentsOf: "data".utf8)
        appendLE(dataBytes)
        for s in samples {
            let clamped = max(-1.0, min(1.0, s))
            appendLE(Int16(clamped * 32767.0))
        }
        try data.write(to: url, options: .atomic)
        return url
    }
}
