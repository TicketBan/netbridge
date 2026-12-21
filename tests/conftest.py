import os
import sys
import tempfile

# The program keeps its key and settings in the home folder: give the tests their own.
# (The end-to-end test talks to the system's sshd, which looks in the real home folder.)
if os.environ.get("NETBRIDGE_E2E") != "1":
    os.environ["HOME"] = os.environ["USERPROFILE"] = tempfile.mkdtemp(prefix="netbridge-test-")
os.environ["NETBRIDGE_LANG"] = "en"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
