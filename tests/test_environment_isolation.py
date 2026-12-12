"""
Environment isolation guards in settings.py, with SYNTHETIC values only.

Each scenario runs in a fresh Python process against a copy of settings.py in a temporary
folder. That folder's .env.local is the committed template (.env.local.example), so neither
the developer's real .env.local nor any production value is ever read. Variables are set per
scenario on a cleaned environment.

Run from the backend folder:  python -m unittest tests.test_environment_isolation -v
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
KEYS = ["APP_ENV", "VERCEL", "DATABASE_URL", "DIRECT_DATABASE_URL", "SUPABASE_URL", "SUPABASE_KEY",
        "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_DOCUMENTS_BUCKET", "WA_GATEWAY_URL", "PDF_RENDER_URL",
        "FRONTEND_BASE_URL", "SECRET_KEY", "LOCAL_STORAGE_DIR", "LOCAL_STORAGE_BASE_URL", "MAX_UPLOAD_BYTES"]
LOCAL = "postgresql://postgres:synthetic-pw@localhost:5432/oms-dev"        # synthetic, never used to connect
REMOTE = "postgresql://synthetic:synthetic-pw@db.example.invalid:6543/postgres"
PROBE = "from settings import settings as s; print('OK', s.APP_ENV, bool(s.SECRET_KEY))"

# (name, variables, expected)
SCENARIOS = [
    ("dev: template as written (placeholder password)", {}, "FAIL"),
    ("dev: local DB", {"DATABASE_URL": LOCAL}, "OK"),
    ("dev: remote DB", {"DATABASE_URL": REMOTE}, "FAIL"),
    ("dev: remote DIRECT_DATABASE_URL", {"DATABASE_URL": LOCAL, "DIRECT_DATABASE_URL": REMOTE}, "FAIL"),
    ("dev: Supabase storage URL set", {"DATABASE_URL": LOCAL, "SUPABASE_URL": "https://abc.supabase.co"}, "FAIL"),
    ("dev: Supabase service key set", {"DATABASE_URL": LOCAL, "SUPABASE_SERVICE_ROLE_KEY": "synthetic"}, "FAIL"),
    ("dev: WA gateway remote", {"DATABASE_URL": LOCAL, "WA_GATEWAY_URL": "https://x.onrender.com"}, "FAIL"),
    ("dev: WA gateway local (opt-in)", {"DATABASE_URL": LOCAL, "WA_GATEWAY_URL": "http://localhost:8100"}, "OK"),
    ("dev: PDF renderer remote", {"DATABASE_URL": LOCAL, "PDF_RENDER_URL": "https://x.vercel.app/api/render-pdf"}, "FAIL"),
    ("dev: frontend on LAN IP", {"DATABASE_URL": LOCAL, "FRONTEND_BASE_URL": "http://192.168.1.5:3000"}, "OK"),
    ("prod: APP_ENV=production, localhost DB", {"APP_ENV": "production", "DATABASE_URL": LOCAL}, "FAIL"),
    ("prod: APP_ENV=production, remote DB (no file read)", {"APP_ENV": "production", "DATABASE_URL": REMOTE}, "OK"),
    ("prod: VERCEL=1, remote DB", {"VERCEL": "1", "DATABASE_URL": REMOTE}, "OK"),
    ("prod: VERCEL=1, localhost DB", {"VERCEL": "1", "DATABASE_URL": LOCAL}, "FAIL"),
    ("prod: VERCEL=1 + APP_ENV=development", {"VERCEL": "1", "APP_ENV": "development", "DATABASE_URL": LOCAL}, "FAIL"),
    ("bad APP_ENV value", {"APP_ENV": "staging", "DATABASE_URL": LOCAL}, "FAIL"),
    # storage guards added with local storage
    ("dev: remote LOCAL_STORAGE_BASE_URL", {"DATABASE_URL": LOCAL, "LOCAL_STORAGE_BASE_URL": "https://cdn.example.com/u"}, "FAIL"),
    ("dev: LOCAL_STORAGE_DIR is the backend folder", {"DATABASE_URL": LOCAL, "LOCAL_STORAGE_DIR": "."}, "FAIL"),
    ("prod: documents bucket without service key starts (uploads answer 503)",
     {"APP_ENV": "production", "DATABASE_URL": REMOTE, "SUPABASE_URL": "https://abc.supabase.co",
      "SUPABASE_KEY": "synthetic-anon", "SUPABASE_DOCUMENTS_BUCKET": "documents"}, "OK"),
]


class EnvironmentIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="oms-env-test-"))
        shutil.copy2(BACKEND / "settings.py", cls.tmp / "settings.py")
        shutil.copy2(BACKEND / ".env.local.example", cls.tmp / ".env.local")  # synthetic template only

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_case(self, variables):
        env = {k: v for k, v in os.environ.items() if k not in KEYS}
        env.update(variables)
        r = subprocess.run([sys.executable, "-c", PROBE], cwd=self.tmp, env=env, capture_output=True, text=True, timeout=60)
        return ("OK" if r.returncode == 0 else "FAIL"), r.stdout + r.stderr

    def test_scenarios(self):
        for name, variables, expected in SCENARIOS:
            with self.subTest(name):
                got, output = self.run_case(variables)
                self.assertEqual(got, expected, f"{name}\n{output[-600:]}")
                for secret in ("synthetic-pw", "synthetic-anon"):
                    self.assertNotIn(secret, output)  # guard messages never echo credentials

    def test_template_is_synthetic(self):
        text = (BACKEND / ".env.local.example").read_text(encoding="utf-8")
        self.assertIn("<LOCAL_PASSWORD>", text)

    def test_real_env_file_untouched(self):
        self.assertFalse((self.tmp / ".env").exists())
        self.assertNotEqual((self.tmp / ".env.local").resolve(), (BACKEND / ".env.local").resolve())


if __name__ == "__main__":
    unittest.main()
