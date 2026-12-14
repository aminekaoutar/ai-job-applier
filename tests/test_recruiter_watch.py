"""tools/recruiter_watch.py: only recruiter mail is forwarded, once, with Reply-To = the recruiter."""
import email
import json
import sys
import tempfile
import time
import unittest
from email.message import EmailMessage
from email.utils import formatdate
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import recruiter_watch as rw  # noqa: E402


def mail(frm, subject, body, msg_id):
    m = EmailMessage()
    m["From"], m["Subject"], m["Date"], m["Message-ID"] = frm, subject, formatdate(time.time()), msg_id
    m.set_content(body)
    return bytes(m)


class FakeIMAP:
    def __init__(self, messages):
        self.messages = messages

    def __call__(self, host):
        return self

    def login(self, *a):
        pass

    def select(self, *a, **k):
        return "OK", [b"1"]

    def search(self, *a):
        return "OK", [b" ".join(str(i + 1).encode() for i in range(len(self.messages)))]

    def fetch(self, mid, what):
        return "OK", [(b"1", self.messages[int(mid) - 1])]

    def logout(self):
        pass


class FakeSMTP:
    sent = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, *a):
        pass

    def send_message(self, m):
        FakeSMTP.sent.append(m)


MESSAGES = [
    mail("Manon Rousset <m.rousset@fms.fr>", "FMS - Suivi de votre candidature",
         "Bonjour Amine, pouvez-vous me confirmer vos disponibilités pour un entretien jeudi ?", "<1@fms>"),
    mail("Hellowork <notification@emails.hellowork.com>", "Bonne nouvelle, votre CV a été consulté !", "x", "<2@hw>"),
    mail("Google <no-reply@accounts.google.com>", "Security alert", "x", "<3@g>"),
    mail("ta@3ds.com", "Nous avons reçu votre CV pour le poste", "Merci, votre candidature est étudiée.", "<4@3ds>"),
    mail("jobs@acme.io", "Newsletter emploi", "Découvrez nos offres", "<5@acme>"),
]


def fake_llm(prompt):
    if "fms.fr" in prompt:
        return {"recruiter": True, "kind": "interview", "company": "FMS", "summary": "FMS asks for interview slots."}
    return {"recruiter": False, "kind": "other", "summary": "marketing"}


class Watch(unittest.TestCase):
    def setUp(self):
        FakeSMTP.sent = []
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.cfg = mock.patch.object(rw.jm, "load_config",
                                     return_value={"address": "jobs@example.com", "imap_host": "imap", "notify": "me@example.com"})
        self.pwd = mock.patch.object(rw.jm, "_password", return_value="app-pass")
        self.cfg.start()
        self.pwd.start()

    def tearDown(self):
        self.cfg.stop()
        self.pwd.stop()
        self.tmp.cleanup()

    def run_pass(self, dry=False):
        return rw.run_once(dry_run=dry, ask=fake_llm, imap_factory=FakeIMAP(MESSAGES), smtp_factory=FakeSMTP,
                           state_path=self.state, log=lambda *_: None)

    def test_only_the_recruiter_is_forwarded_with_reply_to(self):
        stats = self.run_pass()
        self.assertEqual(stats["forwarded"], 1)
        self.assertEqual(stats["skipped"], 3)  # notification, security, receipt: no LLM call
        self.assertEqual(len(FakeSMTP.sent), 1)
        out = FakeSMTP.sent[0]
        self.assertEqual(out["To"], "me@example.com")
        self.assertIn("m.rousset@fms.fr", out["Reply-To"])
        self.assertTrue(out["Subject"].startswith("[Recruiter · interview] FMS"))
        self.assertEqual(out[rw.TAG], "recruiter-forward")
        att = [p for p in out.iter_attachments()]
        self.assertEqual(att[0].get_filename(), "original.eml")

    def test_never_twice_and_dry_run_sends_nothing(self):
        self.run_pass(dry=True)
        self.assertEqual(FakeSMTP.sent, [])
        self.run_pass()
        self.run_pass()
        self.assertEqual(len(FakeSMTP.sent), 1)
        self.assertEqual(len(json.loads(self.state.read_text())["forwarded"]), 1)

    def test_job_board_receipts_are_dropped_even_with_offer_words(self):
        m = email.message_from_bytes(mail(
            "Hellowork Candidature <contact@emails.hellowork.com>", "Votre candidature est arrivée chez Sopra Steria",
            "Votre candidature est arrivée chez Sopra Steria. Découvrez d'autres offres et proposition d'emploi "
            "pour un entretien rapide.", "<9@hw>"))
        self.assertEqual(rw.rule_verdict(m, set()), "skip:application receipt")

    def test_subject_with_line_break_is_cleaned(self):
        m = email.message_from_bytes(mail("Rh <rh@acme.fr>", "Votre candidature", "Entretien ?", "<7@acme>"))
        m.replace_header("Subject", "Votre candidature\r\n au poste X")
        out = rw.build_notification(m, bytes(m), {"kind": "interview", "summary": "s", "company": "Acme"},
                                    "me@example.com", "jobs@example.com")
        self.assertNotIn("\n", out["Subject"])

    def test_rejections_are_not_forwarded(self):
        msgs = [mail("rh@acme.fr", "Votre candidature", "Nous ne donnerons pas suite.", "<r1@acme>"),
                mail("Manon Rousset <m.rousset@fms.fr>", "Entretien", "Seriez-vous disponible jeudi ?", "<i1@fms>")]

        def llm(prompt):
            if "acme" in prompt:
                return {"recruiter": True, "kind": "rejection", "company": "Acme", "summary": "No."}
            return {"recruiter": True, "kind": "interview", "company": "FMS", "summary": "Interview Thursday."}
        stats = rw.run_once(ask=llm, imap_factory=FakeIMAP(msgs), smtp_factory=FakeSMTP,
                            state_path=self.state, log=lambda *_: None)
        self.assertEqual(stats["forwarded"], 1)
        self.assertEqual(stats["not_forwarded"], 1)
        self.assertEqual([m["Subject"].split("]")[0] for m in FakeSMTP.sent], ["[Recruiter · interview"])

    def test_our_own_notifications_are_never_processed(self):
        m = email.message_from_bytes(MESSAGES[0])
        m[rw.TAG] = "recruiter-forward"
        self.assertEqual(rw.rule_verdict(m, set()), "skip:own message")


if __name__ == "__main__":
    unittest.main()
