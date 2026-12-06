import os
import sys

os.environ.setdefault("GLOG_minloglevel", "2")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")


def main():
    from .ui import LumenApp
    return LumenApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
