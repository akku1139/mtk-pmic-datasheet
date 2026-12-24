#!/usr/bin/env python3
"""
MediaTek PMIC register-map parser.

Reads upmu_hw.h and upmu_common.c, extracts register addresses, bitfield
mask/shift definitions and read/write access functions, and emits JSON.

Two source generations are supported:

* plain style (mt6320/mt6323/mt6331/mt6397 ...):
      #define CHR_CON0 ((UINT32)(PMIC_REG_BASE+0x0000))
      pmic_read_interface((U32)(CHR_CON0), (&val), (U32)(MASK), (U32)(SHIFT))

* banked 8-bit style (mt6329 / mt6575 / mt6577 ...):
      BANK0_CHARGER = BANK0_CHR_CON0          (alias in pmic_mt6329_hw.h)
      #define CHR_CON0_OFFSET 0x00            (block-relative offset)
      pmic_read_interface((kal_uint8)(BANK0_CHARGER + CHR_CON0_OFFSET),
                          (&val), (kal_uint8)(BANK_0_..._MASK), ...)
      pmic_bank1_read_interface(...)

Any extra *.h files next to upmu_hw.h (e.g. pmic_mt6329_hw.h holding the
BANK0_/BANK1_ base addresses) are loaded automatically.
"""

import ast
import glob
import json
import os
import re
import sys

TYPE_WORDS = frozenset("""
u8 u16 u32 u64 s8 s16 s32 s64
uint8_t uint16_t uint32_t uint64_t int8_t int16_t int32_t int64_t
uint8 uint16 uint32 uint64 int8 int16 int32 int64
kal_uint8 kal_uint16 kal_uint32 kal_int8 kal_int16 kal_int32
unsigned signed int char long short void const volatile
ulong uint uchar bool size_t
""".split())

MASK_SUFFIX = "_MASK"
SHIFT_SUFFIX = "_SHIFT"
OFFSET_SUFFIX = "_OFFSET"
ADDR_SUFFIX = "_ADDR"


class EvalError(Exception):
    pass


def parse_int(text):
    """Parse a C integer literal: 0x.. hex, otherwise decimal (never octal)."""
    text = text.strip()
    if text.lower().startswith("0x"):
        return int(text, 16)
    return int(text, 10)


def strip_c_casts(expr):
    """Remove parenthesized C cast groups such as (U32), (kal_uint8) or
    (unsigned int). Parenthesized expressions containing operators or
    non-type identifiers are left untouched."""
    group_re = re.compile(r"\(([^()]*)\)")
    words_re = re.compile(r"[A-Za-z_]\w*")

    def is_cast(inner):
        words = words_re.findall(inner)
        return bool(words) and all(w.lower() in TYPE_WORDS for w in words)

    prev = None
    while prev != expr:
        prev = expr

        def repl(match):
            return " " if is_cast(match.group(1)) else match.group(0)

        expr = group_re.sub(repl, expr)
    return expr


def expand_macros(expr, macros, max_passes=64):
    """Replace known object-like macro names with parenthesized definitions.
    Unknown identifiers are left in place for the evaluator to reject."""
    name_re = re.compile(r"\b([A-Za-z_]\w*)\b")
    for _ in range(max_passes):
        new_expr = name_re.sub(
            lambda m: " ( " + macros[m.group(1)] + " ) "
            if m.group(1) in macros else m.group(0),
            expr,
        )
        if new_expr == expr:
            break
        expr = new_expr
    return expr


def translate_bitops(expr):
    """Rewrite Linux BIT(n) / GENMASK(h,l) helpers into arithmetic so the
    AST evaluator (which rejects function calls) can compute mask values."""
    gm = re.compile(r"\bGENMASK(?:_ULL)?\s*\(\s*([^,()]+?)\s*,\s*([^,()]+?)\s*\)")
    while True:
        new_expr = gm.sub(
            lambda m: "((((1 << ((%s) - (%s) + 1)) - 1) << (%s)))"
            % (m.group(1), m.group(2), m.group(2)),
            expr,
        )
        if new_expr == expr:
            break
        expr = new_expr
    bit = re.compile(r"\b_?BIT(?:_ULL)?\s*\(\s*([^()]+?)\s*\)")
    while True:
        new_expr = bit.sub(lambda m: "(1 << ((%s)))" % m.group(1), expr)
        if new_expr == expr:
            break
        expr = new_expr
    return expr


def safe_eval(expr, macros):
    """Expand macros, strip casts and evaluate a purely arithmetic C expr.
    Returns an int or raises EvalError."""
    expr = translate_bitops(expr)
    expr = expand_macros(expr, macros)
    expr = strip_c_casts(expr).strip()
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise EvalError(str(exc))

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, int):
                raise EvalError("constant")
            return node.value
        if isinstance(node, ast.BinOp):
            left, right = ev(node.left), ev(node.right)
            op = node.op
            if isinstance(op, ast.Add):
                return left + right
            if isinstance(op, ast.Sub):
                return left - right
            if isinstance(op, ast.Mult):
                return left * right
            if isinstance(op, ast.Div):
                return left // right
            if isinstance(op, ast.LShift):
                return left << right
            if isinstance(op, ast.RShift):
                return left >> right
            if isinstance(op, ast.BitOr):
                return left | right
            if isinstance(op, ast.BitAnd):
                return left & right
            if isinstance(op, ast.BitXor):
                return left ^ right
            raise EvalError("operator")
        if isinstance(node, ast.UnaryOp):
            value = ev(node.operand)
            if isinstance(node.op, ast.USub):
                return -value
            if isinstance(node.op, ast.UAdd):
                return +value
            if isinstance(node.op, ast.Invert):
                return ~value
            raise EvalError("unary")
        if isinstance(node, ast.Name):
            raise EvalError("unresolved identifier: " + node.id)
        raise EvalError("node: " + type(node).__name__)

    return ev(tree)

# ---------------------------------------------------------------------------
# Header parsing
# ---------------------------------------------------------------------------

DEFINE_RE = re.compile(
    r'^[ \t]*#[ \t]*define[ \t]+([A-Za-z_]\w*)(\([^)]*\))?[ \t]+(.*?)[ \t]*$',
    re.MULTILINE,
)
HEX_RE = re.compile(r"0x[0-9A-Fa-f]+")


def clean_define_value(raw):
    raw = re.sub(r"//.*$", "", raw)
    raw = re.sub(r"/\*.*?\*/", "", raw, flags=re.DOTALL)
    return raw.strip()


def load_headers(hw_path):
    """Load every *.h next to hw_path.

    Returns:
        macros:     name -> raw definition (all object-like macros)
        field_defs: base name -> {"mask": int|None, "shift": int|None}
        regs:       ordered dict register name -> evaluated address int
    """
    hw_dir = os.path.dirname(os.path.abspath(hw_path))
    paths = sorted(glob.glob(os.path.join(hw_dir, "*.h")))
    abs_hw = os.path.abspath(hw_path)
    if abs_hw not in [os.path.abspath(p) for p in paths]:
        paths.insert(0, hw_path)

    macros = {}
    field_defs = {}
    candidates = []  # (name, value) in definition order
    field_addr_raw = {}  # field base name -> register expression (newer ADDR style)
    literal_addr_raw = []  # (name, base, value) for "_ADDR <literal int>" defines

    for path in paths:
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                content = fh.read()
        except OSError:
            continue

        # C preprocessor translation phase 2: a trailing backslash splices
        # a continued macro onto one logical line. Newer PMIC headers write
        # FOO_ADDR as "#define FOO_ADDR \\\n    REGISTER"; without joining,
        # the value parses as empty. Files without continuations are unchanged.
        content = re.sub(r"\\\r?\n", "", content)

        for match in DEFINE_RE.finditer(content):
            name = match.group(1)
            funclike = match.group(2)
            value = clean_define_value(match.group(3))
            if funclike or value == "":
                continue

            macros[name] = value

            if name.endswith(MASK_SUFFIX):
                base = name[: -len(MASK_SUFFIX)]
                entry = field_defs.setdefault(base, {"mask": None, "shift": None})
                try:
                    entry["mask"] = parse_int(value)
                except ValueError:
                    try:
                        entry["mask"] = safe_eval(value, macros)
                    except EvalError:
                        pass
            elif name.endswith(SHIFT_SUFFIX):
                base = name[: -len(SHIFT_SUFFIX)]
                entry = field_defs.setdefault(base, {"mask": None, "shift": None})
                try:
                    entry["shift"] = parse_int(value)
                except ValueError:
                    try:
                        entry["shift"] = safe_eval(value, macros)
                    except EvalError:
                        pass
            elif name.endswith(ADDR_SUFFIX):
                base = name[: -len(ADDR_SUFFIX)]
                if HEX_RE.search(value):
                    # Mainline / vendor register header: FIELD_ADDR is the
                    # literal register address (e.g. FIELD_ADDR 0x240). It is
                    # only a field if FIELD also has a MASK or SHIFT (checked
                    # after all headers); otherwise it is an ordinary address
                    # constant (e.g. the I2C slave address 0xC0).
                    literal_addr_raw.append((name, base, value))
                    candidates.append((name, value))  # tentative; dropped if field
                else:
                    # Pointer style: FIELD_ADDR names the register macro that
                    # contains FIELD (e.g. PMIC_RG_X_ADDR -> REG_CON0).
                    field_addr_raw[base] = value
            elif not name.endswith(OFFSET_SUFFIX) and HEX_RE.search(value):
                # Register / address constant. Pure aliases (value is another
                # macro with no literal) stay in macros for expansion but are
                # not listed as standalone registers.
                candidates.append((name, value))

    # Literal-address *_ADDR defines are field pointers only when the base
    # also has a MASK or SHIFT; otherwise keep them as ordinary address
    # constants / registers (e.g. PMIC_SLAVE_ADDR).
    literal_addr = {}
    literal_field_names = set()
    for name, base, value in literal_addr_raw:
        if base not in field_defs:
            continue  # not a field: keep the tentative candidate in order
        literal_field_names.add(name)
        try:
            literal_addr[base] = parse_int(value)
        except ValueError:
            try:
                literal_addr[base] = safe_eval(value, macros)
            except EvalError:
                pass
    if literal_field_names:
        candidates = [(n, v) for (n, v) in candidates if n not in literal_field_names]

    regs = {}
    for name, value in candidates:
        try:
            addr = safe_eval(value, macros)
        except EvalError:
            continue
        if isinstance(addr, int):
            regs[name] = addr

    # Newer PMICs associate fields to registers through FIELD_ADDR macros
    # rather than through read/write call sites. R/W access is not encoded in
    # that table, so it is left unknown ("?"); only the bit layout is taken.
    header_fields = {}
    for fbase, reg_expr in field_addr_raw.items():
        if fbase not in field_defs:
            continue
        words = re.findall(r"[A-Za-z_]\w*", strip_c_casts(reg_expr))
        reg_name = next((w for w in words if w in regs), None)
        if reg_name is None:
            continue
        info = field_defs[fbase]
        header_fields.setdefault(reg_name, {})[fbase] = {
            "mask": info.get("mask"),
            "shift": info.get("shift"),
            "access": "?",
        }

    return macros, field_defs, regs, header_fields, literal_addr


# ---------------------------------------------------------------------------
# C call extraction (balanced parentheses, top-level comma split)
# ---------------------------------------------------------------------------

CALL_START_RE = re.compile(r"\bpmic_[A-Za-z0-9_]*interface[A-Za-z0-9_]*\s*\(")


def find_matching_paren(text, open_index):
    depth = 0
    quote = None
    i = open_index
    n = len(text)
    while i < n:
        ch = text[i]
        if quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def split_top_level_args(arg_str):
    args = []
    depth = 0
    quote = None
    current = []
    for ch in arg_str:
        if quote:
            current.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            current.append(ch)
        elif ch == "(":
            depth += 1
            current.append(ch)
        elif ch == ")":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    tail = "".join(current).strip()
    if tail or args:
        args.append(tail)
    return args


def extract_calls(c_text):
    calls = []
    for match in CALL_START_RE.finditer(c_text):
        open_paren = c_text.find("(", match.start())
        close = find_matching_paren(c_text, open_paren)
        if close == -1:
            continue
        fname = match.group(0)
        fname = fname[: fname.rfind("(")].strip()
        inner = c_text[open_paren + 1: close]
        args = split_top_level_args(inner)
        if len(args) < 4:
            continue
        lower = fname.lower()
        calls.append({
            "is_read": ("read" in lower) and ("config" not in lower) and ("write" not in lower),
            "is_bank1": "bank1" in lower,
            "fname": fname,
            "args": args,
        })
    return calls

# ---------------------------------------------------------------------------
# Call processing: associate fields with registers / addresses
# ---------------------------------------------------------------------------

def reg_bank(name):
    if name.startswith("BANK1_"):
        return 1
    if name.startswith("BANK0_"):
        return 0
    return None


def process_calls(calls, macros, field_defs, regs):
    addr_index = {}
    for name, addr in regs.items():
        addr_index.setdefault((reg_bank(name), addr), []).append(name)

    access_map = {}   # target register name -> {field: {mask,shift,access}}
    renames = {}      # header register name -> preferred display name
    orphans = []      # (synth_name, addr, bank) for base+offset regs w/o header base

    def handle(call, token):
        args = call["args"]
        reg_expr = strip_c_casts(args[0])
        mask_expr = strip_c_casts(args[2])
        shift_expr = strip_c_casts(args[3])

        if call["is_bank1"] or "BANK1_" in reg_expr:
            bank = 1
        elif "BANK0_" in reg_expr:
            bank = 0
        else:
            bank = None

        words = re.findall(r"[A-Za-z_]\w*", reg_expr)
        offset_word = next((w for w in words if w.endswith(OFFSET_SUFFIX)), None)
        is_expression = (
            offset_word is not None
            or "+" in reg_expr
            or "-" in reg_expr
        )

        try:
            addr = safe_eval(reg_expr, macros)
        except EvalError:
            return  # unresolved: function parameter, pFlag->.., undefined macro

        mask_name = None
        for word in re.findall(r"[A-Za-z_]\w*", mask_expr):
            if word.endswith(MASK_SUFFIX):
                mask_name = word
                break
        if mask_name is None:
            return  # literal/param mask: generic wrapper, not register-specific
        field_base = mask_name[: -len(MASK_SUFFIX)]

        mask_val = field_defs.get(field_base, {}).get("mask")
        shift_val = field_defs.get(field_base, {}).get("shift")
        if mask_val is None:
            try:
                mask_val = safe_eval(mask_expr, macros)
            except EvalError:
                mask_val = None
        if shift_val is None:
            try:
                shift_val = safe_eval(shift_expr, macros)
            except EvalError:
                shift_val = None

        # Resolve which named register this call belongs to.
        if is_expression:
            offset_name = offset_word[: -len(OFFSET_SUFFIX)] if offset_word else None
            candidates = addr_index.get((bank, addr), [])
            if len(candidates) == 1:
                target = candidates[0]
                if offset_name:
                    renames[target] = offset_name
            elif len(candidates) > 1:
                preferred = None
                if offset_name:
                    for cand in candidates:
                        if cand == offset_name or cand.endswith(offset_name):
                            preferred = cand
                            break
                target = preferred or candidates[0]
                if offset_name:
                    renames[target] = offset_name
            else:
                target = offset_name or f"REG_{addr:04X}"
                orphans.append((target, addr, bank))
        else:
            direct = next((w for w in words if w in regs), None)
            if direct is not None:
                target = direct
            else:
                candidates = addr_index.get((bank, addr), [])
                if not candidates:
                    return
                target = candidates[0]

        reg_fields = access_map.setdefault(target, {})
        info = reg_fields.get(field_base)
        if info is None:
            info = {"mask": mask_val, "shift": shift_val, "access": ""}
            reg_fields[field_base] = info
        else:
            if info.get("mask") is None:
                info["mask"] = mask_val
            if info.get("shift") is None:
                info["shift"] = shift_val

        if token not in info["access"]:
            info["access"] += token

    # Reads first, then writes, to preserve historical access ordering
    # ("read", "write", "readwrite").
    for call in calls:
        if call["is_read"]:
            handle(call, "read")
    for call in calls:
        if not call["is_read"]:
            handle(call, "write")

    return access_map, renames, orphans


# ---------------------------------------------------------------------------
# JSON output
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Third-generation (regmap / Richtek-style helper) PMIC drivers
# (MT6360 / MT6370 generation): registers from RT_REG_DECL tables, fields
# from MASK/SHIFT macros, association/access from the regmap helper calls.
# ---------------------------------------------------------------------------

_REG_DECL_RE = re.compile(r"RT_REG_DECL\s*\(\s*([A-Za-z_]\w*)")
_HELPER_CALL_RE = re.compile(
    r"\b((?:mt\d+[a-z0-9_]*|rt\d+[a-z0-9_]*|regmap)"
    r"_(?:reg_)?(?:update_bits|set_bits|clr_bits|test_bit|set_bit|clr_bit|read|write))\s*\("
)
_TERNARY_HELPER_RE = re.compile(
    r"\(\s*[^;{}()?]*?\?\s*([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)\s*\)\s*\("
)
_I2C_CALL_RE = re.compile(r"\b(i2c_smbus_(?:write|read)[a-z_]*)\s*\(")


def strip_c_comments(text):
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    text = re.sub(r"//[^\n]*", "", text)
    return text


def model_prefix(names):
    for name in names:
        m = re.match(r"((?:MT|RT)\d+[A-Z]?)", name)
        if m:
            return m.group(1)
    return ""


def derive_field_name(name, prefix):
    rest = name
    if prefix and rest.startswith(prefix + "_"):
        rest = rest[len(prefix) + 1:]
    if rest.startswith("MASK_"):
        return rest[len("MASK_"):]
    if "_MASK_" in rest:
        return rest.split("_MASK_", 1)[1]
    if rest.endswith("_MASK"):
        return rest[: -len("_MASK")]
    if rest.endswith("MASK"):
        return rest[: -len("MASK")]
    return rest


def table_field_name(base, prefix):
    """Field name for mainline literal-ADDR tables: strip the model prefix and
    an optional PMIC_ / RG_ qualifier (e.g. MT6373_PMIC_RG_BUCK_VBUCK0_EN ->
    BUCK_VBUCK0_EN)."""
    rest = base
    if prefix and rest.startswith(prefix + "_"):
        rest = rest[len(prefix) + 1:]
    if rest.startswith("PMIC_"):
        rest = rest[len("PMIC_"):]
    if rest.startswith("RG_"):
        rest = rest[len("RG_"):]
    return rest


def parse_regmap_style(macros, c_texts):
    """Parse Richtek/regmap-style PMIC sources.

    Returns (regs, banks, fields) or (None, None, None) if the sources are
    not this generation (no RT_REG_DECL tables).
    """
    all_c = "\n".join(c_texts)
    reg_decl_names = _REG_DECL_RE.findall(all_c)
    if not reg_decl_names:
        return None, None, None

    regs = {}
    for name in reg_decl_names:
        if name in regs or name not in macros:
            continue
        try:
            addr = safe_eval(macros[name], macros)
        except EvalError:
            continue
        if isinstance(addr, int) and addr >= 0:
            regs[name] = addr
    if not regs:
        return None, None, None
    reg_set = set(regs)
    prefix = model_prefix(list(regs))

    # Field masks: header macros whose name contains MASK (excluding registers).
    mask_map = {}
    for name, raw in macros.items():
        if name in reg_set or "MASK" not in name.upper():
            continue
        try:
            mask = safe_eval(raw, macros)
        except EvalError:
            continue
        if not isinstance(mask, int) or mask <= 0 or mask > 0xFFFFFFFF:
            continue
        # These masks are already shifted to their bit position; normalize to
        # an unshifted width mask plus the lsb shift (the convention json2html
        # and the gen2 masks use: bits [shift .. shift+width-1]).
        shift = (mask & -mask).bit_length() - 1
        mask_map[name] = {
            "field": derive_field_name(name, prefix),
            "mask": mask >> shift,
            "shift": shift,
        }

    # Map SHIFT/SHFT macros to their field's MASK macro: some helpers (e.g.
    # mt6370_pmu_reg_test_bit) take the shift instead of the mask.
    shift_map = {}
    for name in macros:
        up = name.upper()
        if "SHIFT" not in up and "SHFT" not in up:
            continue
        if name in reg_set:
            continue
        for cand in (name.replace("SHIFT", "MASK"), name.replace("SHFT", "MASK")):
            if cand in mask_map:
                shift_map[name] = cand
                break

    # Association + access from regmap helper call sites.
    scan = strip_c_comments(all_c)
    fields = {r: {} for r in regs}

    def add(reg, mask_macro, op):
        entry = mask_map.get(mask_macro)
        if entry is None:
            return
        fld = fields.setdefault(reg, {}).setdefault(
            entry["field"],
            {"mask": entry["mask"], "shift": entry["shift"], "access": ""},
        )
        s = fld["access"]
        has_read = ("read" in s) or (op == "read")
        has_write = ("write" in s) or (op == "write")
        fld["access"] = ("read" if has_read else "") + ("write" if has_write else "")

    def classify_args(args):
        found_reg, found_mask, var = [], [], None
        for arg in args:
            mm = re.match(r"^\s*&\s*([A-Za-z_]\w*)\s*$", arg)
            if mm and var is None:
                var = mm.group(1)
            for ident in re.findall(r"[A-Za-z_]\w*", arg):
                if ident in reg_set:
                    if ident not in found_reg:
                        found_reg.append(ident)
                elif ident in mask_map:
                    if ident not in found_mask:
                        found_mask.append(ident)
                elif ident in shift_map:
                    mk = shift_map[ident]
                    if mk not in found_mask:
                        found_mask.append(mk)
        return found_reg, found_mask, var

    def is_write_call(name):
        low = name.lower()
        return any(k in low for k in (
            "update_bits", "set_bits", "clr_bits", "set_bit", "clr_bit", "write"))

    def is_read_call(name):
        low = name.lower()
        if is_write_call(name):
            return False
        return any(k in low for k in ("read", "test_bit"))

    def handle_call(fname, open_idx, lookback, op_override):
        close = find_matching_paren(scan, open_idx)
        if close == -1:
            return
        args = split_top_level_args(scan[open_idx + 1:close])
        found_reg, found_mask, var = classify_args(args)
        if len(found_reg) != 1:
            return
        reg = found_reg[0]
        if found_mask:
            if op_override is not None:
                op = op_override
            elif is_write_call(fname):
                op = "write"
            elif is_read_call(fname):
                op = "read"
            else:
                op = "write"
            for mk in found_mask:
                add(reg, mk, op)
            return
        if op_override is None and is_read_call(fname):
            # reg_read(dev, REG, &var) or var = reg_read(dev, REG), followed
            # by (var & MASK); also reg_read(...) & MASK directly.
            if var is None:
                pre = scan[max(0, lookback - 120): lookback]
                am = re.search(r"([A-Za-z_]\w*)\s*=\s*$", pre)
                if am:
                    var = am.group(1)
            window = scan[close: close + 800]
            if var is not None:
                for mm in re.finditer(
                    r"\b" + re.escape(var) + r"\b\s*[&|]\s*~?\s*\(*\s*([A-Za-z_]\w*)",
                    window,
                ):
                    if mm.group(1) in mask_map:
                        add(reg, mm.group(1), "read")
                for mm in re.finditer(
                    r"~?\s*\(*\s*([A-Za-z_]\w*)\s*\)*\s*[&|]\s*\b" + re.escape(var) + r"\b",
                    window,
                ):
                    if mm.group(1) in mask_map:
                        add(reg, mm.group(1), "read")
            else:
                mm = re.match(r"\s*[&|]\s*~?\s*\(*\s*([A-Za-z_]\w*)", window)
                if mm and mm.group(1) in mask_map:
                    add(reg, mm.group(1), "read")

    def handle_i2c(fname, open_idx, lookback):
        # Manual read-modify-write via i2c_smbus_*: data |=/~=& MASK then
        # i2c_smbus_{write,read}_*(..., REG, len, ...&data...).
        close = find_matching_paren(scan, open_idx)
        if close == -1:
            return
        args = split_top_level_args(scan[open_idx + 1:close])
        found_reg, found_mask, var = classify_args(args)
        if len(found_reg) != 1:
            return
        reg = found_reg[0]
        low = fname.lower()
        op = "write" if "write" in low else ("read" if "read" in low else None)
        if op is None:
            return
        if found_mask:
            for mk in found_mask:
                add(reg, mk, op)
            return
        if var is not None:
            window = scan[max(0, lookback - 600): close + 120]
            for mm in re.finditer(
                r"\b" + re.escape(var) + r"\b\s*(?:\|=|&=)\s*~?\(*\s*([A-Za-z_]\w*)",
                window,
            ):
                if mm.group(1) in mask_map:
                    add(reg, mm.group(1), op)
            for mm in re.finditer(
                r"\b" + re.escape(var) + r"\b\s*[&|]\s*~?\s*\(*\s*([A-Za-z_]\w*)",
                window,
            ):
                if mm.group(1) in mask_map:
                    add(reg, mm.group(1), op)

    for m in _HELPER_CALL_RE.finditer(scan):
        handle_call(m.group(1), scan.find("(", m.start()), m.start(), None)
    for m in _TERNARY_HELPER_RE.finditer(scan):
        g1, g2 = m.group(1), m.group(2)
        if is_write_call(g1) or is_write_call(g2):
            op = "write"
        elif is_read_call(g1) or is_read_call(g2):
            op = "read"
        else:
            op = "write"
        handle_call(None, m.end() - 1, m.start(), op)
    for m in _I2C_CALL_RE.finditer(scan):
        handle_i2c(m.group(1), scan.find("(", m.start()), m.start())

    # Domain banks when multiple register sub-domains overlap addresses
    # (e.g. MT6360 PMU / PMIC / LDO sub-slaves each start at 0x00).
    banks = {}
    domains = []
    def _domain(name):
        if prefix and name.startswith(prefix + "_"):
            rest = name[len(prefix) + 1:]
        else:
            rest = name
        return rest.split("_", 1)[0] if rest else ""

    for name in regs:
        dom = _domain(name)
        if dom not in domains:
            domains.append(dom)
    if len(domains) > 1:
        for idx, dom in enumerate(domains):
            for name in regs:
                if _domain(name) == dom:
                    banks[name] = idx

    return regs, banks, fields


def discover_c_files(c_path):
    """Return the given .c plus every other *.c in the same directory."""
    c_dir = os.path.dirname(os.path.abspath(c_path))
    files = sorted(glob.glob(os.path.join(c_dir, "*.c")))
    abs_c = os.path.abspath(c_path)
    if abs_c not in [os.path.abspath(p) for p in files]:
        files.insert(0, c_path)
    return files


def format_fields(fields):
    out = {}
    for name, info in fields.items():
        mask = info.get("mask")
        shift = info.get("shift")
        out[name] = {
            "mask": f"0x{mask:X}" if mask is not None else "?",
            "shift": shift if shift is not None else "?",
            "access": info.get("access", ""),
        }
    return out


def build_register_map(regs, access_map, renames, orphans, banks=None):
    registers = {}
    used_names = set()

    def unique_name(name, addr, bank):
        if name not in used_names:
            used_names.add(name)
            return name
        suffix = f"_BANK{bank}_{addr:04X}" if bank is not None else f"_{addr:04X}"
        candidate = f"{name}{suffix}"
        i = 1
        while candidate in used_names:
            candidate = f"{name}{suffix}_{i}"
            i += 1
        used_names.add(candidate)
        return candidate

    def make_entry(addr, bank, fields):
        entry = {
            "address": f"0x{addr:04X}",
            "fields": format_fields(fields),
        }
        if bank is not None:
            entry = {"address": entry["address"], "bank": bank, "fields": entry["fields"]}
        return entry

    for name, addr in regs.items():
        bank = banks.get(name) if banks is not None else reg_bank(name)
        display = renames.get(name, name)
        rname = unique_name(display, addr, bank)
        registers[rname] = make_entry(addr, bank, access_map.get(name, {}))

    for synth, addr, bank in orphans:
        rname = unique_name(synth, addr, bank)
        registers[rname] = make_entry(addr, bank, access_map.get(synth, {}))

    total_fields = sum(len(e["fields"]) for e in registers.values())

    all_addrs = list(regs.values()) + [addr for (_n, addr, _b) in orphans]
    odd_addresses = any(a % 2 for a in all_addrs)

    max_msb = 0
    for fields in access_map.values():
        for info in fields.values():
            mask = info.get("mask")
            shift = info.get("shift")
            if isinstance(mask, int) and isinstance(shift, int) and mask:
                max_msb = max(max_msb, shift + mask.bit_length() - 1)

    # Byte-addressed banked PMICs (mt6329) are 8-bit; the classic PMICs are 16-bit.
    bits = 8 if (odd_addresses and max_msb < 8) else 16

    result = {
        "registers": registers,
        "summary": {
            "total_registers": len(registers),
            "total_fields": total_fields,
        },
    }
    if bits != 16:
        result["bits"] = bits
    return result


def main():
    if len(sys.argv) != 3:
        print("Usage: parse_pmic.py <upmu_hw.h> <upmu_common.c>", file=sys.stderr)
        sys.exit(1)

    hw_path, c_path = sys.argv[1], sys.argv[2]
    c_texts = []
    for path in discover_c_files(c_path):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                c_texts.append(fh.read())
        except OSError:
            continue
    if not c_texts:
        print("Error reading files", file=sys.stderr)
        sys.exit(1)
    c_content = "\n".join(c_texts)

    macros, field_defs, regs, header_fields, literal_addr = load_headers(hw_path)
    calls = extract_calls(c_content)
    access_map, renames, orphans = process_calls(calls, macros, field_defs, regs)

    # Merge header-driven fields (newer PMIC_ENTRY/ADDR style). They carry
    # unknown access; never override fields derived from real C call sites.
    for reg_name, fields in header_fields.items():
        target = access_map.setdefault(reg_name, {})
        for fbase, info in fields.items():
            if fbase not in target:
                target[fbase] = info

    # Third generation (regmap/Richtek helper drivers): overrides the
    # header-candidate register set when RT_REG_DECL tables are present.
    banks = None
    gen3_regs, gen3_banks, gen3_fields = parse_regmap_style(macros, c_texts)
    if gen3_regs:
        regs = gen3_regs
        access_map = gen3_fields
        renames = {}
        orphans = []
        banks = gen3_banks

    # Mainline / vendor "literal-ADDR" field tables (MT6359P, MT6363/68/69/73):
    # FIELD_ADDR is a literal register address with MASK (value field) or
    # SHIFT (single-bit field). R/W is not encoded -> '?'. Field addresses
    # without a named register become synthetic REG_0xNNNN orphans.
    if literal_addr:
        prefix = model_prefix(list(regs) + list(literal_addr))
        literal_fields = {}
        for base, addr in literal_addr.items():
            fd = field_defs.get(base, {})
            mask = fd.get("mask")
            shift = fd.get("shift")
            if mask is None and shift is None:
                continue
            if mask is None:
                mask = 1  # single-bit field: SHIFT is the bit number
            elif shift is None:
                lsb = (mask & -mask).bit_length() - 1
                shift = lsb
                mask = mask >> lsb
            literal_fields.setdefault(addr, {})[table_field_name(base, prefix)] = {
                "mask": mask,
                "shift": shift,
                "access": "?",
            }
        addr_to_name = {}
        for rname, raddr in regs.items():
            addr_to_name.setdefault(raddr, rname)
        for addr, flds in literal_fields.items():
            if addr in addr_to_name:
                target = access_map.setdefault(addr_to_name[addr], {})
                for fn, fi in flds.items():
                    target.setdefault(fn, fi)
            else:
                synth = ("%s_REG_0x%04X" % (prefix, addr)) if prefix else ("REG_0x%04X" % addr)
                access_map.setdefault(synth, {}).update(flds)
                orphans.append((synth, addr, None))

    register_map = build_register_map(regs, access_map, renames, orphans, banks)

    print(json.dumps(register_map, indent=2))


if __name__ == "__main__":
    main()
