# Accepted dependency advisories

Advisories we have assessed and consciously accepted, with the evidence that
justifies the decision and the trigger that ends the acceptance. Each entry
must be re-checked at the trigger, not left to age silently.

## CVE-2026-137940 — Pillow ImageMath integer overflow crash

| Field | Value |
| --- | --- |
| Package | `pillow` (PyPI) |
| Installed | 13.0.0 (`requirements.txt`, `constraints.txt`) |
| Affected range | `< 13.1.0` (all versions before the fixed boundary) |
| Fixed version | 13.1.0 — **not published as of 2026-12-16** (PyPI latest is 13.0.0) |
| Severity | CVSS 3.1 4.7 (`AV:L/AC:H/PR:N/UI:R/S:U/C:N/I:N/A:H`); contextual score 0.0 |
| Decision | Accept risk, keep 13.0.0 pinned until a fixed release exists |
| Owner | Backend maintainers |
| Reviewed | 2026-12-16 |

### What the vulnerability is

`ImageMath` integer divide and modulo (`DIV_I`/`MOD_I` in
`src/_imagingmath.c`) only reject a zero divisor. Dividing `INT32_MIN` by `-1`
on a crafted mode-I TIFF raises a hardware divide exception and crashes the
Python process (denial of service). Triggering it needs **both** a crafted
image and application code that calls `ImageMath.divide`/`ImageMath.modulo`
with `-1`.

### Exposure in this codebase

- **No `ImageMath` usage.** A repository-wide search (and the guard test below)
  finds no import or call of `PIL.ImageMath`, `DIV_I` or `MOD_I` in project
  code. The vulnerable operation never executes, so the CVE is not reachable.
- **Avatar upload** (`users/serializers.py`): the upload is opened, fully
  decoded with `image.load()` and re-encoded as JPEG, but only after the
  format allowlist `{JPEG, PNG, WEBP, GIF}` is enforced both on the DRF field
  and after decode. TIFF is rejected; size (5 MB) and pixel-count (25 MP)
  caps apply before decode.
- **Product image upload** (`products/serializers.py`,
  `products/views.py`): the MIME allowlist `image/jpeg`, `image/png`,
  `image/webp` is enforced, and Pillow only reads header dimensions for the
  decompression-bomb check. The bytes are stored without a full decode or any
  ImageMath call.

The dangerous file type (TIFF) is rejected on the avatar path and the only
Pillow operations performed are open/load/save/thumbnail and a header-size
read. Even a TIFF with a spoofed MIME type on the product path would only be
header-read and stored, never fed to ImageMath.

### Compensating controls

- Guard test `users/tests/test_pillow_exposure.py` fails if project code ever
  imports or calls `ImageMath`, or if the avatar/product serializers stop
  rejecting TIFF.
- Avatar format allowlist plus size and pixel-count caps, and JPEG
  re-encoding.
- Product MIME allowlist plus the 25 MP header-dimension cap.
- No dynamic evaluation of uploaded images anywhere in the codebase.

### Upgrade trigger

Bump `Pillow` in **both** `requirements.txt` and `constraints.txt` to 13.1.0
or later as soon as it is published, then reinstall and run the backend test
suite (including the guard test).

Check whether the fix is available:

```bash
.venv/bin/pip index versions Pillow
# fixed once the output lists 13.1.0 or newer under "Available versions"
# (as of 2026-12-16 it lists only 13.0.0 as the latest)
```

If a future change introduces `ImageMath` divide/modulo on user-supplied
images, this accepted risk is void: require Pillow >= 13.1.0 (or reject TIFF
input) before enabling that code path.
