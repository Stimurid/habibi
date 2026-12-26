"""Widget password form: target naming, no password in results, exists/replace flow, real Credential Manager round trip on a throwaway target."""
import test_support  # noqa: F401
import sys
import unittest

import credential_form as cf


class FakeStore:
    SECRET_PREFIX = "Proteus/secret/"

    def __init__(self):
        self.d = {}

    def exists(self, t):
        return t in self.d

    def write(self, t, pw, user="proteus"):
        self.d[t] = pw

    def read(self, t):
        return (t, "proteus", self.d[t]) if t in self.d else None


class FormTests(unittest.TestCase):
    def test_target_naming(self):
        self.assertEqual(cf.target_for("https://hms.majordomo.ru/path?x=1", "user")[0], "Proteus/secret/web/hms.majordomo.ru.user")
        self.assertEqual(cf.target_for("HMS.Majordomo.RU", " user ")[0], "Proteus/secret/web/hms.majordomo.ru.user")

    def test_bad_input(self):
        self.assertEqual(cf.save("", "u", "p")["status"], "bad_input")
        self.assertEqual(cf.save("site.ru", "", "p")["status"], "bad_input")
        self.assertEqual(cf.save("site.ru", "a b", "p")["status"], "bad_input")
        self.assertEqual(cf.save("site.ru", "u", "")["status"], "bad_input")

    def test_save_exists_replace_and_no_password_in_results(self):
        st = FakeStore()
        pw = "S3cret-пароль!#"
        r = cf.save("site.ru", "u", pw, store=st)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(st.d["Proteus/secret/web/site.ru.u"], pw)
        r2 = cf.save("site.ru", "u", "other", store=st)
        self.assertEqual(r2["status"], "exists")
        self.assertEqual(st.d["Proteus/secret/web/site.ru.u"], pw)         # not replaced without the owner's confirm
        r3 = cf.save("site.ru", "u", "other", replace=True, store=st)
        self.assertEqual(r3["status"], "ok")
        for r_ in (r, r2, r3):
            self.assertNotIn("S3cret", repr(r_))
            self.assertNotIn("other", repr(r_))

    def test_store_failure_is_reported_without_password(self):
        class Boom(FakeStore):
            def write(self, *a, **k):
                raise RuntimeError("secret-in-message")
        r = cf.save("site.ru", "u", "pw1", store=Boom())
        self.assertEqual(r["status"], "error")
        self.assertNotIn("secret-in-message", repr(r))

    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager")
    def test_email_login_is_read_back_whole_by_broker(self):
        from login_broker import credentials
        target = "Proteus/secret/web/test.invalid.probe@mail.test"
        try:
            self.assertEqual(cf.save("https://test.invalid/login", "probe@mail.test", "fake-probe-1")["status"], "ok")
            self.assertEqual(credentials.resolve("test.invalid").username, "probe@mail.test")
        finally:
            cf.cm.delete(target)
        self.assertFalse(cf.cm.exists(target))

    def test_broker_reads_email_login_from_target_of_an_old_entry(self):
        from login_broker import credentials
        name = "Proteus/secret/web/test.invalid.probe@mail.test"
        self.assertEqual(credentials._derive_username("proteus", name, None, None, "test.invalid"), "probe@mail.test")

    def test_malformed_address_is_bad_input(self):
        self.assertEqual(cf.save("http://[bad", "u", "p")["status"], "bad_input")

    @unittest.skipUnless(sys.platform == "win32", "Windows Credential Manager")
    def test_real_roundtrip_and_broker_can_resolve(self):
        host = "zz-test-widget-form.invalid"
        target = f"Proteus/secret/web/{host}.tester"
        try:
            r = cf.save(host, "tester", "pässword-1 2#")
            self.assertEqual(r["status"], "ok", r)
            from login_broker import credentials
            found = credentials.resolve_all(host, "tester")
            self.assertTrue(found and found[0].password == "pässword-1 2#")
            self.assertEqual(credentials.resolve(host).username, "tester")
        finally:
            cf.cm.delete(target)
        self.assertFalse(cf.cm.exists(target))


if __name__ == "__main__":
    unittest.main()
