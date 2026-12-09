#!/usr/bin/env python3
"""Tests for check_doc.py: it must not let a constant hide from it.

Run by `make -C lib/ncproto doc-check` (and so by `make test`).
"""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
import check_doc  # noqa: E402

HEADER = HERE.parent / "ncproto.h"
DOC = HERE.parents[2] / "docs" / "protocol.md"


class CheckDocTest(unittest.TestCase):
    def run_check(self, header_text=None, doc_text=None):
        with tempfile.TemporaryDirectory() as d:
            h = Path(d) / "ncproto.h"
            m = Path(d) / "protocol.md"
            h.write_text(header_text if header_text is not None else HEADER.read_text())
            m.write_text(doc_text if doc_text is not None else DOC.read_text())
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                code = check_doc.main(["check_doc.py", str(h), str(m)])
            return code, err.getvalue()

    def with_header_lines(self, lines):
        text = HEADER.read_text()
        marker = "/* ---- Types"
        self.assertIn(marker, text)
        return text.replace(marker, lines + "\n" + marker, 1)

    def test_real_files_pass(self):
        self.assertEqual(self.run_check()[0], 0)

    def test_enum_constant_rejected(self):
        code, err = self.run_check(self.with_header_lines("enum { NCP_X = 5 };"))
        self.assertEqual(code, 1)
        self.assertIn("enum", err)

    def test_any_enum_rejected(self):
        code, err = self.run_check(self.with_header_lines("enum ncp_kind { NCP_KIND_A, NCP_KIND_B };"))
        self.assertEqual(code, 1)

    def test_static_const_rejected(self):
        code, err = self.run_check(self.with_header_lines("static const int NCP_Y = 7;"))
        self.assertEqual(code, 1)
        self.assertIn("NCP_Y", err)

    def test_multiline_const_rejected(self):
        code, err = self.run_check(self.with_header_lines("static const uint32_t NCP_Z\n    = 9;"))
        self.assertEqual(code, 1)
        self.assertIn("NCP_Z", err)

    def test_const_without_initialiser_rejected(self):
        code, _ = self.run_check(self.with_header_lines("extern const int NCP_W;"))
        self.assertEqual(code, 1)

    def test_comments_are_ignored(self):
        code, _ = self.run_check(self.with_header_lines(
            "/* an enum would be wrong here: NCP_X = 3 */\n// static const int NCP_Q = 1;"))
        self.assertEqual(code, 0)

    def test_define_expression_rejected(self):
        code, _ = self.run_check(self.with_header_lines("#define NCP_EXPR (NCP_PAGE_SIZE * 2)"))
        self.assertEqual(code, 1)

    # Review round 1 of PR #21, finding 2: preprocessor tricks.
    def test_digraph_redefine_rejected(self):
        text = HEADER.read_text().replace(
            "#endif /* NCPROTO_H */",
            "%:undef NCP_TORN_RETRIES\n%:define NCP_TORN_RETRIES 8\n#endif /* NCPROTO_H */")
        self.assertNotEqual(text, HEADER.read_text())
        code, err = self.run_check(text)
        self.assertEqual(code, 1)
        self.assertIn("NCP_TORN_RETRIES", err)

    def test_undef_redefine_rejected(self):
        text = HEADER.read_text().replace(
            "#endif /* NCPROTO_H */",
            "#undef NCP_TORN_RETRIES\n#define NCP_TORN_RETRIES 8\n#endif /* NCPROTO_H */")
        code, err = self.run_check(text)
        self.assertEqual(code, 1)
        self.assertIn("NCP_TORN_RETRIES", err)

    def test_undef_alone_rejected(self):
        text = HEADER.read_text().replace(
            "#endif /* NCPROTO_H */", "#undef NCP_PROMPT_MAX\n#endif /* NCPROTO_H */")
        self.assertEqual(self.run_check(text)[0], 1)

    def test_comment_inside_directive_rejected(self):
        code, err = self.run_check(self.with_header_lines("#  /* x */ define NCP_TORN_RETRIES_X 1"))
        self.assertEqual(code, 1)
        self.assertIn("NCP_TORN_RETRIES_X", err)

    def test_trigraph_directive_rejected(self):
        code, _ = self.run_check(self.with_header_lines("??=define NCP_TRI 3"))
        self.assertEqual(code, 1)

    def test_line_continuation_name_rejected(self):
        code, _ = self.run_check(self.with_header_lines("#define NCP_SPLIT\\\n 3"))
        self.assertEqual(code, 1)

    def test_prose_value_checked(self):
        doc = DOC.read_text().replace("`NCP_TORN_MIN_MS` = 500", "`NCP_TORN_MIN_MS` = 50", 1)
        self.assertNotEqual(doc, DOC.read_text())
        self.assertEqual(self.run_check(doc_text=doc)[0], 1)


if __name__ == "__main__":
    unittest.main()
