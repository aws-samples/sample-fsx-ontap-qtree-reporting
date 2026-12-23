#!/usr/bin/env python3
"""Synchronize the tested Lambda source into CloudFormation ZipFile blocks.

The inline copy is re-indented to one space per block level, and the ZipFile
block sits at the smallest YAML indentation, so each template stays under the
CloudFormation TemplateBody limit. src/ stays the readable source. --check
proves that the code CloudFormation reads from each template parses to the
same Python AST as src/, docstrings included.
"""

from __future__ import annotations

import argparse
import ast
import io
import re
import sys
import tokenize
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_SOURCES = {
    ROOT / "examples" / "storage.yaml": ROOT / "src" / "configurator.py",
    ROOT / "reporting.yaml": ROOT / "src" / "reporter.py",
}
CLOUDFORMATION_TEMPLATE_BODY_MAX_BYTES = 51_200
BEGIN = "# BEGIN GENERATED INLINE LAMBDA"
END = "# END GENERATED INLINE LAMBDA"
ZIPFILE_KEY = re.compile(r"^( *)ZipFile: \|\d?$")
OPENING = "([{"
CLOSING = ")]}"


def _depth_for_comment(column: int, widths: list[int], next_code) -> int:
    # A comment takes the depth of the code it lines up with: the next
    # statement, else an open block, else one level below the deepest one.
    if next_code is not None and column == next_code[0]:
        return next_code[1]
    if column in widths:
        return widths.index(column)
    return sum(1 for width in widths if width < column)


def compact_indentation(source: str) -> str:
    """Re-indent Python source to one space per block level.

    Block depth comes from the INDENT and DEDENT tokens. Lines inside
    brackets or after a backslash get the block depth plus their bracket
    depth. A line that starts inside a string token (a docstring, a
    triple-quoted or backslash-continued string, an f-string) is kept byte
    for byte, because its leading whitespace is string data. Comment-only
    lines take the depth of the code they line up with.
    """
    lines = source.splitlines(keepends=True)
    tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    verbatim: set[int] = set()
    leading: dict[int, str] = {}
    pending_comments: list[tuple[int, int, list[int]]] = []
    fstring_starts: list[int] = []
    widths = [0]
    depth = 0
    nesting = 0
    logical_start = True
    for token in tokens:
        kind, text, (row, column), (end_row, _), _ = token
        name = tokenize.tok_name[kind]
        if name == "INDENT":
            depth += 1
            widths.append(len(text))
            continue
        if name == "DEDENT":
            depth -= 1
            widths.pop()
            continue
        if name == "FSTRING_START":
            fstring_starts.append(row)
        elif name == "FSTRING_END":
            verbatim.update(range(fstring_starts.pop() + 1, end_row + 1))
        if end_row > row:
            verbatim.update(range(row + 1, end_row + 1))
        if name in ("NEWLINE", "NL", "ENDMARKER"):
            if nesting == 0:
                logical_start = True
            if name == "ENDMARKER":
                for comment_row, comment_column, snapshot in pending_comments:
                    leading[comment_row] = " " * _depth_for_comment(
                        comment_column, snapshot, None
                    )
            continue
        if row not in leading and row not in verbatim:
            if not logical_start:
                if nesting == 0:  # after a backslash
                    level = 1
                else:  # a closing bracket lines up with the line that opened it
                    level = nesting - (kind == tokenize.OP and text in CLOSING)
                leading[row] = " " * (depth + level)
            elif name == "COMMENT":
                pending_comments.append((row, column, list(widths)))
                leading[row] = ""
            else:
                for comment_row, comment_column, snapshot in pending_comments:
                    leading[comment_row] = " " * _depth_for_comment(
                        comment_column, snapshot, (column, depth)
                    )
                pending_comments = []
                leading[row] = " " * depth
        if name != "COMMENT":
            logical_start = False
        if kind == tokenize.OP and text in OPENING:
            nesting += 1
        elif kind == tokenize.OP and text in CLOSING:
            nesting -= 1

    compacted = []
    for row, line in enumerate(lines, start=1):
        if row in verbatim:
            compacted.append(line)
        elif row in leading:
            compacted.append(leading[row] + line.lstrip(" \t"))
        else:
            # A blank line outside any string.
            compacted.append("\n" if line.endswith("\n") else "")
    result = "".join(compacted)
    assert_same_program(source, result, "compacted source")
    return result


def assert_same_program(source: str, inlined: str, where: str) -> None:
    if ast.dump(ast.parse(source)) != ast.dump(ast.parse(inlined)):
        raise RuntimeError(f"{where} does not parse to the same Python AST as src/")


def rendered_template(template: Path, source: str) -> str:
    content = template.read_text()
    try:
        prefix, remainder = content.split(f"{BEGIN}\n", 1)
        _, suffix = remainder.split(f"{END}\n", 1)
    except ValueError as error:
        raise RuntimeError(f"Inline markers are invalid in {template.name}") from error

    head, key_line = prefix.rsplit("\n", 1)[0].rsplit("\n", 1)
    match = ZIPFILE_KEY.match(key_line)
    if not match:
        raise RuntimeError(f"{template.name}: the line before {BEGIN} must be 'ZipFile: |'")
    # The indentation indicator puts the block content one space deeper than
    # the ZipFile key, the smallest indentation YAML allows.
    key_indent = match.group(1)
    indent = key_indent + " "
    compacted = compact_indentation(source)
    indented_source = "".join(
        f"{indent}{line}\n" if line else "\n" for line in compacted.splitlines()
    )
    return (
        f"{head}\n{key_indent}ZipFile: |1\n"
        f"{indent}{BEGIN}\n"
        f"{indented_source}"
        f"{indent}{END}\n"
        f"{suffix}"
    )


def inline_code(template_text: str) -> str:
    """Return the ZipFile code that a YAML parser reads from the template."""
    import yaml  # PyYAML ships with cfn-lint, which make validate also needs.

    class TemplateLoader(yaml.SafeLoader):
        pass

    TemplateLoader.add_multi_constructor("!", lambda loader, suffix, node: None)
    # The same steps as yaml.load, on a SafeLoader subclass.
    loader = TemplateLoader(template_text)
    try:
        resources = loader.get_single_data()["Resources"]
    finally:
        loader.dispose()
    found = [
        resource["Properties"]["Code"]["ZipFile"]
        for resource in resources.values()
        if isinstance(resource.get("Properties", {}).get("Code", {}).get("ZipFile"), str)
        and BEGIN in resource["Properties"]["Code"]["ZipFile"]
    ]
    if len(found) != 1:
        raise RuntimeError(f"expected one generated ZipFile block, found {len(found)}")
    return found[0]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail when a template's inline source is out of date or not the same program",
    )
    args = parser.parse_args()

    stale = []
    for template, source_path in TEMPLATE_SOURCES.items():
        source = source_path.read_text()
        rendered = rendered_template(template, source)
        rendered_size = len(rendered.encode())
        if rendered_size > CLOUDFORMATION_TEMPLATE_BODY_MAX_BYTES:
            raise RuntimeError(
                f"{template.name} is {rendered_size} bytes; direct CloudFormation "
                f"templates are limited to {CLOUDFORMATION_TEMPLATE_BODY_MAX_BYTES}"
            )
        current = template.read_text()
        if args.check:
            try:
                assert_same_program(
                    source, inline_code(current), f"The ZipFile code in {template.name}"
                )
            except (RuntimeError, SyntaxError) as error:
                print(f"{template.name}: {error}", file=sys.stderr)
                return 1
            print(
                f"{template.name}: ZipFile code has the same AST as "
                f"{source_path.relative_to(ROOT)}; template is {rendered_size} bytes"
            )
        if rendered == current:
            continue
        if args.check:
            stale.append(template.name)
        else:
            template.write_text(rendered)

    if stale:
        print(f"Inline Lambda source is stale in: {', '.join(stale)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
