"""Point the app at a temporary folder before anything imports it."""

import atexit
import os
import shutil
import tempfile

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="xcalbridge-test-")
atexit.register(shutil.rmtree, os.environ["DATA_DIR"], True)
