import ast
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import sync_inline

TRICKY = '''\
"""Module docstring.

    Indented docstring text is data.
"""
import os  # trailing comment


# comment before a class
class Outer:
    """Class docstring."""

    # comment that lines up with the first method
    def method(self, value):
        """Method docstring.

        Second line keeps its spaces.
        """
        if value:
            # comment inside a nested block
            for item in (
                1,
                2,  # comment inside brackets
            ):
                text = """first
    four spaces stay
        eight spaces stay
"""
                total = item + \\
                    value
            # comment at the end of the if block
        else:
                return "a\\
    continued string"
        call(
            f"{value} and {
                value}" if False else "x",
            [
                {"key": [value]},
            ],
        )
# odd comment at column 0 inside the method
      # odd comment at an odd column
        return {"text": text, "total": total}


def tail():
    return os.sep
'''


class CompactIndentationTest(unittest.TestCase):
    def test_simple_blocks_use_one_space_per_level(self):
        source = (
            "def f(x):\n"
            "    if x:\n"
            "        # note\n"
            "        return [\n"
            "            x,\n"
            "        ]\n"
            "    return None\n"
        )
        self.assertEqual(
            "def f(x):\n"
            " if x:\n"
            "  # note\n"
            "  return [\n"
            "   x,\n"
            "  ]\n"
            " return None\n",
            sync_inline.compact_indentation(source),
        )

    def test_tricky_source_keeps_the_same_ast_and_strings(self):
        try:
            ast.parse(TRICKY)
        except SyntaxError:
            # Multi-line f-string expressions need Python 3.12.
            source = TRICKY.replace("{\n                value}", "{value}")
        else:
            source = TRICKY
        compacted = sync_inline.compact_indentation(source)

        self.assertEqual(ast.dump(ast.parse(source)), ast.dump(ast.parse(compacted)))
        for kept in (
            "\n    Indented docstring text is data.\n",
            "\n        Second line keeps its spaces.\n        \"\"\"\n",
            "\n    four spaces stay\n        eight spaces stay\n\"\"\"\n",
            "\n    continued string\"\n",
        ):
            self.assertIn(kept, compacted)
        self.assertIn("\n# comment before a class\nclass Outer:\n", compacted)
        self.assertIn("\n # comment that lines up with the first method\n def ", compacted)
        self.assertIn("\n   # comment inside a nested block\n   for ", compacted)
        self.assertIn("\n    2,  # comment inside brackets\n   ):\n", compacted)
        self.assertIn("\n    total = item + \\\n     value\n", compacted)
        self.assertIn("\n   # comment at the end of the if block\n  else:\n", compacted)
        self.assertIn("\n# odd comment at column 0 inside the method\n", compacted)
        self.assertIn("\n  # odd comment at an odd column\n  return {", compacted)
        self.assertIn("\n\ndef tail():\n return os.sep\n", compacted)
        self.assertEqual(len(source.splitlines()), len(compacted.splitlines()))
        self.assertLess(len(compacted), len(source))

    def test_a_different_program_fails_the_check(self):
        with self.assertRaisesRegex(RuntimeError, "same Python AST"):
            sync_inline.assert_same_program("x = 1\n", "x = 2\n", "test copy")
        with self.assertRaisesRegex(RuntimeError, "same Python AST"):
            sync_inline.assert_same_program('"""a\n  b"""\n', '"""a\n b"""\n', "test copy")


class InlineCodeTest(unittest.TestCase):
    def test_reads_the_generated_block_through_yaml(self):
        try:
            import yaml  # noqa: F401
        except ModuleNotFoundError:
            self.skipTest("PyYAML is not installed")
        template = (
            "Resources:\n"
            "  Fn:\n"
            "    Type: AWS::Lambda::Function\n"
            "    Properties:\n"
            "      Role: !GetAtt Role.Arn\n"
            "      Code:\n"
            "        ZipFile: |1\n"
            f"         {sync_inline.BEGIN}\n"
            "          # starts with a space\n"
            "         if True:\n"
            "          pass\n"
            f"         {sync_inline.END}\n"
        )
        self.assertEqual(
            f"{sync_inline.BEGIN}\n # starts with a space\nif True:\n pass\n{sync_inline.END}\n",
            sync_inline.inline_code(template),
        )


if __name__ == "__main__":
    unittest.main()
