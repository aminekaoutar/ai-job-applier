"""job_finder._get_json: a slow Free-Work answer is retried with more time; a 404 is not."""
import io
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import job_finder as jf  # noqa: E402


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Retry(unittest.TestCase):
    def test_timeout_then_answer(self):
        calls = []

        def urlopen(req, timeout):
            calls.append(timeout)
            if len(calls) < 3:
                raise TimeoutError("The read operation timed out")
            return Resp(b'{"hydra:member": []}')
        with mock.patch.object(jf.urllib.request, "urlopen", side_effect=urlopen), mock.patch.object(jf.time, "sleep"):
            self.assertEqual(jf._get_json("https://x/api"), {"hydra:member": []})
        self.assertEqual(calls, [20, 40, 60])

    def test_gives_up_with_a_clear_error(self):
        with mock.patch.object(jf.urllib.request, "urlopen", side_effect=TimeoutError("timed out")), \
                mock.patch.object(jf.time, "sleep"):
            with self.assertRaises(TimeoutError) as ctx:
                jf._get_json("https://x/api")
        self.assertIn("3 tries", str(ctx.exception))

    def test_not_found_is_not_retried(self):
        err = urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)
        with mock.patch.object(jf.urllib.request, "urlopen", side_effect=err) as op, mock.patch.object(jf.time, "sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                jf._get_json("https://x/api")
        self.assertEqual(op.call_count, 1)


if __name__ == "__main__":
    unittest.main()
