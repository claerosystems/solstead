import Foundation

/// The owner's pause of automatic (motion) recording, from `events.pause` in the status or
/// `/v1/pause`. While paused, motion records no clips and sends no texts.
public struct RecordingPause: Decodable, Equatable, Sendable {
    public let paused: Bool
    public let sinceUnix: Int?
    /// nil while paused until the owner resumes.
    public let untilUnix: Int?
    public let remainingSeconds: Int?

    public init(paused: Bool, sinceUnix: Int? = nil, untilUnix: Int? = nil, remainingSeconds: Int? = nil) {
        self.paused = paused
        self.sinceUnix = sinceUnix
        self.untilUnix = untilUnix
        self.remainingSeconds = remainingSeconds
    }

    public var until: Date? { untilUnix.map { Date(timeIntervalSince1970: TimeInterval($0)) } }

    /// The lengths the app offers.
    public enum Length: Hashable, CaseIterable, Identifiable, Sendable {
        case fiveMinutes, thirtyMinutes, oneHour, oneDay, untilResumed

        public var id: Self { self }

        /// nil pauses until the owner resumes.
        public var minutes: Int? {
            switch self {
            case .fiveMinutes: return 5
            case .thirtyMinutes: return 30
            case .oneHour: return 60
            case .oneDay: return 1440
            case .untilResumed: return nil
            }
        }

        public var label: String {
            switch self {
            case .fiveMinutes: return "5 minutes"
            case .thirtyMinutes: return "30 minutes"
            case .oneHour: return "1 hour"
            case .oneDay: return "1 day"
            case .untilResumed: return "Until I resume"
            }
        }
    }

    /// "Paused until 3:45 PM", "Paused until tomorrow, 9:10 AM" or "Paused until you resume".
    public func summary(now: Date = Date(), calendar: Calendar = .current) -> String {
        guard paused else { return "Recording automatically" }
        guard let until else { return "Paused until you resume" }
        let time = until.formatted(date: .omitted, time: .shortened)
        if calendar.isDate(until, inSameDayAs: now) { return "Paused until \(time)" }
        if let tomorrow = calendar.date(byAdding: .day, value: 1, to: now), calendar.isDate(until, inSameDayAs: tomorrow) {
            return "Paused until tomorrow, \(time)"
        }
        return "Paused until \(until.formatted(date: .abbreviated, time: .shortened))"
    }

    /// "4:59 left", "1:02:30 left" or "23 h 10 min left"; nil when not timed.
    public func remaining(now: Date = Date()) -> String? {
        guard paused, let until else { return nil }
        let seconds = max(Int(until.timeIntervalSince(now).rounded(.up)), 0)
        let hours = seconds / 3600, minutes = (seconds % 3600) / 60, rest = seconds % 60
        if hours >= 2 { return "\(hours) h \(minutes) min left" }
        if hours > 0 { return String(format: "%d:%02d:%02d left", hours, minutes, rest) }
        return String(format: "%d:%02d left", minutes, rest)
    }
}

/// Body of `PUT /v1/pause`: `{"minutes": 30}`, or `{"minutes": null}` to pause until resumed.
public struct PauseRequest: Encodable, Equatable, Sendable {
    public var minutes: Int?

    public init(_ length: RecordingPause.Length) {
        minutes = length.minutes
    }

    private enum CodingKeys: String, CodingKey { case minutes }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(minutes, forKey: .minutes)  // null is meaningful: until resumed
    }
}
