import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))

import egress_redact  # noqa: E402


class RedactTest(unittest.TestCase):
    def check(self, text, gone, label):
        out = egress_redact.redact(text)
        self.assertNotIn(gone, out)
        self.assertIn(f"[REDACTED-{label}]", out)

    def test_secrets(self):
        self.check("key sk-ant-api03-abcdefghijklmnopqrstuvwx here", "abcdefghijklmnop", "TOKEN")
        self.check("token ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_abc", "TOKEN")
        self.check("AKIAABCDEFGHIJKLMNOP", "AKIAABCD", "TOKEN")
        self.check("Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456", "abcdefghijklmnop", "AUTH-HEADER")
        self.check("https://user:pa55w0rd@example.com/x", "pa55w0rd", "URL-CREDENTIALS")
        self.check("-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\n-----END RSA PRIVATE KEY-----", "MIIEabc", "KEY")
        self.check("blob " + "A" * 60, "A" * 60, "SECRET")

    def test_key_name_is_kept(self):
        out = egress_redact.redact('api_key="supersecretvalue123" password: hunter2hunter2')
        self.assertIn("api_key=", out)
        self.assertIn("password: ", out)
        self.assertNotIn("supersecretvalue123", out)
        self.assertNotIn("hunter2hunter2", out)

    def test_a_secret_is_known_by_part_of_its_name(self):
        for text in ('DB_PASSWORD="my dog is brown"', "export PGPASSWORD=browndog", "MYSQL_PASS='my dog'",
                     "clientSecret: 'my dog'", "AWS_SECRET_ACCESS_KEY=dog/brown+1", "SECRET_KEY = 'my dog'",
                     '"dbPassword": "my dog"', "os.environ['DB_PASSWORD'] = 'my dog'", "private_key: dogdogdog",
                     "'password' => 'my dog'", "tool --password 'my dog' x", "tool --api-key browndog x",
                     "session_token=dogdogdog", 'user_passwords: "my dog"', "password_confirmation='my dog'",
                     "DB_PASSWORD_PROD=dog", "password=dog", "pwd: dog", '"secret_v2": "dog"', "passwordConfirm: dog,",
                     'dbPass="my dog"', "userPass: dogdogdog", "password: |\n  my dog\n  brown dog\nnext: 1",
                     "password: str = 'my dog'", 'login(password("my dog"))', "set password 'my dog'", 'setx("DB_PASSWORD", "my dog")', "password: `my dog`",
                     "the password: **my dog**", "password = \u201cmy dog\u201d", "<dbPassword>my dog</dbPassword>",
                     "psql --db-password dog -h x", "tool --client-secret='my dog'", "keytool -storepass dogdogdog -v",
                     'tool --db-password "my dog" -v', "tool --auth-token dog"):
            out = egress_redact.redact(text)
            self.assertIn("[REDACTED-SECRET]", out)
            self.assertNotIn("dog", out)
        for text in ("the secret of a good test", "tokens are counted, pass: 19, bypass the cache", "a token is 4 letters",
                     "the tool asks for --password"):
            self.assertEqual(egress_redact.redact(text), text)

    def test_the_notations_of_a_chat(self):
        for text in ("**Password:** Zebra7!q", "**Password**: `Zebra7!q`", "`DB_PASSWORD`: Zebra7!q", "API key: Zebra7!q",
                     "credentials:\n  password: Zebra7!q", 'DB_PASSWORD=\nAPI_KEY="Zebra7!q"', "password:\n  Zebra7!q",
                     "CREATE USER x IDENTIFIED BY 'Zebra7!q'", "curl -u bob:Zebra7!q https://x", "redis://:Zebra7!q@h",
                     '"Authorization": "Basic Zebra7!q"', "Cookie: session=Zebra7!q", "process.env.JWT_SECRET || 'Zebra7!q'",
                     "- name: DB_PASSWORD\n  value: Zebra7!q", 'password: str | None = "Zebra7!q"',
                     'password = f"Zebra7!q"', "Server=h;Password=Zebra7!q;Db=x", "| password | Zebra7!q |"):
            self.assertNotIn("Zebra", egress_redact.redact(text), text)
        text = "def login(user, password: str) -> None:\n    pass\n\nmax_tokens: 4096\nThe password is asked twice.\n"
        self.assertEqual(egress_redact.redact(text).count("\n"), text.count("\n"))
        self.assertIn("The password is asked twice.", egress_redact.redact(text))
        self.assertIn("max_tokens: 4096", egress_redact.redact(text))
        begin = time.time()
        for piece in ("password=\u201c x ", "--a", "password: ", 'token=\\"', "a.b@", "<a", "api key "):
            egress_redact.redact(piece * (60000 // len(piece)))
        self.assertLess(time.time() - begin, 20)

    def test_a_quoted_password_goes_as_a_whole(self):
        for text in ('password = "my dog is brown"', "password: 'my dog is brown'", 'pwd="a dog"',
                     '{"passphrase": "my dog is brown"}', '{\\"password\\": \\"my dog is brown\\"}',
                     r'password="my \" dog \" brown"', r"password='my \' dog \' brown'", r'{\"pwd\": \"my \\\" dog brown\"}',
                     'password = "it\'s my dog"',
                     '\u043f\u0430\u0440\u043e\u043b\u044c: "my dog is brown"'):
            out = egress_redact.redact("before " + text + " after")
            self.assertNotIn("dog", out)
            self.assertNotIn("brown", out)
            self.assertTrue(out.startswith("before ") and out.endswith(" after"), out)
        self.assertEqual(egress_redact.redact('a password: "my dog is ' + "brown " * 500 + "\nnext line"),
                         "a password: [REDACTED-SECRET]\nnext line")
        self.assertEqual(egress_redact.redact('the password is asked for in "a window"'),
                         'the password is asked for in "a window"')

    def test_strings_with_a_prefix_or_three_quotes_go_as_a_whole(self):
        for value in ('@"%s"', '$"%s"', '$@"%s"', 'u8"%s"', '#"%s"#', "$'%s'", 'r"%s"', '"""%s"""', "'''%s'''",
                      '@"say ""hi"" %s"', "'it''s %s'", '"""line\n%s\n"""'):
            text = "var password = " + value % "invented words" + ";"
            self.assertNotIn("invented", egress_redact.redact(text), text)
        self.assertIn('next = "keep"', egress_redact.redact('password = ""\nnext = "keep"'))

    def test_personal_data(self):
        self.check("mail someone.name@gmail.com now", "someone.name", "EMAIL")
        self.check("call +7 912 345-67-89", "345-67-89", "PHONE")
        self.check("card 4111 1111 1111 1111", "4111 1111", "CARD")
        self.check("ssh 192.0.2.10", "192.0.2.10", "IP")
        self.assertEqual(egress_redact.redact("/Users/alice/Documents/x"), "/Users/user/Documents/x")

    def test_ordinary_text_survives(self):
        text = ("commit 13d1c27, date 2026-10-01T08:27:09Z, count 22348, version 2.1.286, "
                "order 1234567890123 is not a card, /Users/Shared/y")
        self.assertEqual(egress_redact.redact(text), text)

    def test_empty(self):
        self.assertEqual(egress_redact.redact(""), "")
        self.assertEqual(egress_redact.redact(None), "")


if __name__ == "__main__":
    unittest.main()
