# SolidWorks COM Type Library Loader

## Scope

This note documents the Windows-only SolidWorks COM type-library discovery and
comtypes wrapper-cache recovery path. It does not change assembly construction,
mate logic, contracts, or acceptance gates.

## Discovery order

1. SW_TLB environment variable, when it points to an existing file.
2. Existing known installation candidates.
3. registry_sw_path() discovered from the SolidWorks Setup registration or
   SldWorks.Application ProgID → CLSID → LocalServer32; sldworks.tlb is then
   resolved beside SLDWORKS.exe.

The same registry-derived installation folder is used by probe_host() and
find_typelib() so host detection and typelib loading cannot disagree merely
because they use different registry paths.

## Wrapper encoding recovery

comtypes.client.GetModule() may generate a Python wrapper and immediately
import it in the same call. A repair placed only after GetModule() is too late:
the import can already fail with a SyntaxError while decoding a wrapper whose
coding cookie says mbcs but whose bytes are UTF-8.

The loader therefore:

1. Repairs eligible cached SolidWorks wrapper files before calling GetModule.
2. Calls GetModule.
3. If the first import fails specifically with SyntaxError or
   UnicodeDecodeError, inspects the generated wrapper and retries once only
   after a successful repair.

Only _83A33D31*.py files with an explicit mbcs cookie are eligible. Decoding
is strict: UTF-8 (including BOM) is tried first, then Windows mbcs. No
replacement characters are inserted. If neither decoder succeeds, loading
fails closed and the original cache file remains untouched.

Repairs are written to a temporary file in the same directory and committed
with os.replace, so interruption cannot leave a partially written wrapper.

## Diagnostics

Run:

    python scripts/sw_native.py --typelib-check

This command discovers and loads the typelib but does not create a SolidWorks
application instance or a CAD document. Success prints SW_TYPELIB_OK; failure
prints SW_TYPELIB_FAILED and exits with code 2.

## Tests

tests/test_sw_native_typelib.py contains offline tests for registry-derived
path discovery, explicit SW_TLB priority, strict UTF-8 cookie repair,
fail-closed handling of undecodable bytes, and the generate-fail-repair-retry
sequence. These tests do not require SolidWorks and do not create CAD files.

A successful offline test does not constitute a real SolidWorks 2024 COM
connection test. That remains a separate Windows acceptance step.
