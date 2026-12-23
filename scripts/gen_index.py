#!/usr/bin/env python3
"""Generate the PMIC register-map index page (dist/index.html).

Usage: gen_index.py <pmic> [<pmic> ...]
Prints the index HTML to stdout.
"""
import sys

STYLE_LINES = [
    "<style>",
    "body { font-family: sans-serif; margin: 20px; background: #f5f5f5; }",
    "h1 { color: #2c3e50; }",
    "ul { list-style: none; padding: 0; }",
    "li { margin: 8px 0; }",
    "a { text-decoration: none; color: #2980b9; font-size: 1.1em; }",
    "a:hover { text-decoration: underline; }",
    "</style>",
]


def main():
    pmics = sys.argv[1:]
    lines = [
        "<!DOCTYPE html>",
        "<html>",
        '<head><meta charset="UTF-8"><title>PMIC Register Maps</title>',
    ]
    lines += STYLE_LINES
    lines.append(
        '<meta name="google-site-verification" '
        'content="TKJgON1eEKtLb3MaznFUpSRAGmv8QItV_txWuY6VO7M" />'
    )
    lines.append("</head><body>")
    lines.append("<h1>MediaTek PMIC Register Maps</h1>")
    lines.append("<ul>")
    for p in pmics:
        lines.append('<li><a href="regmap/%s.html">%s</a></li>' % (p, p))
    lines.append("</ul>")
    lines.append(
        '<p><a href="https://github.com/akku1139/mtk-pmic-datasheet/">'
        "Check on GitHub</a></p>"
    )
    lines.append("</body></html>")
    sys.stdout.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
