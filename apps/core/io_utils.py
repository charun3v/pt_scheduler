import csv
import io
import os
import re
from datetime import date, datetime
from decimal import Decimal

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter


def normalize_import_header(h):
    """Normalizes spreadsheet column headers to lowercase underscore_names."""
    if not h:
        return ''
    return re.sub(r'[\s_.]+', '_', str(h)).strip('_').lower()


def read_tabular_upload(file_obj, filename, preferred_sheets=None):
    """
    Reads an uploaded .xlsx or .csv file into (raw_headers, data_rows, error_msg).
    data_rows is a list of (1-based row_number, row_values_list) excluding completely blank rows.
    """
    ext = os.path.splitext(filename)[1].lower() if filename else ''
    raw_headers = []
    data_rows = []

    if hasattr(file_obj, 'seek'):
        file_obj.seek(0)

    if ext in ('.xlsx', '.xls'):
        try:
            wb = openpyxl.load_workbook(file_obj, read_only=True, data_only=True)
        except Exception as exc:
            if ext == '.xls':
                return [], [], (
                    "Legacy '.xls' binary Excel format is not supported. "
                    "Please save the file as '.xlsx' (Excel Workbook) or '.csv' and upload again."
                )
            raise exc

        try:
            sheet = wb.active
            if preferred_sheets:
                sheet_map = {name.strip().lower(): name for name in wb.sheetnames}
                for pref in preferred_sheets:
                    matched = sheet_map.get(pref.strip().lower())
                    if matched:
                        sheet = wb[matched]
                        break

            row_iter = sheet.iter_rows(values_only=True)
            first_row = next(row_iter, None)
            if first_row is not None:
                num_cols = max(
                    (i + 1 for i, h in enumerate(first_row) if h is not None and str(h).strip() != ''),
                    default=0,
                )
                raw_headers = list(first_row[:num_cols])
                for r_idx, row_tuple in enumerate(row_iter, start=2):
                    row_vals = list(row_tuple[:num_cols]) if row_tuple else []
                    if any(v is not None and str(v).strip() != '' for v in row_vals):
                        data_rows.append((r_idx, row_vals))
        finally:
            wb.close()
    else:
        content = file_obj.read() if hasattr(file_obj, 'read') else file_obj
        if isinstance(content, bytes):
            try:
                text_content = content.decode('utf-8-sig')
            except UnicodeDecodeError:
                text_content = content.decode('latin-1')
        else:
            text_content = str(content)

        reader = csv.reader(io.StringIO(text_content))
        all_csv_rows = list(reader)
        if all_csv_rows:
            raw_headers = all_csv_rows[0]
            for r_idx, row_vals in enumerate(all_csv_rows[1:], start=2):
                if any(str(v).strip() != '' for v in row_vals):
                    data_rows.append((r_idx, row_vals))

    if not raw_headers:
        return [], [], 'The uploaded file is empty or missing headers.'

    return raw_headers, data_rows, None


def map_header_indices(raw_headers, header_aliases):
    """Maps normalized header names to standard logical field column indices."""
    norm_headers = [normalize_import_header(h) for h in raw_headers]
    col_index_map = {}
    for standard_col, aliases in header_aliases.items():
        for idx, nh in enumerate(norm_headers):
            if nh in aliases:
                col_index_map[standard_col] = idx
                break
    return col_index_map


def get_row_val(row_vals, col_index_map, col_key):
    """Safely extracts raw cell value from row_vals using col_index_map."""
    idx = col_index_map.get(col_key)
    if idx is not None and idx < len(row_vals):
        v = row_vals[idx]
        if v is not None and str(v).strip() != '':
            return v
    return None


def parse_date_cell(val):
    """Parses Excel date/datetime objects or common date string formats."""
    if not val:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    s = str(val).strip()
    if not s:
        return None
    for fmt in ('%Y-%m-%d', '%d-%m-%Y', '%d/%m/%Y', '%Y/%m/%d', '%d-%b-%Y', '%d-%b-%y', '%d %b %Y', '%d %B %Y'):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def parse_bool_cell(val, default=None):
    """Parses boolean strings/values (Yes/No, True/False, 1/0, Active/Inactive)."""
    if val is None or str(val).strip() == '':
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ('1', 'true', 'yes', 'y', 'active', 'approved', 'hidden', 'on'):
        return True
    if s in ('0', 'false', 'no', 'n', 'inactive', 'pending', 'visible', 'off'):
        return False
    return default


def clean_phone_str(val):
    """Normalizes Excel numeric/string phone values without trailing .0."""
    if val is None:
        return ''
    s = str(val).strip()
    if s.endswith('.0'):
        s = s[:-2]
    return s


def clean_decimal_val(val):
    """Parses a numeric/string cell into Decimal or None."""
    if val is None or val == '':
        return None
    try:
        return Decimal(str(val).strip())
    except Exception:
        return None


def clean_int_val(val):
    """Parses a numeric/string cell into int or None."""
    if val is None or val == '':
        return None
    try:
        return int(float(str(val).strip()))
    except Exception:
        return None


def norm_unit_str(val):
    """Normalizes Clinical Unit representation (I, II, III)."""
    if not val:
        return 'I'
    u = str(val).strip().upper()
    if u in ('1', 'I'):
        return 'I'
    if u in ('2', 'II'):
        return 'II'
    if u in ('3', 'III'):
        return 'III'
    return str(val).strip()


def build_two_sheet_excel(
    data_sheet_title,
    headers,
    rows,
    col_widths,
    center_cols=None,
    right_cols=None,
    dict_title="",
    dict_subtitle="",
    dict_rows=None,
):
    """
    Generates a standardized 2-sheet Excel (.xlsx) BytesIO buffer matching the
    Departmental Scheduler export convention (Data Sheet + Data Dictionary).
    """
    center_cols = set(center_cols or ())
    right_cols = set(right_cols or ())

    wb = openpyxl.Workbook()
    ws_data = wb.active
    ws_data.title = data_sheet_title

    ws_data.append(headers)

    header_fill = PatternFill(start_color="003366", end_color="003366", fill_type="solid")
    header_font = Font(name="Calibri", size=10.5, bold=True, color="FFFFFF")
    center_align = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws_data.row_dimensions[1].height = 26

    thin_side = Side(style='thin', color='D9D9D9')
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    for col_idx in range(1, len(headers) + 1):
        cell = ws_data.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = center_align
        cell.border = cell_border

    data_font = Font(name="Calibri", size=10)
    left_align = Alignment(horizontal="left", vertical="center")
    center_align_cell = Alignment(horizontal="center", vertical="center")
    right_align = Alignment(horizontal="right", vertical="center")
    alt_fill = PatternFill(start_color="F9FBFD", end_color="F9FBFD", fill_type="solid")

    for row_offset, row in enumerate(rows, start=2):
        ws_data.append(row)
        ws_data.row_dimensions[row_offset].height = 20
        is_alt = (row_offset % 2 == 1)
        for col_idx in range(1, len(headers) + 1):
            c = ws_data.cell(row=row_offset, column=col_idx)
            c.font = data_font
            c.border = cell_border
            if is_alt:
                c.fill = alt_fill
            if col_idx in center_cols:
                c.alignment = center_align_cell
            elif col_idx in right_cols:
                c.alignment = right_align
            else:
                c.alignment = left_align

    ws_data.freeze_panes = "A2"
    ws_data.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, len(rows) + 1)}"
    for i, width in enumerate(col_widths, start=1):
        ws_data.column_dimensions[get_column_letter(i)].width = width

    # Sheet 2: Data Dictionary
    ws_dict = wb.create_sheet(title="Data Dictionary")
    ws_dict.merge_cells("A1:F1")
    ws_dict["A1"] = dict_title or f"{data_sheet_title.upper()} — DATA DICTIONARY"
    ws_dict["A1"].font = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
    ws_dict["A1"].fill = PatternFill(start_color="003366", end_color="003366", fill_type="solid")
    ws_dict["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_dict.row_dimensions[1].height = 30

    ws_dict.merge_cells("A2:F2")
    ws_dict["A2"] = dict_subtitle or f"Total Exported Records: {len(rows)}"
    ws_dict["A2"].font = Font(name="Calibri", size=10, italic=True, color="1E293B")
    ws_dict["A2"].fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    ws_dict["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws_dict.row_dimensions[2].height = 22

    dict_headers = ["Column Name", "Data Type", "Mandatory / Optional", "Description", "Valid Format / Example", "Permissible Values / Lookup Source"]
    for col_idx, text in enumerate(dict_headers, start=1):
        cell = ws_dict.cell(row=4, column=col_idx, value=text)
        cell.fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        cell.font = Font(name="Calibri", size=10.5, bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = cell_border
    ws_dict.row_dimensions[4].height = 26

    bold_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    req_font = Font(name="Calibri", size=10, bold=True, color="B91C1C")
    opt_font = Font(name="Calibri", size=10, color="475569")
    wrap_left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    wrap_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    alt_dict_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

    for idx, d_row in enumerate(dict_rows or [], start=5):
        ws_dict.row_dimensions[idx].height = 28
        for col_idx, val in enumerate(d_row, start=1):
            c = ws_dict.cell(row=idx, column=col_idx, value=val)
            c.border = cell_border
            if idx % 2 == 0:
                c.fill = alt_dict_fill
            if col_idx == 1:
                c.font = bold_font
                c.alignment = wrap_left
            elif col_idx == 3:
                c.font = req_font if "required" in str(val).lower() else opt_font
                c.alignment = wrap_center
            elif col_idx == 2:
                c.font = data_font
                c.alignment = wrap_center
            else:
                c.font = data_font
                c.alignment = wrap_left

    ws_dict.freeze_panes = "A5"
    for i, w in enumerate([24, 16, 20, 46, 28, 48], start=1):
        ws_dict.column_dimensions[get_column_letter(i)].width = w

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf
