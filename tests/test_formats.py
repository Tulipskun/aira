import unittest

from aira.gemini_parsing import fill_partner


class FormatTests(unittest.TestCase):
    def test_partner_spacing_keeps_thai_word_boundaries(self):
        self.assertEqual(fill_partner("สวัสดี{{partner}}วันนี้", "Alice"), "สวัสดี Alice วันนี้")
        self.assertEqual(fill_partner("{{partner}}!", "Alice"), "Alice!")
        self.assertEqual(fill_partner("Hello {{partner}}, welcome", "Alice"), "Hello Alice, welcome")


if __name__ == "__main__":
    unittest.main()
