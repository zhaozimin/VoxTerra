@preconcurrency import AVFoundation

/*
 * [INPUT]: 依赖 AVFoundation 的 AVAudioEngine 与 AVAudioConverter
 * [OUTPUT]: 对外提供 NativeMicRecorder：录够若干秒有声的部分，交出一份 16kHz 单声道临时 WAV
 * [POS]: 声纹名录的朗读采集，由 WorkshopEngine 使用，用完即删。与实时引擎的录音是两路，互不占用
 * [PROTOCOL]: 变更时更新此头部，然后检查 CLAUDE.md
 */
@MainActor
final class NativeMicRecorder {
    struct Failure: LocalizedError {
        let reason: String
        var errorDescription: String? { reason }
    }

    private static let rate = 16000.0

    private let engine = AVAudioEngine()
    private let targetSeconds: Double
    private let floorDbfs: Float
    private let onProgress: (_ voicedSec: Double, _ level: Double) -> Void
    private let onFinish: (Result<URL, Error>) -> Void
    private var voiced: [Float] = []
    private var shownAt = Date.distantPast
    private var ended = false
    private var observer: NSObjectProtocol?

    init(targetSeconds: Double, floorDbfs: Float = -45,
         onProgress: @escaping (_ voicedSec: Double, _ level: Double) -> Void,
         onFinish: @escaping (Result<URL, Error>) -> Void) {
        (self.targetSeconds, self.floorDbfs, self.onProgress, self.onFinish) = (targetSeconds, floorDbfs, onProgress, onFinish)
    }

    func start() throws {
        let input = engine.inputNode, native = input.outputFormat(forBus: 0)
        guard native.channelCount > 0, native.sampleRate > 0,
              let target = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Self.rate, channels: 1, interleaved: false),
              let converter = AVAudioConverter(from: native, to: target)
        else { throw Failure(reason: "没有找到可用的麦克风") }

        // 音频线程只做换算，其余都回主线程：在音频回调里停引擎，会和回调自己互相等死
        input.installTap(onBus: 0, bufferSize: 1024, format: native) { [weak self] buffer, _ in
            guard let sound = Self.convert(buffer, with: converter, to: target) else { return }
            DispatchQueue.main.async { MainActor.assumeIsolated { self?.hear(sound) } }
        }
        observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange, object: engine, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.end(.failure(Failure(reason: "麦克风换了或断开了，请重新录一次"))) }
        }
        engine.prepare()
        do { try engine.start() } catch {
            close()
            throw error
        }
    }

    func cancel() {
        ended = true
        close()
    }

    private nonisolated static func convert(_ buffer: AVAudioPCMBuffer, with converter: AVAudioConverter, to format: AVAudioFormat) -> [Float]? {
        let frames = AVAudioFrameCount(Double(buffer.frameLength) * format.sampleRate / buffer.format.sampleRate) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames) else { return nil }
        var given = false
        converter.convert(to: out, error: nil) { _, status in
            status.pointee = given ? .noDataNow : .haveData
            defer { given = true }
            return given ? nil : buffer
        }
        return out.frameLength > 0 ? Array(UnsafeBufferPointer(start: out.floatChannelData![0], count: Int(out.frameLength))) : nil
    }

    private func hear(_ sound: [Float]) {
        guard !ended else { return }
        let power = sound.reduce(0) { $0 + $1 * $1 } / Float(sound.count)
        let dbfs = 10 * log10(max(power, 1e-12))
        if dbfs > floorDbfs { voiced += sound }
        let sec = Double(voiced.count) / Self.rate
        if sec >= targetSeconds {
            end(Result { try Self.save(voiced) })
        } else if Date().timeIntervalSince(shownAt) > 0.08 {
            shownAt = Date()
            onProgress(sec, Double(min(1, max(0, (dbfs + 55) / 40))))
        }
    }

    private func end(_ result: Result<URL, Error>) {
        guard !ended else { return }
        ended = true
        close()
        onFinish(result)
    }

    private func close() {
        if let observer { NotificationCenter.default.removeObserver(observer) }
        observer = nil
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        voiced = []
    }

    private static func save(_ sound: [Float]) throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("yanrang_enroll_\(UUID().uuidString).wav")
        let settings: [String: Any] = [AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: rate, AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16]
        let file = try AVAudioFile(forWriting: url, settings: settings)
        let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: AVAudioFrameCount(sound.count))!
        buffer.frameLength = buffer.frameCapacity
        sound.withUnsafeBufferPointer { buffer.floatChannelData![0].update(from: $0.baseAddress!, count: sound.count) }
        try file.write(from: buffer)
        return url
    }
}
