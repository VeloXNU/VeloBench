import AppKit
import AVFoundation
import CoreImage

// LaunchServices gives the recorder its own stable macOS camera permission.
final class Snapshot: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    let session = AVCaptureSession()
    let queue = DispatchQueue(label: "dev.plugbench.camera.capture")
    var camera: AVCaptureDevice?
    var firstFrame: CMTime?
    let target: URL
    init(_ target: URL) { self.target = target }

    func start() {
        AVCaptureDevice.requestAccess(for: .video) { granted in
            guard granted else { exit(3) }
            self.queue.async {
                guard let device = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .unspecified),
                      let input = try? AVCaptureDeviceInput(device: device),
                      self.session.canAddInput(input) else { exit(4) }
                self.camera = device
                if device.isExposureModeSupported(.continuousAutoExposure) {
                    do {
                        try device.lockForConfiguration()
                        device.exposureMode = .continuousAutoExposure
                        device.unlockForConfiguration()
                    } catch {
                        // The device can still deliver frames with its current settings.
                    }
                }
                self.session.addInput(input)
                let output = AVCaptureVideoDataOutput()
                guard self.session.canAddOutput(output) else { exit(5) }
                self.session.addOutput(output)
                output.setSampleBufferDelegate(self, queue: self.queue)
                self.session.startRunning()
                self.queue.asyncAfter(deadline: .now() + 10) { exit(6) }
            }
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sample: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard let buffer = CMSampleBufferGetImageBuffer(sample) else { return }
        let timestamp = CMSampleBufferGetPresentationTimeStamp(sample)
        guard let start = firstFrame else {
            firstFrame = timestamp
            return
        }
        // FaceTime HD can deliver nearly black frames while its exposure starts up.
        let elapsed = CMTimeSubtract(timestamp, start).seconds
        guard elapsed >= 1.5 else { return }
        if camera?.isAdjustingExposure == true && elapsed < 4 { return }
        do {
            try CIContext().writeJPEGRepresentation(of: CIImage(cvPixelBuffer: buffer), to: target,
                    colorSpace: CGColorSpaceCreateDeviceRGB(), options: [:])
            exit(0)
        } catch { exit(7) }
    }
}

guard CommandLine.arguments.count == 2 else { exit(2) }
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let recorder = Snapshot(URL(fileURLWithPath: CommandLine.arguments[1]))
recorder.start()
app.run()
