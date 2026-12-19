import logging
import os
import platform
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstRtsp", "1.0")
gi.require_version("GstRtspServer", "1.0")
from gi.repository import Gst, GstRtsp, GstRtspServer  # noqa: E402

import numpy as np  # noqa: E402

from observice.config import CameraConfig, PanelConfig  # noqa: E402
from observice.recordings import LIVE_FRAME_PATH  # noqa: E402

Gst.init(None)

logger = logging.getLogger("observice")

# H.264 encoding
BITRATE = 800  # kbit/s; has to fit through a weak Wi-Fi
SPEED_PRESET = "ultrafast"  # fastest encoding, lowest CPU, largest bitrate
TUNE = "zerolatency"  # minimize latency for live streaming

# RTP
CONFIG_INTERVAL = 1
RTP_PAYLOAD_TYPE = 96
RTSP_MAX_QUEUE = BITRATE * 1000 // 8 * 2  # bytes, about 2 s of video waiting for one viewer

# Change detection works on small grayscale frames: cheap on a Pi 3, plenty for "did something move".
DETECT_WIDTH = 320
DETECT_FPS = 2

H264_CAPS = "video/x-h264,stream-format=byte-stream,alignment=au"
FLIP_METHODS = {90: "clockwise", 180: "rotate-180", 270: "counterclockwise"}


def camera_device(camera: CameraConfig) -> str:
    return camera.device or "/dev/video0"


def _source_clause(camera: CameraConfig) -> str:
    system = platform.system()
    if system == "Darwin":
        return "avfvideosrc device-index=0"
    if system == "Linux":
        return f"v4l2src device={camera_device(camera)}"
    raise RuntimeError(f"Unsupported platform: {system}")


def _encoder_clause(camera: CameraConfig) -> str:
    # A keyframe every second: clips and RTSP viewers (new, or skipping ahead after falling behind) start on one.
    key_interval = camera.framerate
    # Raspberry Pi (up to 4) has a hardware H.264 encoder; software x264 is far too slow there.
    if Gst.ElementFactory.find("v4l2h264enc"):
        return (
            "videoconvert ! video/x-raw,format=I420 ! "
            f'v4l2h264enc extra-controls="controls,video_bitrate={BITRATE * 1000},h264_i_frame_period={key_interval}" ! '
            "video/x-h264,level=(string)4"
        )
    return f"videoconvert ! x264enc tune={TUNE} bitrate={BITRATE} speed-preset={SPEED_PRESET} key-int-max={key_interval}"


def _flip_clause(camera: CameraConfig) -> str:
    # Only added when needed: rotating 720p in software costs real CPU on a Pi 3.
    clause = ""
    if camera.rotation in FLIP_METHODS:
        clause += f"videoflip method={FLIP_METHODS[camera.rotation]} ! "
    if camera.mirror:
        clause += "videoflip method=horizontal-flip ! "
    return clause


def build_pipeline(camera: CameraConfig, preview_width: int, preview_fps: int, preview_quality: int) -> str:
    size = f"width={camera.width},height={camera.height},framerate={camera.framerate}/1"
    # Accept raw or MJPEG: USB webcams often only reach higher resolutions/fps as MJPEG.
    # One tee feeds the H.264 stream (RTSP + clips), change detection and the live JPEG (panel + snapshots).
    # Only the H.264 encoder uses the Pi's hardware: a Pi 3's 76 MB of GPU memory doesn't fit more codecs,
    # and running out stalls the camera. JPEG at a few fps is cheap in software.
    return (
        f"{_source_clause(camera)} ! video/x-raw,{size};image/jpeg,{size} ! decodebin ! {_flip_clause(camera)}"
        "tee name=t "
        f"t. ! queue ! {_encoder_clause(camera)} ! h264parse config-interval=-1 ! {H264_CAPS} ! "
        "appsink name=h264 emit-signals=true sync=false "
        f"t. ! queue leaky=downstream max-size-buffers=1 ! videorate drop-only=true max-rate={DETECT_FPS} ! "
        f"videoscale ! videoconvert ! video/x-raw,format=GRAY8,width={DETECT_WIDTH},pixel-aspect-ratio=1/1 ! "
        "appsink name=detect emit-signals=true sync=false max-buffers=1 drop=true "
        f"t. ! queue leaky=downstream max-size-buffers=1 ! videorate drop-only=true max-rate={preview_fps} ! "
        f"videoscale ! video/x-raw,width={preview_width},pixel-aspect-ratio=1/1 ! "
        f"videoconvert ! jpegenc quality={preview_quality} ! appsink name=snapshot emit-signals=true sync=false max-buffers=1 drop=true"
    )


def wait_for_keyframe(waiting: bool, queued_bytes: int, keyframe: bool) -> bool:
    """Whether an RTSP viewer skips this buffer. A viewer that can't keep up (weak Wi-Fi, or one that set
    the stream up and never played it) would otherwise queue video without end: minutes of delay and all
    the Pi's memory. It skips ahead to the next keyframe instead."""
    if queued_bytes > RTSP_MAX_QUEUE:
        return True
    return waiting and not keyframe


def _copy_untimed(buffer: Gst.Buffer) -> Gst.Buffer:
    # A new buffer sharing the data, without timestamps. (Buffer.copy() from Python returns the same
    # buffer, so changing its timestamps would change them for the clip recorder too.)
    return buffer.copy_region(Gst.BufferCopyFlags.FLAGS | Gst.BufferCopyFlags.MEMORY, 0, buffer.get_size())


@dataclass
class Viewer:
    """One RTSP viewer, for the log line when it leaves and the panel's list."""
    ip: str
    connected: float  # time.time()
    cold_start: bool  # the camera was off and had to start for this viewer
    playing: bool = False  # sent PLAY; before that its queue fills without it falling behind
    waiting: bool = True  # for a keyframe
    first_frame: float | None = None  # seconds after connecting
    skips: int = 0  # times it fell behind and skipped ahead
    teardown: bool = False  # it closed the stream itself, rather than the connection just ending

    def summary(self) -> str:
        started = " (camera had to start)" if self.cold_start else ""
        return f"first picture after {self.first_frame:.1f} s{started}, skipped ahead {self.skips}x"


class RTSPServer:
    """Serves the H.264 stream at rtsp://<host>:<port>/cam.

    Fed by the capture pipeline instead of opening the camera itself, so detection and
    recording share the one camera with the viewers.
    Must be attached to a running GLib main loop (see observice/main.py).
    """

    def __init__(self, port: int):
        self.port = port
        self.sources: dict = {}  # appsrc of each viewer -> Viewer
        self.last_push = 0.0  # time.monotonic()
        self.requesting_ip = "?"  # of the client whose request is creating a media right now
        self.server = GstRtspServer.RTSPServer()
        self.server.set_service(str(port))
        factory = GstRtspServer.RTSPMediaFactory()
        factory.set_launch(
            f"( appsrc name=src is-live=true format=time do-timestamp=true caps={H264_CAPS} ! "
            f"h264parse ! rtph264pay config-interval={CONFIG_INTERVAL} name=pay0 pt={RTP_PAYLOAD_TYPE} )"
        )
        # One media (and queue) per viewer: a slow one doesn't hold up the others, and each gets its own numbers.
        factory.set_shared(False)
        factory.connect("media-configure", self._on_media_configure)
        self.server.get_mount_points().add_factory("/cam", factory)
        self.server.connect("client-connected", self._on_client)
        self.server.attach(None)

    def _on_media_configure(self, factory, media) -> None:
        src = media.get_element().get_by_name("src")
        self.sources[src] = Viewer(self.requesting_ip, time.time(), time.monotonic() - self.last_push > 2)
        media.connect("unprepared", lambda *_: self._on_left(src))

    def _on_client(self, server, client) -> None:
        # Only the IP is kept: holding the client would keep it, and so its media and the camera, alive.
        ip = client.get_connection().get_ip()

        def requesting(*_) -> GstRtsp.RTSPStatusCode:
            # A media is created synchronously while handling DESCRIBE or SETUP, right after this.
            self.requesting_ip = ip
            return GstRtsp.RTSPStatusCode.OK

        def teardown(_, ctx) -> GstRtsp.RTSPStatusCode:
            if viewer := self._viewer(ctx.sessmedia.get_media() if ctx.sessmedia else None):  # ctx.media isn't set yet
                viewer.teardown = True
            return GstRtsp.RTSPStatusCode.OK

        client.connect("pre-describe-request", requesting)
        client.connect("pre-setup-request", requesting)
        client.connect("pre-teardown-request", teardown)  # before the media is gone
        client.connect("play-request", lambda _, ctx: self._on_play(ctx.media))

    def _viewer(self, media) -> Viewer | None:
        return self.sources.get(media.get_element().get_by_name("src")) if media else None

    def _on_play(self, media) -> None:
        viewer = self._viewer(media)
        if viewer and not viewer.playing:  # PLAY again after a pause is the same viewer
            viewer.playing = True
            logger.info("RTSP viewer %s connected (%d watching)%s", viewer.ip, len(self.sources),
                        ", starting the camera" if viewer.cold_start else "")

    def _on_left(self, src) -> None:
        viewer = self.sources.pop(src, None)
        if not viewer:
            return
        stayed = time.time() - viewer.connected
        if not viewer.playing:
            # What a failed HomeKit stream looks like from here: it gave up while waiting for the first picture.
            logger.warning("RTSP viewer %s gave up after %.1f s, before the stream started%s", viewer.ip, stayed,
                           " (camera was starting)" if viewer.cold_start else "")
        else:
            reason = "closed the stream" if viewer.teardown else "lost the connection"
            logger.info("RTSP viewer %s %s after %.0f s, %s", viewer.ip, reason, stayed, viewer.summary())

    def viewers(self) -> list[dict]:
        return [{"ip": v.ip, "since": v.connected, "first_frame": v.first_frame, "skips": v.skips,
                 "cold_start": v.cold_start} for v in list(self.sources.values())]

    def push(self, buffer: Gst.Buffer) -> None:
        self.last_push = time.monotonic()
        keyframe = not buffer.has_flags(Gst.BufferFlags.DELTA_UNIT)
        for src, viewer in list(self.sources.items()):
            waiting = wait_for_keyframe(viewer.waiting, src.get_property("current-level-bytes"), keyframe)
            if waiting and not viewer.waiting and viewer.playing:
                viewer.skips += 1
            viewer.waiting = waiting
            if not waiting:
                if viewer.first_frame is None:
                    viewer.first_frame = time.time() - viewer.connected
                src.emit("push-buffer", _copy_untimed(buffer))


class ClipRecorder:
    """Keeps the last few seconds of H.264 and writes clips (pre-roll + live) to MP4 without re-encoding."""

    def __init__(self, pre_roll_seconds: int):
        self.pre_roll_ns = pre_roll_seconds * Gst.SECOND
        self.gops: deque[list[Gst.Buffer]] = deque()  # each starts with a keyframe
        self.lock = threading.Lock()
        self.writer: Gst.Pipeline | None = None
        self.base_pts = 0

    def push(self, buffer: Gst.Buffer) -> None:
        keyframe = not buffer.has_flags(Gst.BufferFlags.DELTA_UNIT)
        with self.lock:
            if keyframe:
                self.gops.append([buffer])
                # Drop the oldest GOP once the next one alone still covers the pre-roll.
                cutoff = buffer.pts - self.pre_roll_ns
                while len(self.gops) > 1 and self.gops[1][0].pts <= cutoff:
                    self.gops.popleft()
            elif self.gops:
                self.gops[-1].append(buffer)
            if self.writer:
                self._write(buffer)

    def start(self, path: Path) -> None:
        with self.lock:
            if self.writer or not self.gops:
                return
            self.path = path
            self.writer = Gst.parse_launch(
                f"appsrc name=src format=time caps={H264_CAPS} ! h264parse ! mp4mux faststart=true ! "
                f"filesink location={path.with_suffix('.mp4.part')}"
            )
            self.writer.set_state(Gst.State.PLAYING)
            self.base_pts = self.gops[0][0].pts
            for gop in self.gops:
                for buffer in gop:
                    self._write(buffer)

    def _write(self, buffer: Gst.Buffer) -> None:
        copy = _copy_untimed(buffer)
        copy.pts = copy.dts = buffer.pts - self.base_pts
        self.writer.get_by_name("src").emit("push-buffer", copy)

    def stop(self) -> Callable[[], bool]:
        """Stops feeding the clip right away, so the next one can start at once.

        Returns a blocking finish() that completes the MP4 and returns True if it was saved.
        """
        with self.lock:
            writer, path, self.writer = self.writer, getattr(self, "path", None), None

        def finish() -> bool:
            if not writer:
                return False
            writer.get_by_name("src").emit("end-of-stream")
            msg = writer.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
            writer.set_state(Gst.State.NULL)
            part = path.with_suffix(".mp4.part")
            if msg is None or msg.type == Gst.MessageType.ERROR:
                logger.error("Could not write clip %s: %s", path.name, msg.parse_error()[0].message if msg else "timeout")
                part.unlink(missing_ok=True)
                return False
            part.replace(path.with_suffix(".mp4"))
            return True

        return finish


class Camera:
    """The one capture pipeline: feeds RTSP, the clip recorder, change detection and snapshots."""

    def __init__(self, camera: CameraConfig, pre_roll_seconds: int, preview: PanelConfig,
                 on_frame: Callable[[np.ndarray], None], on_error: Callable[[str], None]):
        self.rtsp = RTSPServer(camera.rtsp_port)
        self.recorder = ClipRecorder(pre_roll_seconds)
        self.on_frame = on_frame
        self.on_error = on_error
        self.latest_jpeg: bytes | None = None
        self.launch = build_pipeline(camera, preview.preview_width, preview.preview_fps, preview.preview_quality)
        self.pipeline: Gst.Pipeline | None = None  # only exists while the camera is on

    @property
    def running(self) -> bool:
        return self.pipeline is not None

    def start(self) -> None:
        # A new pipeline every time: a stopped one fails when started again ("Internal data stream error" on a Pi 3).
        self.pipeline = Gst.parse_launch(self.launch)
        self.pipeline.get_by_name("h264").connect("new-sample", self._on_h264)
        self.pipeline.get_by_name("detect").connect("new-sample", self._on_detect)
        self.pipeline.get_by_name("snapshot").connect("new-sample", self._on_snapshot)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", lambda _, msg: self.on_error(msg.parse_error()[0].message))
        self.pipeline.set_state(Gst.State.PLAYING)

    def stop(self) -> None:
        if self.pipeline:
            self.pipeline.get_bus().remove_signal_watch()
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        with self.recorder.lock:
            self.recorder.gops.clear()  # timestamps start over with the next start()

    def _on_h264(self, sink) -> Gst.FlowReturn:
        buffer = sink.emit("pull-sample").get_buffer()
        self.rtsp.push(buffer)
        self.recorder.push(buffer)
        return Gst.FlowReturn.OK

    def _on_detect(self, sink) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        caps = sample.get_caps().get_structure(0)
        width, height = caps.get_value("width"), caps.get_value("height")
        buffer = sample.get_buffer()
        data = buffer.extract_dup(0, buffer.get_size())
        stride = len(data) // height  # GStreamer pads rows to 4 bytes
        frame = np.frombuffer(data, np.uint8).reshape(height, stride)[:, :width]
        self.on_frame(frame)
        return Gst.FlowReturn.OK

    def _on_snapshot(self, sink) -> Gst.FlowReturn:
        buffer = sink.emit("pull-sample").get_buffer()
        self.latest_jpeg = buffer.extract_dup(0, buffer.get_size())
        tmp = LIVE_FRAME_PATH.with_suffix(".tmp")
        tmp.write_bytes(self.latest_jpeg)
        os.replace(tmp, LIVE_FRAME_PATH)  # atomic: the panel never reads half a frame
        return Gst.FlowReturn.OK
