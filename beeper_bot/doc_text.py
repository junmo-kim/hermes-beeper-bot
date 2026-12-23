"""Bounded text extraction for one attachment; runs in a disposable subprocess.

No macros or formulas are executed. Optional dependencies (pypdf, openpyxl,
xlrd) are imported per format and reported instead of crashing when missing.
"""
import io
import sys
import zipfile

MAX_PAGES = 40
MAX_ROWS = 1000
MAX_COLS = 80
MAX_UNCOMPRESSED = 80 * 1024 * 1024
MAX_OUTPUT_CHARS = 32000


def extract(ext, data):
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        for i, page in enumerate(reader.pages):
            if i == MAX_PAGES:
                yield "[remaining pages omitted]"
                break
            yield page.extract_text() or ""
    elif ext == ".xls":
        import xlrd
        with xlrd.open_workbook(file_contents=data, on_demand=True) as book:
            for sheet in book.sheets():
                yield "[" + sheet.name + "]"
                if sheet.nrows > MAX_ROWS or sheet.ncols > MAX_COLS:
                    yield "[showing first %d rows, %d columns]" % (MAX_ROWS, MAX_COLS)
                for i in range(min(sheet.nrows, MAX_ROWS)):
                    yield "\t".join(map(str, sheet.row_values(i, 0, MAX_COLS)))
    elif ext == ".xlsx":
        from openpyxl import load_workbook
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(z.file_size for z in archive.infolist()) > MAX_UNCOMPRESSED:
                raise ValueError
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        for sheet in book:
            yield "[" + sheet.title + "]"
            if (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > MAX_COLS:
                yield "[showing first %d rows, %d columns]" % (MAX_ROWS, MAX_COLS)
            for row in sheet.iter_rows(max_row=min(sheet.max_row or MAX_ROWS, MAX_ROWS),
                                       max_col=min(sheet.max_column or MAX_COLS, MAX_COLS),
                                       values_only=True):
                yield "\t".join("" if x is None else str(x) for x in row).rstrip()
    else:
        try:
            yield data.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                yield data.decode("cp949")
            except UnicodeDecodeError:
                yield data.decode("latin-1", errors="replace")


if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 ** 2,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    try:
        left = MAX_OUTPUT_CHARS
        for line in extract(sys.argv[1], sys.stdin.buffer.read()):
            if not line.strip():
                continue
            print(line[:left])
            left -= len(line) + 1
            if left <= 0:
                print("[content truncated]")
                break
    except ImportError:
        print("[optional dependency unavailable for this file type]")
