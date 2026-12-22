import AVFoundation
import SwiftUI

/// Plays a stretch of a recording's track: one voice at a time, to its end or a second press.
@MainActor
final class VoicePlayer: ObservableObject {
    @Published private(set) var playing: VoiceSample?
    private var player: AVAudioPlayer?
    private var end: Task<Void, Never>?

    func toggle(_ sample: VoiceSample) {
        let again = playing == sample
        stop()
        guard !again,
            let player = try? AVAudioPlayer(contentsOf: URL(fileURLWithPath: sample.path))
        else { return }
        player.currentTime = min(sample.start, player.duration)
        guard player.play() else { return }
        self.player = player
        playing = sample
        end = Task { [weak self] in
            try? await Task.sleep(for: .seconds(sample.seconds))
            if !Task.isCancelled { self?.stop() }
        }
    }

    func stop() {
        end?.cancel()
        end = nil
        player?.stop()
        player = nil
        playing = nil
    }
}
