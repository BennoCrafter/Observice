import pytest

pytest.importorskip("gi")  # GStreamer bindings: on the Pi and dev machines that have them

from observice.capture import RTSP_MAX_QUEUE, wait_for_keyframe  # noqa: E402


def test_slow_viewer_skips_to_next_keyframe():
    assert wait_for_keyframe(True, 0, keyframe=False)  # new viewer: nothing before a keyframe
    assert not wait_for_keyframe(True, 0, keyframe=True)
    assert not wait_for_keyframe(False, RTSP_MAX_QUEUE, keyframe=False)  # keeping up
    assert wait_for_keyframe(False, RTSP_MAX_QUEUE + 1, keyframe=True)  # fell behind: drop, even keyframes
    assert wait_for_keyframe(True, RTSP_MAX_QUEUE, keyframe=False)  # caught up, but mid-GOP
    assert not wait_for_keyframe(True, RTSP_MAX_QUEUE, keyframe=True)


if __name__ == "__main__":
    test_slow_viewer_skips_to_next_keyframe()
    print("ok")
