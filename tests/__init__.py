"""Isolate mutable Roomtone data from both the checkout and real user profile."""
import atexit
import os
import shutil
import tempfile


_TEST_HOME = tempfile.mkdtemp(prefix="roomtone-tests-")
os.environ.setdefault("ROOMTONE_HOME", _TEST_HOME)
os.environ.setdefault("ROOMTONE_DAYLIGHT", "clock")   # day parts on fixed hours unless a test opts in
atexit.register(shutil.rmtree, _TEST_HOME, ignore_errors=True)
