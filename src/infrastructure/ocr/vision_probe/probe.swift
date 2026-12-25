import Foundation
import CryptoKit
import Vision
import ImageIO
import CoreGraphics
import CoreText
import Darwin
import Dispatch

func posixCanonicalPath(_ value: String) -> String {
    guard let pointer = realpath(value,nil) else { fail("POSIX_REALPATH_FAILED_" + String(errno)) }
    defer { free(pointer) }
    return String(cString:pointer)
}
func controlledRoot() -> URL {
    guard let value = ProcessInfo.processInfo.environment["OCR_PROBE_ROOT"], value.hasPrefix("/private/tmp/codex-vision-ab-run-") else { fail("ROOT_REQUIRED") }
    let url = URL(fileURLWithPath:value)
    guard posixCanonicalPath(value) == value else { fail("ROOT_POSIX_CANONICAL_MISMATCH") }
    do {
        let attributes = try FileManager.default.attributesOfItem(atPath:value)
        guard attributes[.type] as? FileAttributeType == .typeDirectory,
              (attributes[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
              (attributes[.posixPermissions] as? NSNumber)?.intValue == 0o700 else { fail("ROOT_ATTRIBUTES") }
    } catch { fail("ROOT_STAT",error) }
    return url
}
func inputURL(_ kind: String) -> URL {
    guard ["text","blank"].contains(kind) else { fail("INPUT_KIND") }
    _ = controlledRoot()
    guard let rawRoot = ProcessInfo.processInfo.environment["OCR_PROBE_ROOT"] else { fail("ROOT_REQUIRED") }
    let path = rawRoot + "/" + kind + ".png"
    guard posixCanonicalPath(path) == path else { fail("INPUT_SYMLINK") }
    let url = URL(fileURLWithPath:path)
    do {
        let attrs = try FileManager.default.attributesOfItem(atPath:path)
        guard attrs[.type] as? FileAttributeType == .typeRegular,
              (attrs[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
              (attrs[.posixPermissions] as? NSNumber)?.intValue == 0o600 else { fail("INPUT_ATTRIBUTES") }
    } catch { fail("INPUT_STAT",error) }
    return url
}

func emit(_ value: [String: Any]) {
    do {
        let data = try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])
        FileHandle.standardOutput.write(data)
        FileHandle.standardOutput.write(Data([10]))
    } catch { fputs("JSON_ENCODING_FAILED\n", stderr); exit(70) }
}
func fail(_ code: String, _ error: Error? = nil) -> Never {
    let e = error as NSError?
    emit(["schema":1,"status":"FAIL","code":code,"domain":e?.domain ?? "unavailable","error_code":e?.code ?? 0,"message":e?.localizedDescription ?? "unavailable"])
    exit(1)
}
let args = Array(CommandLine.arguments.dropFirst())
guard let mode = args.first else { fail("MODE_REQUIRED") }
let root = controlledRoot()
if mode == "fail" { fail("INDUCED_FAILURE") }
if mode == "sleep" { sleep(30); exit(0) }
if mode == "flood" { while true { FileHandle.standardOutput.write(Data(repeating:65,count:65536)) } }
if mode == "rss" {
    var chunks: [Data] = []
    while true { chunks.append(Data(repeating:0x55,count:8*1024*1024)); usleep(50000) }
}
if mode == "hold-pipe" {
    // posix_spawn with nil attributes inherits this process group and standard streams.
    // The child is this fixed binary in its fixed sleep mode; never a shell/arbitrary tool.
    let executable = root.appendingPathComponent("probe").path
    var arguments: [UnsafeMutablePointer<CChar>?] = [strdup(executable),strdup("sleep"),nil]
    var environment: [UnsafeMutablePointer<CChar>?] = ProcessInfo.processInfo.environment.sorted(by: { $0.key < $1.key }).map { strdup($0.key + "=" + $0.value) } + [nil]
    defer {
        for pointer in arguments { if let pointer = pointer { free(pointer) } }
        for pointer in environment { if let pointer = pointer { free(pointer) } }
    }
    var child: pid_t = 0
    let rc: Int32 = arguments.withUnsafeMutableBufferPointer { argv in
        environment.withUnsafeMutableBufferPointer { envp in
            posix_spawn(&child,executable,nil,nil,argv.baseAddress!,envp.baseAddress!)
        }
    }
    guard rc == 0 else { fail("SPAWN_FAILED_" + String(rc)) }
    let childGroup = getpgid(child)
    guard childGroup == getpgrp() else {
        kill(child,SIGKILL)
        fail("SPAWN_GROUP_MISMATCH")
    }
    emit(["schema":1,"internal_spawn_count":1,"spawn_pid":child,"spawn_pgid":childGroup,"perform_count":0])
    exit(0)
}
if mode == "write-test" {
    guard args.count == 2,["inside","outside"].contains(args[1]) else { fail("WRITE_ARGS") }
    let url: URL
    if args[1] == "inside" { url = root.appendingPathComponent("write-inside") }
    else {
        guard let outside = ProcessInfo.processInfo.environment["OCR_OUTSIDE_CONTROL"],
              outside.hasPrefix("/private/tmp/codex-vision-file-control-"),
              posixCanonicalPath(outside) == outside else { fail("OUTSIDE_CONTROL_REQUIRED") }
        url = URL(fileURLWithPath:outside).appendingPathComponent("write-denied")
    }
    let fd = open(url.path,O_WRONLY|O_CREAT|O_EXCL,mode_t(0o600))
    let saved = errno
    if fd >= 0 { close(fd) }
    emit(["schema":1,"created":fd >= 0,"errno":fd >= 0 ? 0 : saved])
    exit(0)
}
if mode == "loopback" {
    guard args.count == 2, let port = UInt16(args[1]) else { fail("PORT_REQUIRED") }
    let fd = socket(AF_INET, SOCK_STREAM, 0)
    if fd < 0 { emit(["schema":1,"connected":false,"errno":errno]); exit(0) }
    defer { close(fd) }
    var address = sockaddr_in()
    address.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    address.sin_family = sa_family_t(AF_INET)
    address.sin_port = port.bigEndian
    address.sin_addr.s_addr = inet_addr("127.0.0.1")
    let rc = withUnsafePointer(to:&address) { ptr in
        ptr.withMemoryRebound(to:sockaddr.self,capacity:1) { connect(fd,$0,socklen_t(MemoryLayout<sockaddr_in>.size)) }
    }
    let saved = errno
    emit(["schema":1,"connected":rc == 0,"errno":rc == 0 ? 0 : saved])
    exit(0)
}
if mode == "generate" {
    guard args.count == 2,["text","blank"].contains(args[1]) else { fail("GENERATE_ARGS") }
    let width = 640, height = 360
    guard let color = CGColorSpace(name:CGColorSpace.sRGB),
          let context = CGContext(data:nil,width:width,height:height,bitsPerComponent:8,bytesPerRow:width*4,space:color,bitmapInfo:CGImageAlphaInfo.premultipliedLast.rawValue) else { fail("CONTEXT") }
    context.setFillColor(CGColor(gray:1,alpha:1)); context.fill(CGRect(x:0,y:0,width:CGFloat(width),height:CGFloat(height)))
    if args[1] == "text" {
        let font = CTFontCreateWithName("Helvetica" as CFString,36,nil)
        let attrs = [kCTFontAttributeName:font,kCTForegroundColorAttributeName:CGColor(gray:0,alpha:1)] as CFDictionary
        guard let string = CFAttributedStringCreate(nil,"0123.45 O0 6789" as CFString,attrs) else { fail("TEXT") }
        context.textPosition = CGPoint(x:60,y:180)
        CTLineDraw(CTLineCreateWithAttributedString(string),context)
    } else if args[1] != "blank" { fail("FIXTURE_KIND") }
    let bytes = NSMutableData()
    guard let image = context.makeImage(), let destination = CGImageDestinationCreateWithData(bytes as CFMutableData,"public.png" as CFString,1,nil) else { fail("PNG_CREATE") }
    CGImageDestinationAddImage(destination,image,nil)
    guard CGImageDestinationFinalize(destination) else { fail("PNG_FINALIZE") }
    let output = root.appendingPathComponent(args[1]+".png")
    let fd = open(output.path,O_WRONLY|O_CREAT|O_EXCL,mode_t(0o600))
    guard fd >= 0 else { fail("OUTPUT_EXCLUSIVE_CREATE") }
    defer { close(fd) }
    let data = bytes as Data
    var offset = 0
    data.withUnsafeBytes { buffer in
        guard let base = buffer.baseAddress else { fail("PNG_EMPTY") }
        while offset < data.count {
            let n = write(fd,base.advanced(by:offset),data.count-offset)
            if n < 0 && errno == EINTR { continue }
            guard n > 0 else { fail("PNG_WRITE") }
            offset += n
        }
    }
    emit(["schema":1,"status":"PASS","width":width,"height":height,"font":"Helvetica","font_version":CTFontCopyName(CTFontCreateWithName("Helvetica" as CFString,36,nil),kCTFontVersionNameKey) as String? ?? "unavailable","text":args[1] == "text" ? "0123.45 O0 6789" : "","seed":0,"background":"white"])
    exit(0)
}
guard mode == "capabilities" || mode == "recognize" else { fail("UNKNOWN_MODE") }
let request = VNRecognizeTextRequest()
guard VNRecognizeTextRequest.supportedRevisions.contains(VNRecognizeTextRequestRevision3) else { fail("REVISION_UNAVAILABLE") }
request.recognitionLevel = .accurate
request.revision = VNRecognizeTextRequestRevision3
request.automaticallyDetectsLanguage = false
request.usesLanguageCorrection = false
request.customWords = []
request.minimumTextHeight = 0.01
request.recognitionLanguages = ["zh-Hans","en-US"]
var languages: [String] = []
do { languages = try request.supportedRecognitionLanguages() } catch { fail("LANGUAGE_QUERY_FAILED",error) }
var configuration: [String: Any] = ["schema":1,"provider":"Apple Vision","model_version":"unavailable","default_revision":VNRecognizeTextRequest.defaultRevision,"current_revision":VNRecognizeTextRequest.currentRevision,"revision":request.revision,"recognition_level":"accurate","auto_language":false,"language_correction":false,"custom_words":[],"minimum_text_height":0.01,"requested_languages":["zh-Hans","en-US"],"supported_languages":languages,"top_candidates":1,"granularity":"observation","orientation":"up; pre-oriented pixels only","perform_count":0]
guard languages.contains("en-US"),languages.contains("zh-Hans") else { fail("LANGUAGE_UNAVAILABLE") }
if mode == "capabilities" { configuration["status"] = "PASS"; emit(configuration); exit(0) }
guard args.count == 3, ["raw","corrected","missing-language"].contains(args[2]) else { fail("RECOGNIZE_ARGS") }
if args[2] == "missing-language" {
    guard let unsupported = ["zz-ZZ","und-x-local-probe"].first(where:{ !languages.contains($0) }) else { fail("NO_UNSUPPORTED_LANGUAGE") }
    request.recognitionLanguages = [unsupported]
    configuration["requested_languages"] = [unsupported]
    do {
        let requestedSupport = try request.supportedRecognitionLanguages()
        guard !requestedSupport.contains(unsupported) else { fail("UNSUPPORTED_LANGUAGE_ACCEPTED") }
        configuration["supported_languages_after_request"] = requestedSupport
        configuration["language_query_error"] = "unavailable"
    } catch {
        fail("UNSUPPORTED_LANGUAGE_QUERY_FAILED",error)
    }
    configuration["status"] = "REJECTED"; configuration["code"] = "LANGUAGE_UNSUPPORTED"; configuration["supported_contains_requested"] = false
    emit(configuration); exit(0)
}
if args[2] == "corrected" {
    request.usesLanguageCorrection = true; request.customWords = ["O123.45","OO","6789"]
    configuration["language_correction"] = true; configuration["custom_words"] = request.customWords
}
let imageURL = inputURL(args[1])
// Read once from a no-follow descriptor into an owned buffer. The same bytes
// supply both the digest and CoreGraphics; the original pathname is not reopened.
let inputFD = open(imageURL.path,O_RDONLY|O_NOFOLLOW)
guard inputFD >= 0 else { fail("INPUT_OPEN") }
var inputStat = stat()
guard fstat(inputFD,&inputStat) == 0,
      (inputStat.st_mode & S_IFMT) == S_IFREG, inputStat.st_uid == getuid(),
      (inputStat.st_mode & 0o777) == 0o600,
      inputStat.st_size > 0, inputStat.st_size <= 32*1024*1024 else { close(inputFD); fail("INPUT_ATTRIBUTES") }
var imageData = Data(count:Int(inputStat.st_size))
imageData.withUnsafeMutableBytes { buffer in
    guard let base = buffer.baseAddress else { close(inputFD); fail("INPUT_EMPTY") }
    var offset = 0
    while offset < buffer.count {
        let n = read(inputFD,base.advanced(by:offset),buffer.count-offset)
        if n < 0 && errno == EINTR { continue }
        guard n > 0 else { close(inputFD); fail("INPUT_READ") }
        offset += n
    }
}
var extra: UInt8 = 0
let extraCount = read(inputFD,&extra,1)
close(inputFD)
guard extraCount == 0 else { fail("INPUT_CHANGED") }
configuration["input_sha256"] = SHA256.hash(data:imageData).map { String(format:"%02x",$0) }.joined()
guard let source = CGImageSourceCreateWithData(imageData as CFData,[kCGImageSourceShouldCache:false] as CFDictionary), CGImageSourceGetCount(source) == 1,
      let properties = CGImageSourceCopyPropertiesAtIndex(source,0,nil) as? [CFString:Any],
      let w = properties[kCGImagePropertyPixelWidth] as? NSNumber,
      let h = properties[kCGImagePropertyPixelHeight] as? NSNumber else { fail("IMAGE_HEADER") }
let width=w.doubleValue, height=h.doubleValue
guard width.isFinite, height.isFinite, width > 0, height > 0, width*height <= 20_000_000 else { fail("PIXEL_LIMIT") }
let orientation = (properties[kCGImagePropertyOrientation] as? NSNumber)?.intValue ?? 1
guard orientation == 1 else { fail("ORIENTATION_NOT_UP") }
guard let image = CGImageSourceCreateImageAtIndex(source,0,[kCGImageSourceShouldCacheImmediately:true] as CFDictionary) else { fail("IMAGE_DECODE") }
signal(SIGUSR1,SIG_IGN)
let signalSource = DispatchSource.makeSignalSource(signal:SIGUSR1,queue:DispatchQueue.global())
signalSource.setEventHandler { request.cancel(); fputs("CANCEL_REQUESTED\n",stderr) }
signalSource.resume()
defer { signalSource.cancel() }
configuration["perform_count"] = 1
do { try VNImageRequestHandler(cgImage:image,orientation:.up,options:[:]).perform([request]) } catch { fail("VISION_PERFORM_FAILED",error) }
var observations: [[String:Any]] = []
var outOfBounds: [Int] = []
for observation in request.results ?? [] {
    guard let candidate = observation.topCandidates(1).first else { fail("NO_TOP_CANDIDATE") }
    let b=observation.boundingBox
    let values: [Double] = [Double(b.minX),Double(b.minY),Double(b.width),Double(b.height),Double(candidate.confidence)]
    guard values.allSatisfy({ $0.isFinite }), b.width > 0,b.height > 0,candidate.confidence >= 0,candidate.confidence <= 1 else { fail("OBSERVATION_INVALID") }
    // Keep the original geometry for human review. Never clamp coordinates or
    // discard the remaining page because one observation crosses an image edge.
    if b.minX < 0 || b.minY < 0 || b.maxX > 1 || b.maxY > 1 {
        outOfBounds.append(observations.count)
    }
    observations.append(["raw_text":candidate.string,"confidence":Double(candidate.confidence),"bbox":[Double(b.minX),Double(b.minY),Double(b.width),Double(b.height)],"bbox_origin":"lower-left normalized","granularity":"observation"])
}
configuration["width"]=width;configuration["height"]=height;configuration["observations"]=observations
if !outOfBounds.isEmpty {
    // FAIL remains nonzero and is rejected by the strict ingestion adapter.
    // Diagnostic consumers can still display every original observation.
    configuration["status"]="FAIL"
    configuration["code"]="OBSERVATION_OUT_OF_BOUNDS"
    configuration["out_of_bounds_indices"]=outOfBounds
    emit(configuration)
    exit(1)
}
configuration["status"]="PASS"
emit(configuration)
