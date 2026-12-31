"""Import first: point HOME at a temporary folder so tests never touch the real advisor state.

The deploy runs these suites on the production host. Without this they left a fake pending
login, lead and playbook records in ~/.config/legal-advisor.
"""
import atexit
import os
import shutil
import tempfile

_real_tmp = os.path.realpath(tempfile.gettempdir())
os.environ["TMPDIR"] = _real_tmp
tempfile.tempdir = _real_tmp
_home = os.path.realpath(tempfile.mkdtemp(prefix="advisor-test-home-"))
atexit.register(shutil.rmtree, _home, True)
os.environ["HOME"] = _home
for _name in [name for name in os.environ if name.startswith(("FOLLOWUPS_", "PARALLEL_WORKERS_STATUS_FILE", "ADVISOR_", "LEGAL_", "APPROVAL_", "AUTH_CHALLENGE", "POST_LOGIN_", "PORTAL_", "REPORTED_", "DEADLINE_", "PROACTIVE_"))]:
    del os.environ[_name]
