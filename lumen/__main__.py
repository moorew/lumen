import os
import sys

os.environ.setdefault("GLOG_minloglevel", "2")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
# OpenCV's worker threads busy-wait for the next job between operations; a frame is a chain of
# small operations, so that spinning cost ~10 % of the CPU for no speed-up at 30 fps
os.environ.setdefault("OPENCV_THREAD_POOL_ACTIVE_WAIT_WORKER", "0")
os.environ.setdefault("OPENCV_THREAD_POOL_ACTIVE_WAIT_MAIN", "0")


def main():
    from .ui import LumenApp
    return LumenApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
