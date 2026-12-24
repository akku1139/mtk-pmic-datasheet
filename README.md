# mtk-pmic-datasheet

MediaTek PMIC / upmu (integrated PMU) register maps extracted from public
downstream kernels and vendor BSPs, rendered as bitfield tables.

Live site: <https://mtkpmic.pages.dev/> — pushing to `main` auto-deploys via
Cloudflare Pages.

## Build

```sh
make clean && make build
```

Outputs (git-ignored):

- `dist/json/<pmic>.json` — parsed register map
- `dist/regmap/<pmic>.html` — bitfield view
- `dist/index.html` — index page

A PMIC directory is picked up when it has both `upmu_hw.h` and
`upmu_common.c` (see `VALID_PMICS` in the `Makefile`). `scripts/*.py` are
invoked directly by the Makefile, so they must stay executable.

## Data layout

`data/<pmic>/`

- `upmu_hw.h` — register/field definitions (required)
- `upmu_common.c` — accessor / driver code (required)
- extra `*.h` — auto-loaded by the parser (e.g. `include/linux/mfd/.../registers.h`,
  base-address headers)
- extra `*.c` — auto-loaded by the parser (e.g. resource profile tables)
- `descriptions.json` — optional human notes (see below)

Each PMIC data commit message records the exact source URLs and a pinned
commit SHA.

## How sources are parsed

`scripts/parse_pmic.py` handles several MediaTek generations:

1. **Classic upmu** — plain `#define REG 0x..` (or BANK base + `*_OFFSET`),
   `pmic_read_interface / pmic_config_interface` call sites give R/W.
2. **Banked 8-bit** (MT6329 / MT6575 / MT6577) — `BANK0_` / `BANK1_` base
   plus `*_OFFSET` offsets, `pmic_bank1_*` helpers.
3. **Gen2 ADDR/MASK/SHIFT tables** (MT6355/56/57/58/59, MT6392, …) —
   `FIELD_ADDR -> REGISTER` pointers + `_MASK`/`_SHIFT`; header driven,
   access `?`.
4. **Gen3 regmap / Richtek style** (MT6360, MT6370, RT5081) —
   `RT_REG_DECL(...)`, mask macros, helper calls
   (`*_update_bits` / `*_set_bits` / `*_test_bit` / `reg_read`), manual
   `i2c_smbus_*` RMW, sub-domain banks.
5. **Mainline literal-ADDR tables** (MT6359P, MT6363/6368/6369/6373,
   MT6327) — `FIELD_ADDR` is a literal register address plus `FIELD_MASK`
   or `FIELD_SHIFT`; positioned masks are normalized to width + lsb.
6. **Old PMU profile-table style** (MT6573, pre-MT6577) —
   `<NAME>_OFFSET` block offsets + profile tables carrying instance base
   addresses (`VA28_CON0`, `VCORE_CON0`, …) + `PMU_DRV_*` helpers;
   register = base + offset.
7. **Feature-phone register-array style** (MT6326) — shadow array
   `<pmic>_reg[0xNN]` (kal_uint8) updated with `&= ~(MASK << SHIFT)` /
   `|=`, flushed with `*_reg_write`, read with `& (MASK << SHIFT)`.

Policy: only publish what the sources support — register address and bit
layout are taken as-is; R/W is filled only where call sites prove it and is
`?` otherwise. Unnamed registers become `REG_0xNNNN`. Width (`bits`) is 8 for
byte-addressed PMICs and 16 otherwise.

## descriptions.json — notes the tables cannot express

Some behaviour lives in kernel C and is **not** derivable from the register
tables: chip-revision / chip-id checks, ECO-version dependent register
addresses, vendor header quirks. Those can be attached as descriptions:

`data/<pmic>/descriptions.json`

```json
{
  "REG_NAME": "register-level note",
  "REG_NAME.FIELD_NAME": "field-level note"
}
```

`parse_pmic.py` merges them into the JSON as `description`; `json2html.py`
renders register notes in the register header and field notes below the
bitfield table.

Current examples:

- `data/mt6320/descriptions.json` — `CHR_CON3.PMIC_RG_VBAT_CV_VTH`: kernel
  `upmu_set_rg_vbat_cv_vth()` checks `g_pmic_cid == 0x1020` and refuses
  values `0x01..0x0C` (resets the field to `0x0`). This is a
  revision-limited guard scattered in `upmu_common.c`, not visible in the
  register table.
- `data/mt6326/descriptions.json` — `REG_0x003A` / `REG_0x003D` are the
  E1/E2 vs ECO3+ placements of the VUSB/VBT group (`pmic6326_eco_version`),
  and `REG_0x0051.VCORE2_DVFS_0_ECO3` has a vendor header mask/shift pair
  that exceeds the 8-bit register.

Such revision-conditioned code is scattered across kernel drivers; finding
all of it automatically is costly and low priority. When a notable case is
found, add it via `descriptions.json`.

Example of the kind of code (from `data/mt6320/upmu_common.c`):

```c
extern int g_pmic_cid;

void upmu_set_rg_vbat_cv_vth(U32 val)
{
    U32 ret = 0;
    pmic_lock();
    if (g_pmic_cid == 0x1020) {
        if ((val == 0x01) || (val == 0x02) || ... || (val == 0x0C)) {
            printk("[upmu_set_rg_vbat_cv_vth] cannot set %d in 0x1020, need reset to 0x0\n", val);
            val = 0x0; /* reset to 4.2V */
        }
    }
    ret = pmic_config_interface((U32)(CHR_CON3), (U32)(val),
                                (U32)(PMIC_RG_VBAT_CV_VTH_MASK),
                                (U32)(PMIC_RG_VBAT_CV_VTH_SHIFT));
    pmic_unlock();
}
```

## Known gaps (investigated, not published)

- **Feature-phone integrated PMUs** (MT6235 / 6236 / 6250 / 6251 / 6252 /
  6253 / 6255 / 6256 / 6260 / 6276 — `dcl_pmu*_hw.h` in baseband trees such
  as `hyperion70/HSPA_MOLY.WR8.W1449.MD.WG.MP.V16` and
  `adasngle/testmywatch`): the headers carry absolute registers,
  `CONn_OFFSET` block offsets and field triplets (`_OFFSET` / `_MASK` /
  `_SHIFT`), but flags are passed through a generic `PMU_FLAGS_LIST_ENUM`
  and the register base comes from a separate module profile/wrapper, so
  flag→register attribution is not encoded statically (it would need a
  whole-tree call-site analysis).
- **MT8512 / MT8519** audio SoCs: PMIC is **MT6395**, but only a sparse
  mainline-style regulator driver is public (13 defines) — no full register
  table.
- **MTMIPS** (MediaTek MIPS SoCs = Ralink-derived Wi-Fi/IoT parts:
  RT2880/RT3050/RT3883, MT7620/MT7621/MT7628/MT7688; mainline
  `drivers/clk/ralink/clk-mtmips.c` and `arch/mips/boot/dts/ralink`): the
  mainline kernel, OpenWrt/mediatek SDK u-boots and Padavan trees only carry
  clock/reset/ethernet/wifi code — there is no PMIC/upmu register table
  (power is fixed supplies + clock gating). MT7623/MT7622 are ARM SoCs and
  use the MT6323 PMIC (`mt6323.dtsi`), which is already covered.
- **MT5565** and feature-phone MT62xx baseband SoCs (MT6225/6235/…): no
  public register-level PMU sources found (firmware dumps / SDK `.cmp`
  metadata only).
- **MT6575 / MT6577** use the MT6329 PMIC (present); **MT6573** is covered
  by the old profile-table generation.
- Sparse / non-publishable: MT6335 is a generic legacy label (real parts
  MT6355/56/58); mt6366 / mt6390 / mt6391 headers are sparse; MT6375 has
  only charger/gauge drivers; mt6311 / mt6316 / mt6362 / mt6380 regulator
  drivers carry no field tables. MT6338 (`include/linux/mfd/mt6338-private.h`
  in the NothingOS 5.15 / xiaomi kernels) lists ~3171 register addresses but
  no bit-field masks (the "MASK" hits are register names such as
  `TOP_INT_MASK_CON0`). MT6681 / MT6685 are audio codec / audio clock
  devices (large audio register tables, not PMICs).
- Vendor header quirks are kept byte-for-byte; where noticed they are
  flagged with `descriptions.json` (e.g. MT6326 above).

## Scripts

- `scripts/parse_pmic.py <upmu_hw.h> <upmu_common.c>` → register-map JSON
- `scripts/json2html.py <json>` → HTML bitfield page
- `scripts/gen_index.py <pmic...>` → index page

## Adding a PMIC

1. Find a public source with `gh api` (contents / git-trees / search) —
   avoid cloning huge kernels; pin one commit SHA.
2. Add `data/<pmic>/upmu_hw.h` and `upmu_common.c` (plus any extra headers
   or `.c` files the parser needs).
3. `make build`, and diff the parser output of all existing PMICs against
   the previously built `dist/json/*.json` to confirm no regressions.
4. Commit one PMIC per commit, with source URLs + pinned SHA in the commit
   message, and push (auto-deploys).

## LICENSE

SPDX-License-Identifier: GPL-2.0-only
