import Foundation



enum APIError: Error, @unchecked Sendable {
  case serviceDown
  case timeout
  case httpStatus(Int, body: String?)
  case decoding(DecodingError, endpoint: String)
  case transport(URLError)
}

struct APIReadTimeoutPolicy: Equatable, Sendable {
  let request: TimeInterval
  let resource: TimeInterval

  static let local = APIReadTimeoutPolicy(request: 15, resource: 20)
  static let remote = APIReadTimeoutPolicy(request: 15, resource: 20)

  static func forBaseURL(_ base: URL) -> APIReadTimeoutPolicy {
    ServiceLocality.isLoopback(base) ? .local : .remote
  }
}

struct APIHealthTimeoutPolicy: Equatable, Sendable {
  let request: TimeInterval
  let resource: TimeInterval

  static let local = APIHealthTimeoutPolicy(request: 3, resource: 5)
  static let remote = APIHealthTimeoutPolicy(request: 15, resource: 20)

  static func forBaseURL(_ base: URL) -> APIHealthTimeoutPolicy {
    ServiceLocality.isLoopback(base) ? .local : .remote
  }
}

private enum ServiceLocality {
  static func isLoopback(_ base: URL) -> Bool {
    let host = base.host ?? "127.0.0.1"
    return ["127.0.0.1", "localhost", "::1"].contains(host)
  }
}



struct APIClient: @unchecked Sendable {
  let base: URL
  let isRemote: Bool
  private let healthSession: URLSession
  private let session: URLSession
  private let probeSession: URLSession

  init() {
    let local = URL(string: "http://127.0.0.1:2455")!
    let configured = UserDefaults.standard.string(forKey: "baseURL").flatMap { URL(string: $0) }
    let envConfigured = ProcessInfo.processInfo.environment["AGENT_LB_BASE_URL"].flatMap { URL(string: $0) }
    let resolved = configured ?? envConfigured ?? local
    self.base = resolved
    self.isRemote = !ServiceLocality.isLoopback(resolved)

    let healthPolicy = APIHealthTimeoutPolicy.forBaseURL(resolved)
    let healthConfig = URLSessionConfiguration.ephemeral
    healthConfig.timeoutIntervalForRequest = healthPolicy.request
    healthConfig.timeoutIntervalForResource = healthPolicy.resource
    healthConfig.waitsForConnectivity = false
    self.healthSession = URLSession(configuration: healthConfig)

    let readPolicy = APIReadTimeoutPolicy.forBaseURL(resolved)
    let config = URLSessionConfiguration.ephemeral
    config.timeoutIntervalForRequest = readPolicy.request
    config.timeoutIntervalForResource = readPolicy.resource
    config.waitsForConnectivity = false
    self.session = URLSession(configuration: config)




    let probeConfig = URLSessionConfiguration.ephemeral
    probeConfig.timeoutIntervalForRequest = 30
    probeConfig.timeoutIntervalForResource = 45
    probeConfig.waitsForConnectivity = false
    self.probeSession = URLSession(configuration: probeConfig)
  }



  static func makeDecoder() -> JSONDecoder {
    let decoder = JSONDecoder()
    decoder.dateDecodingStrategy = .custom { d in
      let container = try d.singleValueContainer()
      let s = try container.decode(String.self)
      if let date = Format.iso8601Frac.date(from: s) { return date }
      if let date = Format.iso8601.date(from: s) { return date }
      throw DecodingError.dataCorruptedError(
        in: container,
        debugDescription: "Cannot parse date: \(s)"
      )
    }
    return decoder
  }



  func health() async throws {
    let (_, response) = try await fetch(path: "/health", on: healthSession)
    try assertOK(response, endpoint: "/health")
  }

  func ready() async throws -> Bool {
    do {
      let (_, response) = try await fetch(path: "/health/ready", on: healthSession)
      guard let http = response as? HTTPURLResponse else { return false }
      return http.statusCode == 200
    } catch APIError.httpStatus(503, _) {
      return false
    }
  }

  func startupComplete() async throws -> Bool {
    do {
      let (_, response) = try await fetch(path: "/health/startup", on: healthSession)
      guard let http = response as? HTTPURLResponse else { return false }
      return http.statusCode == 200
    } catch APIError.httpStatus(503, _) {
      return false
    }
  }



  func accounts() async throws -> AccountsResponse {
    try await get("/api/accounts")
  }

  func seatAccounts() async throws -> SeatAccountsResponse {
    try await get("/api/pools/seat-accounts")
  }

  func pools() async throws -> PoolsDocument {
    try await get("/api/pools")
  }


  func poolsPlan() async throws -> PoolPlan? {
    let (data, response) = try await fetch(path: "/api/pools/plan")
    if let http = response as? HTTPURLResponse, http.statusCode == 404 {
      return nil
    }
    try assertOK(response, endpoint: "/api/pools/plan")
    do {
      return try Self.makeDecoder().decode(PoolPlan.self, from: data)
    } catch let e as DecodingError {
      throw APIError.decoding(e, endpoint: "/api/pools/plan")
    }
  }

  func usageSummary(provider: String? = nil) async throws -> UsageSummary {
    guard let provider else { return try await get("/api/usage/summary") }
    return try await get("/api/usage/summary?provider=\(provider)")
  }

  func googleUsage() async throws -> GoogleUsage {
    try await get("/api/usage/gemini")
  }

  func projections() async throws -> ProjectionsResponse {
    try await get("/api/dashboard/projections")
  }

  func requestLogs(limit: Int) async throws -> RequestLogsResponse {
    try await get("/api/request-logs?limit=\(limit)&includeTotal=false")
  }

  func runtimeVersion() async throws -> RuntimeVersion {
    try await get("/api/runtime/version")
  }

  func pauseAccount(_ id: String) async throws {
    try await post("/api/accounts/\(id)/pause")
  }

  func reactivateAccount(_ id: String) async throws {
    try await post("/api/accounts/\(id)/reactivate")
  }

  func probeAccount(_ id: String) async throws -> AccountProbeResponse {
    try await postDecoding("/api/accounts/\(id)/probe")
  }

  func checkSubscription(_ id: String) async throws -> AccountSubscriptionCheckResponse {
    try await postDecoding("/api/accounts/\(id)/subscription/check")
  }



  func resetCredits(_ id: String) async throws -> ResetCreditInventory {
    try await get("/api/accounts/\(id)/rate-limit-reset-credits")
  }

  func redeemResetCredit(_ id: String, creditId: String, overrideLimits: Bool) async throws -> AccountResetCreditConsumeResponse {
    let body = try JSONSerialization.data(withJSONObject: [
      "creditId": creditId, "overrideDailyLimit": overrideLimits, "overrideWeeklyLimit": overrideLimits
    ])
    return try await postDecoding("/api/accounts/\(id)/rate-limit-reset-credits/consume", body: body)
  }



  private func get<T: Decodable>(_ path: String) async throws -> T {
    let (data, response) = try await fetch(path: path)
    try assertDashboardOK(response, data: data)
    do {
      return try Self.makeDecoder().decode(T.self, from: data)
    } catch let e as DecodingError {
      throw APIError.decoding(e, endpoint: path)
    }
  }

  private func post(_ path: String) async throws {
    let url = URL(string: path, relativeTo: base) ?? base.appendingPathComponent(path)
    var request = URLRequest(url: url)
    request.httpMethod = "POST"
    let (_, response) = try await executeRequest(request, on: session)
    try assertOK(response, endpoint: path)
  }



  private func postDecoding<T: Decodable>(_ path: String, body: Data? = nil) async throws -> T {
    let url = URL(string: path, relativeTo: base) ?? base.appendingPathComponent(path)
    var request = URLRequest(url: url)
    request.httpMethod = "POST"
    request.httpBody = body
    if body != nil { request.setValue("application/json", forHTTPHeaderField: "Content-Type") }
    let (data, response) = try await executeRequest(request, on: probeSession)
    if let http = response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
      let message = (try? JSONDecoder().decode(DashboardErrorEnvelope.self, from: data))?.error?.message
      throw APIError.httpStatus(http.statusCode, body: message)
    }
    do {
      return try Self.makeDecoder().decode(T.self, from: data)
    } catch let e as DecodingError {
      throw APIError.decoding(e, endpoint: path)
    }
  }

  private func fetch(path: String, on requestSession: URLSession? = nil) async throws -> (Data, URLResponse) {
    let url = URL(string: path, relativeTo: base) ?? base.appendingPathComponent(path)
    let request = URLRequest(url: url)
    return try await executeRequest(request, on: requestSession ?? session)
  }

  private static let callerKey: String? = {
    let path = FileManager.default.homeDirectoryForCurrentUser
      .appendingPathComponent(".agent-rails/custody/agent-secret/agent-lb-key-menubar").path
    guard let raw = try? String(contentsOfFile: path, encoding: .utf8) else { return nil }
    let value = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    return value.hasPrefix("sk-clb-") ? value : nil
  }()

  private func executeRequest(
    _ request: URLRequest,
    on session: URLSession
  ) async throws -> (Data, URLResponse) {
    var request = request
    if let key = Self.callerKey, request.value(forHTTPHeaderField: "Authorization") == nil {
      request.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
    }
    do {
      return try await session.data(for: request)
    } catch let urlError as URLError {
      switch urlError.code {
      case .cannotConnectToHost, .networkConnectionLost, .cannotFindHost:
        throw APIError.serviceDown
      case .timedOut:
        throw APIError.timeout
      default:
        throw APIError.transport(urlError)
      }
    }
  }

  private func assertOK(_ response: URLResponse, endpoint: String) throws {
    guard let http = response as? HTTPURLResponse else { return }
    guard (200..<300).contains(http.statusCode) else {
      throw APIError.httpStatus(http.statusCode, body: nil)
    }
  }
}

private struct DashboardErrorEnvelope: Decodable {
  struct Detail: Decodable { let message: String? }
  let error: Detail?
}

extension APIClient {
  private func assertDashboardOK(_ response: URLResponse, data: Data) throws {
    if let http = response as? HTTPURLResponse, !(200..<300).contains(http.statusCode) {
      let message = (try? JSONDecoder().decode(DashboardErrorEnvelope.self, from: data))?.error?.message
      throw APIError.httpStatus(http.statusCode, body: message)
    }
  }
}
