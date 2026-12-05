import SolsteadKit

/// Pausing automatic (motion) recording, and the motion texts with it, for a while.
extension ControllerModel {
    var recordingPause: RecordingPause? { status?.events?.pause }

    func pauseRecording(_ length: RecordingPause.Length) async {
        await perform {
            let client = try connected()
            let pause = try await client.pauseRecording(length)
            try await load(with: client)
            message = (status?.events?.pause ?? pause).summary() + ". Motion won't record or send texts."
        }
    }

    func resumeRecording() async {
        await perform {
            let client = try connected()
            _ = try await client.resumeRecording()
            try await load(with: client)
            message = "Automatic recording resumed."
        }
    }
}
